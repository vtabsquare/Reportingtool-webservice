import { useEffect, useRef, useState } from 'react';
import './SupportChatbot.css';

export interface SupportChatbotProps {
  /** 'exe' for Reporting Tool Desktop, 'services' for Reporting Services */
  source: 'exe' | 'services';
  /** Backend endpoint prefix, e.g. '/ticket-center' or '/service/ticket-center' */
  apiBase: string;
  /** App-specific API helper that attaches auth headers and returns parsed JSON */
  apiFetch: <T = any>(path: string, init?: RequestInit) => Promise<T>;
  /** Friendly current screen / view label (e.g. 'Report Canvas', 'Cloud Workspace') */
  currentView?: string;
  /** Active workspace / project name or id */
  workspaceId?: string | null;
  /** Signed-in user email if known */
  userEmail?: string | null;
  /** Async resolver for signed-in email if not immediately available */
  resolveEmail?: () => Promise<string>;
  /** Application version string */
  appVersion?: string;
}

type Step =
  | 'chat'
  | 'l2_title'
  | 'l2_category'
  | 'l2_severity'
  | 'l2_attachment'
  | 'l2_steps'
  | 'await_status_ref'
  | 'await_escalate_ref'
  | 'await_escalate_reason';

interface DraftTicket {
  title: string;
  description: string;
  category: string;
  severity: string;
  steps_to_reproduce: string;
}

interface PendingAttachment {
  file_name: string;
  content_type: string;
  data_base64: string;
  size: number;
}

interface TicketBundle {
  ticket: any;
  comments?: any[];
  attachments?: any[];
  timeline?: any[];
  ai_classification?: any;
  is_l1_resolved?: boolean;
  resolution?: string | null;
}

interface ChatApiResponse {
  action: 'ticket_created' | 'collect_l2_details' | 'followup' | 'status' | 'escalated';
  reply: string;
  bundle?: TicketBundle;
  draft?: Partial<DraftTicket> & { reasoning?: string; target_component?: string };
  chips?: string[];
}

interface ChatMessage {
  id: string;
  role: 'bot' | 'user' | 'dev';
  sender?: string;
  text?: string;
  images?: { file_name: string; data_base64: string }[];
  chips?: string[];
  bundle?: TicketBundle;
  cardKind?: 'created' | 'status' | 'escalated';
}

interface LiveChatSession {
  ticketNumber: string;
  state: 'requested' | 'accepted' | 'ended';
  developer?: string | null;
}

const uid = () => `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;

function renderInlineMd(text: string): any[] {
  const parts = text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g);
  return parts.map((p, i) => {
    if (p.startsWith('**') && p.endsWith('**')) return <strong key={i}>{p.slice(2, -2)}</strong>;
    if (p.startsWith('`') && p.endsWith('`')) return <code key={i}>{p.slice(1, -1)}</code>;
    return <span key={i}>{p}</span>;
  });
}

function MiniMarkdown({ text }: { text: string }) {
  const lines = String(text || '').replace(/\r\n/g, '\n').split('\n');
  const blocks: any[] = [];
  let list: string[] = [];
  let ordered = false;
  const flush = () => {
    if (!list.length) return;
    const items = list.map((it, idx) => <li key={idx}>{renderInlineMd(it)}</li>);
    blocks.push(ordered ? <ol key={`ol-${blocks.length}`}>{items}</ol> : <ul key={`ul-${blocks.length}`}>{items}</ul>);
    list = [];
  };
  for (const raw of lines) {
    const line = raw.trim();
    if (!line) { flush(); continue; }
    if (/^-{3,}$/.test(line)) { flush(); blocks.push(<hr key={`hr-${blocks.length}`} />); continue; }
    const h = line.match(/^#{1,6}\s+(.*)$/);
    if (h) { flush(); blocks.push(<h4 key={`h-${blocks.length}`}>{renderInlineMd(h[1])}</h4>); continue; }
    const ul = line.match(/^[*+-]\s+(.*)$/);
    if (ul) { if (list.length && ordered) flush(); ordered = false; list.push(ul[1]); continue; }
    const ol = line.match(/^\d+\.\s+(.*)$/);
    if (ol) { if (list.length && !ordered) flush(); ordered = true; list.push(ol[1]); continue; }
    flush();
    blocks.push(<p key={`p-${blocks.length}`}>{renderInlineMd(line)}</p>);
  }
  flush();
  return <>{blocks}</>;
}

function formatSource(source: string): string {
  const s = String(source || '').toLowerCase();
  if (s === 'exe' || s === 'desktop' || s === 'desktop_exe') return 'Desktop App (EXE)';
  if (s === 'admin-console' || s === 'admin_console' || s === 'admin') return 'Admin Console';
  return 'Reporting Services';
}

function warmStatusMessage(t: any): string {
  const st = String(t?.status || 'NEW').toUpperCase();
  const isL1 = String(t?.tier || '').toUpperCase() === 'L1';
  if (st === 'CLOSED') {
    return 'This ticket has been verified and **closed**. We hope everything is working smoothly now — if the issue comes back, feel free to reopen and escalate it anytime!';
  }
  if (st === 'REOPENED') {
    return 'This ticket has been **reopened** and sent back to our engineering team. Our developers are taking a closer look — thank you for bearing with us!';
  }
  if (st === 'IN_PROGRESS') {
    return 'Our developers are **actively working** on your ticket right now. Thanks for your patience — we’ll keep things moving!';
  }
  if (st === 'ASSIGNED') {
    return 'Your ticket has been **assigned to a developer** who will begin investigating shortly. Thank you for reaching out!';
  }
  if (st === 'PENDING_ADMIN_SIGN_OFF') {
    return isL1
      ? 'We found a resolution for this ticket and it’s currently **waiting for final admin sign-off**. Let us know if you still need help!'
      : 'Good news! Our developers have prepared a fix, and it’s now **awaiting final verification and sign-off** from an admin.';
  }
  if (st === 'BLOCKED') {
    return 'This ticket is currently **blocked / on hold** while our team works through a dependency. We appreciate your patience and will update you as soon as it’s moving again.';
  }
  return 'We’ve received your ticket and it’s **in the queue** for our developers to review. Thank you for your patience — we’re on it!';
}

function formatStatus(t: any): string {
  const st = String(t?.status || 'NEW').toUpperCase();
  if (st === 'PENDING_ADMIN_SIGN_OFF') return 'Pending Admin Sign-Off';
  if (st === 'IN_PROGRESS') return 'In Progress';
  if (st === 'CLOSED') return 'Closed';
  if (st === 'REOPENED') return 'Reopened (L2)';
  if (st === 'ASSIGNED') return 'Assigned';
  if (st === 'BLOCKED') return 'Blocked';
  return 'New';
}

function statusBadgeTone(t: any): string {
  const st = String(t?.status || '').toUpperCase();
  if (st === 'CLOSED') return 'green';
  if (st === 'PENDING_ADMIN_SIGN_OFF') return 'teal';
  if (st === 'REOPENED' || st === 'BLOCKED') return 'red';
  if (st === 'IN_PROGRESS' || st === 'ASSIGNED') return 'amber';
  return 'slate';
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(new Error('Could not read file.'));
    reader.readAsDataURL(file);
  });
}

function extractTicketNumber(text: string): string | null {
  const m = text.match(/#?(\d{3,6})\b/);
  return m ? m[1] : null;
}

export default function SupportChatbot({
  source,
  apiBase,
  apiFetch,
  currentView,
  workspaceId,
  userEmail,
  resolveEmail,
  appVersion,
}: SupportChatbotProps) {
  const appLabel = source === 'exe' ? 'Desktop Studio' : 'Reporting Services';
  const contextLabel = currentView ? `${appLabel} · ${currentView}` : appLabel;

  const welcomeMessage = (): ChatMessage => ({
    id: uid(),
    role: 'bot',
    text: `Hi! I'm your **VTAB Support Assistant** in **${contextLabel}**${workspaceId ? ` (${workspaceId})` : ''}.\n\nJust describe your issue or attach a screenshot — I'll **analyze and resolve it automatically** (or create an **L2 ticket** with a ticket number right away). You can also check status by typing a **ticket number** or escalate any existing/closed ticket.`,
    chips: ['Check ticket status', 'Escalate / reopen ticket'],
  });

  const [open, setOpen] = useState(false);
  const [messages, setMessages] = useState<ChatMessage[]>(() => [welcomeMessage()]);
  const [input, setInput] = useState('');
  const [busy, setBusy] = useState(false);
  const [step, setStep] = useState<Step>('chat');
  const [draft, setDraft] = useState<DraftTicket>({ title: '', description: '', category: 'bug', severity: 'medium', steps_to_reproduce: '' });
  const [escalateRef, setEscalateRef] = useState<string>('');
  const [pendingFiles, setPendingFiles] = useState<PendingAttachment[]>([]);
  const [liveChat, setLiveChat] = useState<LiveChatSession | null>(null);
  const seenDevMsgIds = useRef<Set<string>>(new Set());
  const scrollRef = useRef<HTMLDivElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (open && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [messages, open, busy]);

  useEffect(() => {
    if (!open || !liveChat || liveChat.state === 'ended') return;
    let cancelled = false;
    const poll = async () => {
      try {
        const res = await apiFetch<{ live_chat: { state: 'none' | 'requested' | 'accepted' | 'ended'; developer?: string | null }; messages: any[] }>(
          `${apiBase}/tickets/${encodeURIComponent(liveChat.ticketNumber)}/chat/messages`
        );
        if (cancelled) return;
        const lc = res.live_chat || { state: liveChat.state };
        if (lc.state === 'accepted' && liveChat.state !== 'accepted') {
          setLiveChat({ ticketNumber: liveChat.ticketNumber, state: 'accepted', developer: lc.developer || 'developer' });
          addBot({ text: `**${lc.developer || 'A developer'}** accepted your chat for **#${liveChat.ticketNumber}**. You can chat live right here!` });
        } else if (lc.state === 'ended') {
          setLiveChat(null);
          addBot({ text: `The live chat for **#${liveChat.ticketNumber}** has ended. Let me know if you need anything else!`, chips: ['Check ticket status'] });
          return;
        }
        const incoming = (res.messages || []).filter((m) => (m.author_role === 'developer' || m.author_role === 'admin') && !seenDevMsgIds.current.has(String(m.id)));
        if (incoming.length) {
          incoming.forEach((m) => seenDevMsgIds.current.add(String(m.id)));
          setMessages((prev) => [
            ...prev,
            ...incoming.map((m) => ({
              id: `dev-${m.id}`,
              role: 'dev' as const,
              sender: m.author_id || 'Developer',
              text: String(m.body || ''),
            })),
          ]);
        }
      } catch {}
    };
    const timer = window.setInterval(() => void poll(), 3000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [open, liveChat, apiBase, apiFetch]);

  const addBot = (msg: Omit<ChatMessage, 'id' | 'role'>) => {
    setMessages((prev) => [...prev, { id: uid(), role: 'bot', ...msg }]);
  };

  const addUser = (text: string, images?: { file_name: string; data_base64: string }[]) => {
    setMessages((prev) => [...prev, { id: uid(), role: 'user', text, ...(images && images.length ? { images } : {}) }]);
  };

  const getEmail = async (): Promise<string> => {
    if (resolveEmail) {
      try {
        const resolved = await resolveEmail();
        if (resolved) return resolved;
      } catch {}
    }
    return userEmail || (source === 'exe' ? 'desktop-user@vtab.local' : 'services-user@vtab.local');
  };

  const resetChat = () => {
    setStep('chat');
    setDraft({ title: '', description: '', category: 'bug', severity: 'medium', steps_to_reproduce: '' });
    setPendingFiles([]);
    setEscalateRef('');
    setLiveChat(null);
    seenDevMsgIds.current.clear();
    setInput('');
    setMessages([welcomeMessage()]);
  };

  const connectToDeveloper = async (ticketNumber: string) => {
    setBusy(true);
    try {
      const email = await getEmail();
      const res = await apiFetch<{ live_chat: { state: 'requested' | 'accepted'; developer?: string | null }; messages: any[] }>(
        `${apiBase}/tickets/${encodeURIComponent(ticketNumber)}/chat/request`,
        { method: 'POST', body: JSON.stringify({ actor_email: email, reason: 'User requested live developer chat from chatbot' }) }
      );
      (res.messages || []).forEach((m) => seenDevMsgIds.current.add(String(m.id)));
      const lcState = res.live_chat?.state === 'accepted' ? 'accepted' : 'requested';
      setLiveChat({ ticketNumber, state: lcState, developer: res.live_chat?.developer || null });
      addBot({
        text: lcState === 'accepted'
          ? `You're connected live with **${res.live_chat.developer || 'a developer'}** on **#${ticketNumber}**. Send a message below!`
          : `I've alerted our developers in the **Ticket Center** for **#${ticketNumber}**. As soon as a developer clicks **Accept Chat**, their replies will appear right here — feel free to type your message meanwhile!`,
      });
      setStep('chat');
    } catch (err: any) {
      addBot({ text: `Could not start developer chat for **#${ticketNumber}**: **${err?.message || String(err)}**` });
    } finally {
      setBusy(false);
    }
  };

  const submitL2Draft = async (finalDraft: DraftTicket) => {
    setBusy(true);
    try {
      const email = await getEmail();
      const lastError = (() => {
        try { return sessionStorage.getItem('vtab:last-error') || ''; } catch { return ''; }
      })();
      const contextPrefix = `[Context: ${contextLabel}${workspaceId ? ` | Workspace: ${workspaceId}` : ''}]`;
      const diagnosticLogs = [contextPrefix, lastError].filter(Boolean).join('\n');

      const bundle = await apiFetch<TicketBundle>(`${apiBase}/tickets`, {
        method: 'POST',
        body: JSON.stringify({
          title: finalDraft.title || finalDraft.description.slice(0, 70),
          description: finalDraft.description,
          steps_to_reproduce: finalDraft.steps_to_reproduce || null,
          category: finalDraft.category,
          severity: finalDraft.severity,
          source,
          app_version: appVersion || '6.0.0',
          os_info: { platform: navigator.platform, userAgent: navigator.userAgent, view: currentView || '' },
          workspace_id: workspaceId || null,
          diagnostic_logs: diagnosticLogs || null,
          reporter_email: email,
          attachments: pendingFiles,
        }),
      });
      const corrected = bundle.ai_classification?.source_auto_corrected;
      const correctionNote = corrected
        ? `\n\n*(Auto-detected application as **${formatSource(bundle.ticket.source)}** from your message/screenshot.)*`
        : '';
      addBot({
        text: `Ticket **#${bundle.ticket.ticket_number}** has been created and routed to **Tier L2 (Engineering)** for investigation.${correctionNote}`,
        bundle,
        cardKind: 'created',
        chips: ['Check ticket status'],
      });
      setDraft({ title: '', description: '', category: 'bug', severity: 'medium', steps_to_reproduce: '' });
      setPendingFiles([]);
      setStep('chat');
    } catch (err: any) {
      addBot({
        text: `I couldn't create the L2 ticket right now: **${err?.message || String(err)}**`,
        chips: ['Check ticket status'],
      });
      setStep('chat');
    } finally {
      setBusy(false);
    }
  };

  const showRecentTicketsPrompt = async (mode: 'status' | 'escalate') => {
    setBusy(true);
    try {
      const email = await getEmail();
      const q = new URLSearchParams({ limit: '6' });
      if (email && email.includes('@') && !['desktop-user@vtab.local', 'services-user@vtab.local', 'cloud@vtab'].includes(email.toLowerCase())) {
        q.set('email', email);
      }
      const rows = await apiFetch<any[]>(`${apiBase}/tickets?${q.toString()}`);
      const chips = (Array.isArray(rows) ? rows : []).map((r) => {
        const title = String(r.title || '').trim();
        const short = title.length > 26 ? `${title.slice(0, 26)}…` : title;
        return `#${r.ticket_number}${short ? ` · ${short}` : ''}`;
      });
      setStep(mode === 'status' ? 'await_status_ref' : 'await_escalate_ref');
      if (chips.length) {
        addBot({
          text: mode === 'status'
            ? 'Pick one of your **recent tickets** below, or type any **ticket number** (e.g. `1008`):'
            : 'Pick a **recent ticket** below to escalate/reopen, or type its **ticket number**:',
          chips,
        });
      } else {
        addBot({
          text: mode === 'status'
            ? 'Enter the **ticket number** you want to check (e.g. `1008` or `#1008`).'
            : 'Which **ticket number** would you like to escalate or reopen? (e.g. `1008`)',
        });
      }
    } catch {
      setStep(mode === 'status' ? 'await_status_ref' : 'await_escalate_ref');
      addBot({
        text: mode === 'status'
          ? 'Enter the **ticket number** you want to check (e.g. `1008` or `#1008`).'
          : 'Which **ticket number** would you like to escalate or reopen? (e.g. `1008`)',
      });
    } finally {
      setBusy(false);
    }
  };

  const lookupTicket = async (ref: string) => {
    setBusy(true);
    try {
      const bundle = await apiFetch<TicketBundle>(`${apiBase}/tickets/${encodeURIComponent(ref)}`);
      addBot({
        text: `Here is the live status for **#${bundle.ticket.ticket_number}**:`,
        bundle,
        cardKind: 'status',
        chips: ['Check ticket status', 'Escalate / reopen ticket'],
      });
      setStep('chat');
    } catch (err: any) {
      addBot({
        text: `Sorry, I couldn't find ticket **#${ref}**. ${err?.message || ''}`.trim(),
        chips: ['Check ticket status'],
      });
      setStep('chat');
    } finally {
      setBusy(false);
    }
  };

  const performEscalation = async (ref: string, reason: string) => {
    setBusy(true);
    try {
      const email = await getEmail();
      const bundle = await apiFetch<TicketBundle>(`${apiBase}/tickets/${encodeURIComponent(ref)}/escalate`, {
        method: 'POST',
        body: JSON.stringify({ reason, actor_email: email }),
      });
      addBot({
        text: `Ticket **#${bundle.ticket.ticket_number}** has been **escalated to Tier L2 (Engineering)** and reopened in the developer queue.`,
        bundle,
        cardKind: 'escalated',
        chips: ['Check ticket status'],
      });
      setEscalateRef('');
      setStep('chat');
    } catch (err: any) {
      addBot({
        text: `Couldn't escalate ticket **#${ref}**: **${err?.message || String(err)}**`,
        chips: ['Escalate / reopen ticket', 'Check ticket status'],
      });
      setStep('chat');
    } finally {
      setBusy(false);
    }
  };

  const startEscalate = (ref: string) => {
    setEscalateRef(ref);
    setStep('await_escalate_reason');
    addBot({
      text: `Got it — escalating **#${ref}** to **Tier L2 (Engineering)**.\n\nBriefly tell me **why** this needs engineering escalation (e.g., *"Still not fixed"*, *"Error keeps happening"*):`,
    });
  };

  const sendToSmartAgent = async (text: string, currentMessages: ChatMessage[]) => {
    setBusy(true);
    try {
      const email = await getEmail();
      const lastError = (() => {
        try { return sessionStorage.getItem('vtab:last-error') || ''; } catch { return ''; }
      })();
      const contextPrefix = `[Context: ${contextLabel}${workspaceId ? ` | Workspace: ${workspaceId}` : ''}]`;
      const diagnosticLogs = [contextPrefix, lastError].filter(Boolean).join('\n');
      const history = currentMessages
        .slice(-6)
        .filter((m) => m.text)
        .map((m) => ({ role: m.role === 'user' ? 'user' : 'assistant', text: String(m.text || '') }));

      const res = await apiFetch<ChatApiResponse>(`${apiBase}/chat`, {
        method: 'POST',
        body: JSON.stringify({
          message: text,
          history,
          source,
          current_view: currentView || '',
          workspace_id: workspaceId || null,
          app_version: appVersion || '6.0.0',
          os_info: { platform: navigator.platform, userAgent: navigator.userAgent, view: currentView || '' },
          diagnostic_logs: diagnosticLogs || null,
          reporter_email: email,
          attachments: pendingFiles,
        }),
      });

      if (res.action === 'ticket_created' && res.bundle) {
        setPendingFiles([]);
        addBot({
          text: res.reply,
          bundle: res.bundle,
          cardKind: 'created',
          chips: ['Check ticket status'],
        });
        setStep('chat');
      } else if (res.action === 'collect_l2_details') {
        const d = res.draft || {};
        setDraft({
          title: String(d.title || text.slice(0, 70)),
          description: String(d.description || text),
          category: String(d.category || 'bug'),
          severity: String(d.severity || 'medium'),
          steps_to_reproduce: String(d.steps_to_reproduce || ''),
        });
        addBot({
          text: res.reply,
          chips: res.chips && res.chips.length ? res.chips : undefined,
        });
        setStep('l2_title');
      } else if (res.action === 'status' && res.bundle) {
        addBot({
          text: res.reply,
          bundle: res.bundle,
          cardKind: 'status',
          chips: ['Check ticket status', 'Escalate / reopen ticket'],
        });
        setStep('chat');
      } else if (res.action === 'escalated' && res.bundle) {
        addBot({
          text: res.reply,
          bundle: res.bundle,
          cardKind: 'escalated',
          chips: ['Check ticket status'],
        });
        setStep('chat');
      } else {
        addBot({
          text: res.reply,
          chips: res.chips && res.chips.length ? res.chips : undefined,
        });
        setStep('chat');
      }
    } catch (err: any) {
      addBot({
        text: `I couldn't reach the Support Engine right now: **${err?.message || String(err)}**`,
        chips: ['Check ticket status'],
      });
    } finally {
      setBusy(false);
    }
  };

  const addFiles = async (files: File[]) => {
    if (!files.length) return;
    const added: PendingAttachment[] = [];
    for (const f of files) {
      if (pendingFiles.length + added.length >= 3) break;
      if (f.size > 5 * 1024 * 1024) {
        addBot({ text: `Skipped **${f.name}** (exceeds 5 MB limit).` });
        continue;
      }
      try {
        const b64 = await fileToBase64(f);
        const safeName = f.name && f.name !== 'image.png'
          ? f.name
          : `screenshot-${Date.now()}-${added.length + 1}.${(f.type.split('/')[1] || 'png').replace(/[^a-z0-9]/gi, '')}`;
        added.push({
          file_name: safeName,
          content_type: f.type || 'image/png',
          data_base64: b64,
          size: f.size,
        });
      } catch {}
    }
    if (added.length) {
      setPendingFiles((prev) => [...prev, ...added].slice(0, 3));
    }
  };

  const handleFilePick = async (files: FileList | null) => {
    if (!files || !files.length) return;
    await addFiles(Array.from(files));
    if (fileRef.current) fileRef.current.value = '';
  };

  const handlePaste = (e: any) => {
    const items = e.clipboardData?.items;
    if (!items || !items.length) return;
    const pastedImages: File[] = [];
    for (const item of Array.from(items) as any[]) {
      if (item && typeof item.type === 'string' && item.type.startsWith('image/')) {
        const f = item.getAsFile?.();
        if (f) pastedImages.push(f);
      }
    }
    if (pastedImages.length > 0) {
      e.preventDefault();
      void addFiles(pastedImages);
    }
  };

  const handleUserMessage = async (rawText: string) => {
    const text = rawText.trim();
    if ((!text && pendingFiles.length === 0) || busy) return;
    const effectiveText = text || 'Please inspect the attached screenshot and help me resolve this issue.';
    const lower = effectiveText.toLowerCase();
    const nextHistory = [...messages, { id: uid(), role: 'user' as const, text: effectiveText }];
    const msgImages = step === 'chat' && pendingFiles.length > 0
      ? pendingFiles.map((f) => ({ file_name: f.file_name, data_base64: f.data_base64 }))
      : undefined;
    addUser(effectiveText, msgImages);
    setInput('');

    if (lower === 'cancel' || lower === 'reset' || lower === 'start over') {
      resetChat();
      return;
    }

    if (liveChat && liveChat.state !== 'ended') {
      setBusy(true);
      try {
        const email = await getEmail();
        await apiFetch(`${apiBase}/tickets/${encodeURIComponent(liveChat.ticketNumber)}/chat/messages`, {
          method: 'POST',
          body: JSON.stringify({ body: effectiveText, author_email: email }),
        });
      } catch (err: any) {
        addBot({ text: `Message failed to send: **${err?.message || String(err)}**` });
      } finally {
        setBusy(false);
      }
      return;
    }

    if (lower === 'check ticket status') {
      await showRecentTicketsPrompt('status');
      return;
    }

    if (lower === 'escalate / reopen ticket') {
      await showRecentTicketsPrompt('escalate');
      return;
    }

    if (lower === 'report an issue' || lower === 'report another issue') {
      setStep('chat');
      addBot({ text: `Go ahead and describe what happened (or attach a screenshot with **📎**) — I'll analyze and resolve it or open a ticket automatically!` });
      return;
    }

    if (step === 'await_status_ref') {
      const num = extractTicketNumber(effectiveText);
      if (!num) {
        addBot({ text: 'Please enter a valid ticket number (e.g. `1008`).' });
        return;
      }
      await lookupTicket(num);
      return;
    }

    if (step === 'await_escalate_ref') {
      const num = extractTicketNumber(effectiveText);
      if (!num) {
        addBot({ text: 'Please enter a valid ticket number to escalate (e.g. `1008`).' });
        return;
      }
      startEscalate(num);
      return;
    }

    if (step === 'await_escalate_reason') {
      await performEscalation(escalateRef, effectiveText);
      return;
    }

    if (step === 'l2_title') {
      setDraft((d) => ({ ...d, title: effectiveText.slice(0, 200) }));
      setStep('l2_category');
      addBot({
        text: 'What kind of issue is this?',
        chips: ['Bug', 'Crash', 'UI Glitch', 'Performance', 'Feature'],
      });
      return;
    }

    if (step === 'l2_category') {
      let category = 'bug';
      if (/crash|error|exception/i.test(lower)) category = 'crash';
      else if (/ui|glitch|layout|style|visual/i.test(lower)) category = 'ui';
      else if (/slow|perf|lag|hang|timeout/i.test(lower)) category = 'performance';
      else if (/feature|request|how/i.test(lower)) category = 'feature';
      setDraft((d) => ({ ...d, category }));
      setStep('l2_severity');
      addBot({
        text: 'How severe is the impact?',
        chips: ['Low', 'Medium', 'High', 'Critical'],
      });
      return;
    }

    if (step === 'l2_severity') {
      let severity = 'medium';
      if (/crit|block|urgent/i.test(lower)) severity = 'critical';
      else if (/high|major/i.test(lower)) severity = 'high';
      else if (/low|minor|cosmetic/i.test(lower)) severity = 'low';
      setDraft((d) => ({ ...d, severity }));
      setStep('l2_attachment');
      addBot({
        text: pendingFiles.length
          ? `I have **${pendingFiles.length}** screenshot(s) ready. Attach another with **📎** or click **Continue**.`
          : 'Would you like to attach a **screenshot**? Use **📎** below (our AI inspects screenshots automatically), or click **Skip**.',
        chips: pendingFiles.length ? ['Continue'] : ['Skip screenshot'],
      });
      return;
    }

    if (step === 'l2_attachment') {
      setStep('l2_steps');
      addBot({
        text: 'Any optional **steps to reproduce**? Type them below, or click **Skip & Submit**.',
        chips: ['Skip & Submit'],
      });
      return;
    }

    if (step === 'l2_steps') {
      const stepsText = /skip/i.test(lower) ? '' : effectiveText;
      const finalDraft: DraftTicket = { ...draft, steps_to_reproduce: stepsText };
      setDraft(finalDraft);
      await submitL2Draft(finalDraft);
      return;
    }

    // Straight to the AI smart agent — NO static questionnaire!
    await sendToSmartAgent(effectiveText, nextHistory);
  };

  const renderCard = (msg: ChatMessage) => {
    const bundle = msg.bundle;
    if (!bundle?.ticket) return null;
    const t = bundle.ticket;
    const tier = String(t.tier || 'L2').toUpperCase();
    const isL1 = tier === 'L1';
    const isClosed = String(t.status || '').toUpperCase() === 'CLOSED';
    const cardCls = isClosed ? 'closed' : isL1 ? 'l1' : 'l2';
    const resolutionText = bundle.resolution || t.ai_resolution || t.dev_resolution_notes || '';
    const adminNote = t.admin_feedback_notes || '';
    const isStatusCard = msg.cardKind === 'status';
    const isL2OrEscalated = !isL1 || Boolean(t.escalated_to_l2) || msg.cardKind === 'escalated';
    const showEscalate = msg.cardKind !== 'escalated' && (isL1 || isClosed);
    const showConnectDev = isL2OrEscalated && !isClosed;

    return (
      <div className={`vtab-bot-card ${cardCls}`}>
        <div className="vtab-bot-card-head">
          <span className="vtab-bot-ticket-id">Ticket #{t.ticket_number}</span>
          <span className={`vtab-bot-badge ${statusBadgeTone(t)}`}>{formatStatus(t)}</span>
        </div>
        <div className="vtab-bot-card-title">{t.title}</div>
        <div className="vtab-bot-badges">
          <span className={`vtab-bot-badge ${isL1 ? 'teal' : 'purple'}`}>
            {t.escalated_to_l2 ? 'L2 (Escalated)' : tier}
          </span>
          <span className="vtab-bot-badge slate">{formatSource(t.source)}</span>
          <span className="vtab-bot-badge amber">{String(t.severity || 'medium').toUpperCase()}</span>
        </div>
        <div className="vtab-bot-card-meta">
          Reported by <b>{t.reporter_email || '—'}</b>
        </div>
        {isStatusCard ? (
          <div className="vtab-bot-card-note">
            <MiniMarkdown text={warmStatusMessage(t)} />
          </div>
        ) : (
          <>
            {resolutionText && (
              <div className="vtab-bot-card-note">
                <MiniMarkdown text={resolutionText} />
              </div>
            )}
            {adminNote && (
              <div className="vtab-bot-card-note">
                <b>Admin note:</b> {adminNote}
              </div>
            )}
            {!resolutionText && bundle.ai_classification?.reasoning && (
              <div className="vtab-bot-card-note">
                <b>AI Triage:</b> {bundle.ai_classification.reasoning}
              </div>
            )}
          </>
        )}
        {(showEscalate || showConnectDev) && (
          <div className="vtab-bot-card-actions">
            {showConnectDev && (
              <button
                type="button"
                className="vtab-bot-mini-btn primary"
                disabled={busy}
                onClick={() => void connectToDeveloper(String(t.ticket_number))}
              >
                💬 Connect to Developer
              </button>
            )}
            {showEscalate && (
              <button
                type="button"
                className="vtab-bot-mini-btn danger"
                disabled={busy}
                onClick={() => startEscalate(String(t.ticket_number))}
              >
                {isClosed ? 'Reopen & Escalate to L2' : 'Escalate to L2'}
              </button>
            )}
          </div>
        )}
      </div>
    );
  };

  if (!open) {
    return (
      <button
        type="button"
        className="vtab-bot-fab"
        onClick={() => setOpen(true)}
        aria-label="Open VTAB Support Assistant"
        title="VTAB Support Assistant"
      >
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.1" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z" />
        </svg>
        <span className="vtab-bot-fab-dot" aria-hidden="true" />
      </button>
    );
  }

  return (
    <section className="vtab-bot-panel" role="dialog" aria-label="VTAB Support Assistant">
      <header className="vtab-bot-header">
        <div className="vtab-bot-brand">
          <div className="vtab-bot-avatar">V</div>
          <div className="vtab-bot-title">
            <strong>VTAB Support Assistant</strong>
            <span>L1 AI + Ticketing Engine</span>
          </div>
        </div>
        <div className="vtab-bot-header-actions">
          <button type="button" className="vtab-bot-icon-btn" title="Start new conversation" onClick={resetChat}>
            ↻
          </button>
          <button type="button" className="vtab-bot-icon-btn" title="Minimize" onClick={() => setOpen(false)}>
            ×
          </button>
        </div>
      </header>

      <div className="vtab-bot-context">
        <span>Context: <b>{contextLabel}</b></span>
        {workspaceId && <span>{String(workspaceId).slice(0, 22)}</span>}
      </div>

      {liveChat && liveChat.state !== 'ended' && (
        <div className={`vtab-bot-live-bar${liveChat.state === 'accepted' ? ' accepted' : ''}`}>
          <span>
            <span className="vtab-bot-live-dot" />
            {liveChat.state === 'accepted'
              ? <>Live with <b>{liveChat.developer || 'Developer'}</b> · #{liveChat.ticketNumber}</>
              : <>Waiting for developer on <b>#{liveChat.ticketNumber}</b>…</>}
          </span>
          <button
            type="button"
            className="vtab-bot-live-leave"
            onClick={() => {
              setLiveChat(null);
              addBot({ text: `Left live chat view for **#${liveChat.ticketNumber}**. You're back with the Support Assistant.` });
            }}
          >
            Leave
          </button>
        </div>
      )}

      <div className="vtab-bot-messages" ref={scrollRef}>
        {messages.map((m) => (
          <div key={m.id} className={`vtab-bot-msg ${m.role}`}>
            {m.role === 'dev' && m.sender && (
              <span className="vtab-bot-sender">Developer · {m.sender}</span>
            )}
            {m.images && m.images.length > 0 && (
              <div className="vtab-bot-msg-images">
                {m.images.map((img, idx) => (
                  <img key={`${img.file_name}-${idx}`} src={img.data_base64} alt={img.file_name} title={img.file_name} />
                ))}
              </div>
            )}
            {m.text && (
              <div className="vtab-bot-bubble">
                <MiniMarkdown text={m.text} />
              </div>
            )}
            {m.bundle && renderCard(m)}
            {m.chips && m.chips.length > 0 && (
              <div className="vtab-bot-chips">
                {m.chips.map((c) => (
                  <button
                    key={c}
                    type="button"
                    className="vtab-bot-chip"
                    disabled={busy}
                    onClick={() => void handleUserMessage(c)}
                  >
                    {c}
                  </button>
                ))}
              </div>
            )}
          </div>
        ))}
        {busy && (
          <div className="vtab-bot-msg bot">
            <div className="vtab-bot-bubble vtab-bot-typing">
              <span className="vtab-bot-dots"><span /><span /><span /></span>
              <span>Analyzing with L1 AI…</span>
            </div>
          </div>
        )}
      </div>

      {pendingFiles.length > 0 && (
        <div className="vtab-bot-attachments">
          {pendingFiles.map((f, i) => (
            <div key={`${f.file_name}-${i}`} className="vtab-bot-att-thumb" title={f.file_name}>
              <img src={f.data_base64} alt={f.file_name} />
              <button
                type="button"
                aria-label="Remove attachment"
                onClick={() => setPendingFiles((prev) => prev.filter((_, idx) => idx !== i))}
              >
                ×
              </button>
            </div>
          ))}
        </div>
      )}

      <div className="vtab-bot-composer">
        <input
          ref={fileRef}
          type="file"
          multiple
          accept="image/*"
          style={{ display: 'none' }}
          onChange={(e) => void handleFilePick(e.target.files)}
        />
        <button
          type="button"
          className="vtab-bot-tool-btn"
          title="Attach screenshot (max 3 images, 5 MB each)"
          onClick={() => fileRef.current?.click()}
          disabled={busy || pendingFiles.length >= 3}
        >
          📎
        </button>
        <textarea
          rows={1}
          value={input}
          disabled={busy}
          placeholder="Ask, paste screenshot, or #ticket…"
          onPaste={handlePaste}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault();
              void handleUserMessage(input);
            }
          }}
        />
        <button
          type="button"
          className="vtab-bot-send-btn"
          disabled={busy || (!input.trim() && pendingFiles.length === 0)}
          onClick={() => void handleUserMessage(input)}
        >
          Send
        </button>
      </div>
    </section>
  );
}
