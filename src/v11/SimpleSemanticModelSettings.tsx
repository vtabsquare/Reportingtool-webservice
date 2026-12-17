import { useEffect, useMemo, useState } from 'react';
import { api } from '../api';
import { CLOUD_CONNECTOR_TYPES, CONNECTOR_FORMS, ConnectorFields, connectorPayload, connectorType, initialConnectorState, missingConnectorFields } from './connectorForms';

type Bridge={id:string;name:string;machine_name:string;status:string;last_heartbeat?:string;version?:string;enabled:boolean};
type Connection={id:string;name:string;source_type:string;status?:string;last_error?:string;last_tested_at?:string;gateway_id?:string;connection_config?:any;table_mappings?:any[]};
type Runtime={workspace_id:string;source_manifest?:any;connections:Connection[];schedule?:any;parameters?:any[];readiness?:{refresh_ready:boolean;blockers:string[]}};
type Model={id:string;name:string;workspace_id:string};
type Source={id:string;name:string;type:string;mode:string;configuration:any;tables:any[]};

const canManage=(role:string)=>['Admin','Member','Contributor','Owner','Co-Owner'].includes(role);
const when=(value?:string)=>value?new Date(value).toLocaleString():'Never';
const normalType=(value:any)=>{const key=String(value||'').toLowerCase();if(key.includes('postgres'))return'postgresql';if(key.includes('sqlserver')||key.includes('sql_server')||key.includes('mssql'))return'sqlserver';if(key.includes('mysql'))return'mysql';if(key.includes('snowflake'))return'snowflake';if(key.includes('sheet'))return'google_sheets';return connectorType(key)||'unknown'};
const typeLabel=(value:string)=>({postgresql:'PostgreSQL',sqlserver:'SQL Server',mysql:'MySQL',snowflake:'Snowflake',google_sheets:'Google Sheets',rest:'REST API'} as any)[normalType(value)]||CONNECTOR_FORMS[normalType(value)]?.label||value||'Source';
const sourceKey=(source:Source)=>`${normalType(source.type)}|${source.configuration?.account||source.configuration?.host||source.configuration?.server||source.configuration?.serverHostname||source.configuration?.projectId||source.configuration?.url||source.configuration?.baseUrl||''}|${source.configuration?.database||source.configuration?.serviceName||source.configuration?.catalog||source.configuration?.dataset||source.configuration?.relativePath||''}|${source.configuration?.warehouse||source.configuration?.httpPath||''}|${source.configuration?.catalog?source.configuration?.schema||'':''}`;
const schedulePreset=(schedule:any)=>{const label=String(schedule?.interval_label||'').toLowerCase(),cron=String(schedule?.cron_expr||'');if(label.includes('hour')||cron==='0 * * * *')return'hourly';if(label.includes('week')||/\s[1-7]$/.test(cron))return'weekly';return'daily'};
const scheduleTime=(schedule:any)=>{const parts=String(schedule?.cron_expr||'0 6 * * *').trim().split(/\s+/);return `${String(Number(parts[1])||0).padStart(2,'0')}:${String(Number(parts[0])||0).padStart(2,'0')}`};
const cronFor=(preset:string,time:string)=>{const[hour,minute]=time.split(':').map(Number);if(preset==='hourly')return'0 * * * *';if(preset==='weekly')return`${minute||0} ${hour||0} * * 1`;return`${minute||0} ${hour||0} * * *`};

function sourcesFrom(runtime:Runtime):Source[]{
  const raw=runtime.source_manifest?.sources||[];
  const grouped=new Map<string,Source>();
  raw.forEach((item:any,index:number)=>{
    const type=normalType(item.type||item.sourceType);
    if(['managed_file','published_data','snapshot','file'].includes(type))return;
    const source:Source={id:String(item.id||`source-${index+1}`),name:String(item.name||typeLabel(type)),type,mode:String(item.storageMode||item.mode||'Import'),configuration:item.configuration||{},tables:item.tables||[]};
    const key=sourceKey(source),current=grouped.get(key);
    if(current)current.tables=[...current.tables,...source.tables];else grouped.set(key,source);
  });
  return [...grouped.values()];
}

export default function SimpleSemanticModelSettings({model,runtime,role,onReload}:{model:Model;runtime:Runtime;role:string;onReload:()=>Promise<void>}){
  const sources=useMemo(()=>sourcesFrom(runtime),[runtime.source_manifest]);
  const[bridges,setBridges]=useState<Bridge[]>([]),[bridgeId,setBridgeId]=useState(''),[binding,setBinding]=useState<any>(null),[busy,setBusy]=useState(false),[refreshBusy,setRefreshBusy]=useState(false),[refreshState,setRefreshState]=useState<any>(null),[message,setMessage]=useState(''),[error,setError]=useState(''),[editing,setEditing]=useState<Source|null>(null),[scheduleBusy,setScheduleBusy]=useState(false),[schedule,setSchedule]=useState<any>({enabled:runtime.schedule?.status!=='paused',preset:schedulePreset(runtime.schedule),time:scheduleTime(runtime.schedule),timezone:runtime.schedule?.timezone||Intl.DateTimeFormat().resolvedOptions().timeZone||'UTC',notify_on_failure:runtime.schedule?.notify_on_failure!==false,notify_on_success:runtime.schedule?.notify_on_success===true,retry_count:runtime.schedule?.retry_count??3,retry_interval_minutes:runtime.schedule?.retry_interval_minutes??5,timeout_minutes:runtime.schedule?.timeout_minutes??30});
  useEffect(()=>{setSchedule({enabled:runtime.schedule?.status!=='paused',preset:schedulePreset(runtime.schedule),time:scheduleTime(runtime.schedule),timezone:runtime.schedule?.timezone||Intl.DateTimeFormat().resolvedOptions().timeZone||'UTC',notify_on_failure:runtime.schedule?.notify_on_failure!==false,notify_on_success:runtime.schedule?.notify_on_success===true,retry_count:runtime.schedule?.retry_count??3,retry_interval_minutes:runtime.schedule?.retry_interval_minutes??5,timeout_minutes:runtime.schedule?.timeout_minutes??30})},[runtime.schedule]);
  const loadBridges=async()=>{setBusy(true);setError('');try{const[list,current]=await Promise.all([api<Bridge[]>(`/service/workspaces/${model.workspace_id}/data-bridges`),api<any>(`/service/semantic-models/${model.id}/data-bridge`)]);const savedId=String(current?.bridge_id||'');const savedBridge=current?.bridge||list.find(item=>item.id===savedId)||null;setBridges(list);setBinding({...current,bridge_id:savedId||null,bridge:savedBridge});setBridgeId(savedId)}catch(e:any){setError(e?.message||String(e))}finally{setBusy(false)}};
  useEffect(()=>{void loadBridges()},[model.id,model.workspace_id]);
  const saveBridge=async()=>{setBusy(true);setError('');setMessage('');try{const result=await api<any>(`/service/semantic-models/${model.id}/data-bridge`,{method:'PUT',body:JSON.stringify({bridgeId})});setBinding(result);setMessage(bridgeId?'Desktop Data Bridge connected to this Unified Data Model.':'Data Bridge mapping removed.');await loadBridges()}catch(e:any){setError(e?.message||String(e));setBusy(false)}};
  const runRefresh=async()=>{setRefreshBusy(true);setError('');setMessage('');try{const queued=await api<any>(`/service/semantic-models/${model.id}/bridge-refresh`,{method:'POST'});const jobId=queued.job_id;if(!jobId)throw new Error('Services did not return a refresh job.');setRefreshState({status:'queued'});for(let attempt=0;attempt<90;attempt++){await new Promise(resolve=>setTimeout(resolve,2000));const state=await api<any>(`/service/semantic-models/${model.id}/bridge-refresh/${jobId}`);setRefreshState(state);if(state.status==='succeeded'){setMessage(`Refresh completed. ${Number(state.result?.rows||0).toLocaleString()} rows loaded.`);await onReload();return}if(state.status==='failed')throw new Error(state.error_message||'Data Bridge refresh failed.')}throw new Error('Refresh is still running. You can close this window and check Refresh History later.')}catch(e:any){setError(e?.message||String(e))}finally{setRefreshBusy(false)}};
  // Two sources can share a type (for example, two Databricks catalogs), so match
  // the mapped tables first, then the name, and the type alone only when unclaimed.
  const tablesOf=(source:Source)=>new Set((source.tables||[]).map((t:any)=>String(t.modelTable||t.table||t.name||'').trim()).filter(Boolean));
  const connectionFor=(source:Source)=>{
    const sameType=runtime.connections.filter(c=>normalType(c.source_type)===normalType(source.type));
    const mapsTable=(c:Connection,s:Source)=>{const names=tablesOf(s);return(c.table_mappings||[]).some((m:any)=>names.has(String(m?.table||'').trim()))};
    return sameType.find(c=>mapsTable(c,source))||runtime.connections.find(c=>c.name&&c.name===source.name&&c.source_type!=='managed_file')
      ||sameType.find(c=>!sources.some(other=>other!==source&&(other.name===c.name||mapsTable(c,other))));
  };
  const boundBridge:Bridge|null=binding?.bridge||bridges.find(b=>b.id===binding?.bridge_id)||null;
  const bridgeOnline=boundBridge?.status==='online';
  const allCloud=sources.length>0&&sources.every(s=>['google_sheets','rest','odata','graphql','sharepoint','onedrive','google_drive','azure_blob','adls_gen2','s3','gcs','salesforce','dynamics365','servicenow','jira','github',...CLOUD_CONNECTOR_TYPES].includes(normalType(s.type)));
  const direct=sources.length>0&&sources.every(s=>connectionFor(s)?.status==='connected');
  const cloudReady=allCloud&&sources.every(s=>connectionFor(s)?.status==='connected');
  const canRefresh=sources.length>0&&(cloudReady||bridgeOnline||runtime.readiness?.refresh_ready===true);
  const saveSchedule=async()=>{if(!canRefresh)return;setScheduleBusy(true);setError('');setMessage('');try{const labels:any={hourly:'Hourly',daily:`Daily at ${schedule.time}`,weekly:`Weekly on Monday at ${schedule.time}`};await api(`/service/semantic-models/${model.id}/schedule`,{method:'PUT',body:JSON.stringify({enabled:schedule.enabled,cron_expr:cronFor(schedule.preset,schedule.time),interval_label:labels[schedule.preset],timezone:schedule.timezone,notify_on_failure:schedule.notify_on_failure,notify_on_success:schedule.notify_on_success,notification_channels:['in_app','email'],retry_count:schedule.retry_count,retry_interval_minutes:schedule.retry_interval_minutes,timeout_minutes:schedule.timeout_minutes})});setMessage(schedule.enabled?'Scheduled refresh saved and activated.':'Scheduled refresh saved in paused state.');await onReload()}catch(e:any){setError(e?.message||String(e))}finally{setScheduleBusy(false)}};
  return <div className="pbi-settings-wrap" style={{maxWidth:900}}><h2 style={{marginTop:0}}>Unified Data Model Settings</h2><p style={hint}>Only data connectivity and refresh settings are shown here. Model tables and published snapshot versions remain part of the Unified Data Model, not connection settings.</p>{error&&<Notice error>{error}</Notice>}{message&&<Notice>{message}</Notice>}
    <Section title="1. Data sources"><p style={hint}>Each original database or cloud endpoint appears once, even when it supplies multiple model tables.</p>{sources.length?<div className="pbi-source-grid" style={sourceGrid}><b>Source</b><b>Type</b><b>Mode</b><b>Status</b><span/>{sources.map(source=>{const connection=connectionFor(source);const local=/^(localhost|127\.0\.0\.1|::1)$/i.test(String(source.configuration?.host||source.configuration?.server||''));const status=connection?.status==='connected'?'Connected':local&&bridgeOnline?'Bridge online':'Setup required';return <div key={source.id} style={{display:'contents'}}><span><b style={{display:'block'}}>{source.name}</b>{source.configuration?.database&&<small style={hint}>{source.configuration.database}</small>}</span><span>{typeLabel(source.type)}</span><span>{source.mode}</span><span style={{color:status==='Connected'||status==='Bridge online'?'#166534':'#b45309',fontWeight:700}}>{status}</span><button disabled={!canManage(role)||local} style={link} onClick={()=>setEditing(source)}>{local?'Uses Data Bridge':connection?'Edit':'Configure'}</button></div>})}</div>:<Empty text="This published model contains imported data but no source identity. It was created before PostgreSQL source metadata was retained. In Desktop, reconnect to PostgreSQL, reimport the report tables once, save, and republish. The password remains local; Services will then show one PostgreSQL source entry."/>}</Section>
    <Section title="2. Desktop Data Bridge"><p style={hint}>Use this only for localhost or private-network sources. Open Desktop Settings → Data Bridge on the database computer, select this workspace, and connect it.</p><div className="pbi-bridge-card" style={bridgeCard}><div><b>{boundBridge?.name||'No bridge selected'}</b><small>{boundBridge?`${boundBridge.machine_name} · ${boundBridge.status} · Last seen ${when(boundBridge.last_heartbeat)}`:'Select an online Desktop bridge below and save it.'}</small></div><span className={`pbi-bridge-status-pill ${bridgeOnline?'online':'offline'}`} style={{...statusPill,background:bridgeOnline?'var(--svc-status-bg, #dcfce7)':'var(--svc-surface-3, #f1f5f9)',color:bridgeOnline?'var(--svc-status-color, #166534)':'var(--svc-muted, #64748b)'}}>{bridgeOnline?'Online':boundBridge?'Offline':'Not selected'}</span></div><div style={{display:'flex',gap:9,alignItems:'end'}}><label style={{...label,flex:1}}>Available bridge<select className="pbi-settings-control" value={bridgeId} disabled={!canManage(role)||busy} onChange={e=>setBridgeId(e.target.value)} style={control}><option value="">No bridge</option>{bridges.map(bridge=><option key={bridge.id} value={bridge.id} disabled={bridge.status!=='online'}>{bridge.name} · {bridge.machine_name} · {bridge.status}</option>)}</select></label><button disabled={!canManage(role)||busy||bridgeId===String(binding?.bridge_id||'')||(!!bridgeId&&bridges.find(b=>b.id===bridgeId)?.status!=='online')} className="pbi-settings-btn-primary" style={primary} onClick={()=>void saveBridge()}>{busy?'Checking…':'Save bridge'}</button><button disabled={busy} className="pbi-settings-btn-secondary" style={secondary} onClick={()=>void loadBridges()}>Refresh status</button></div>{!bridges.length&&<Empty text="No Desktop Data Bridge is registered in this workspace."/>}</Section>
    <Section title="3. Refresh"><p style={hint}>{allCloud?'Cloud data sources (such as Google Sheets) are refreshed directly by Services in the cloud.':direct?'These sources are refreshed directly by Services with the encrypted credentials saved above. No Data Bridge is needed.':'Refresh requests are executed on the selected Desktop Data Bridge. Database credentials remain protected on that computer and are never returned to Services.'}</p>{canRefresh?<div className="pbi-settings-ready" style={ready}><span>Ready for manual refresh{refreshState?.status?` · ${refreshState.status}`:''}</span><button disabled={refreshBusy} className="pbi-settings-btn-primary" style={primary} onClick={()=>void runRefresh()}>{refreshBusy?'Refreshing…':'Refresh now'}</button></div>:<div className="pbi-settings-warning" style={warning}><b>Refresh is not ready.</b><span>{!sources.length?'Republish from the updated Desktop so the Unified Data Model includes its source identity.':allCloud?'Configure and connect all cloud data sources above.':!boundBridge?'Configure every data source above, or select and save a Desktop Data Bridge for private databases.':'Open VTAB Desktop and wait for the bridge to become Online.'}</span></div>}
      <div className="pbi-settings-tip" style={{marginTop:12,padding:'10px 14px',background:'var(--svc-success-bg, #f0fdf4)',border:'1px solid var(--svc-success-border, #bbf7d0)',borderRadius:8,display:'flex',alignItems:'center',gap:8}}>
        <span style={{color:'var(--svc-success-title, #166534)',fontWeight:600,fontSize:13}}>✓ Durable refresh notifications</span>
        <span style={{color:'var(--svc-success-text, #15803d)',fontSize:12}}>— In-app and email delivery follows the schedule choices below and the configured email provider.</span>
      </div>
    </Section>
    <Section title="4. Scheduled refresh"><p style={hint}>Run refresh automatically without opening Desktop. The service uses the connection and table mappings above and keeps the previous snapshot online if a run fails.</p>{canRefresh?<><div style={formGrid}><label style={label}>Frequency<select className="pbi-settings-control" value={schedule.preset} onChange={e=>setSchedule({...schedule,preset:e.target.value})} style={control}><option value="hourly">Hourly</option><option value="daily">Daily</option><option value="weekly">Weekly · Monday</option></select></label>{schedule.preset!=='hourly'&&<Field label="Run time" type="time" value={schedule.time} onChange={value=>setSchedule({...schedule,time:value})}/>}<label style={label}>Time zone<select className="pbi-settings-control" value={schedule.timezone} onChange={e=>setSchedule({...schedule,timezone:e.target.value})} style={control}>{Array.from(new Set([Intl.DateTimeFormat().resolvedOptions().timeZone,'Asia/Kolkata','UTC','America/New_York','Europe/London'])).filter(Boolean).map(zone=><option key={zone} value={zone}>{zone}</option>)}</select></label><label style={checkLabel}><input type="checkbox" checked={schedule.enabled} onChange={e=>setSchedule({...schedule,enabled:e.target.checked})}/>Enable automatic refresh</label><label style={checkLabel}><input type="checkbox" checked={schedule.notify_on_failure} onChange={e=>setSchedule({...schedule,notify_on_failure:e.target.checked})}/>Notify on failure</label><label style={checkLabel}><input type="checkbox" checked={schedule.notify_on_success} onChange={e=>setSchedule({...schedule,notify_on_success:e.target.checked})}/>Notify on success</label></div><div style={{display:'flex',justifyContent:'space-between',alignItems:'center',gap:12,marginTop:14}}><small style={hint}>{runtime.schedule?`Current status: ${runtime.schedule.status||'active'} · Next run ${when(runtime.schedule.next_run)}`:'No schedule saved yet.'}</small><button disabled={!canManage(role)||scheduleBusy} className="pbi-settings-btn-primary" style={primary} onClick={()=>void saveSchedule()}>{scheduleBusy?'Saving…':'Save schedule'}</button></div></>:<div style={warning}><b>Finish refresh setup first.</b><span>A schedule can be activated after the data source or Desktop Data Bridge is ready.</span></div>}</Section>
    {!!runtime.parameters?.length&&<Section title="5. Parameters"><p style={hint}>{runtime.parameters.length} published parameter{runtime.parameters.length===1?' is':'s are'} available. Parameter values remain unchanged by this connectivity update.</p></Section>}
    {editing&&<DirectConnectionDialog modelId={model.id} source={editing} current={connectionFor(editing)} onClose={()=>setEditing(null)} onSaved={async()=>{setEditing(null);await onReload()}}/>}
  </div>;
}

function extractSheetName(item: any, fallback = ''): string {
  const direct = String(item?.sheet || item?.sheetName || item?.sheet_name || '').trim();
  if (direct) return direct;
  const range = String(item?.sheetRange || item?.sheet_range || '').trim();
  if (range.includes('!')) {
    const prefix = range.split('!')[0].trim().replace(/^'+|'+$/g, '').replace(/''/g, "'");
    if (prefix) return prefix;
  }
  const obj = String(item?.sourceObject || '').trim();
  if (obj && !/^imported_/i.test(obj)) return obj;
  return fallback;
}

function DirectConnectionDialog({modelId,source,current,onClose,onSaved}:{modelId:string;source:Source;current?:Connection;onClose:()=>void;onSaved:()=>Promise<void>}){
  const isGoogleSheets = normalType(source.type) === 'google_sheets';
  const isSnowflake = normalType(source.type) === 'snowflake';
  const platformType = CONNECTOR_FORMS[normalType(source.type)] ? normalType(source.type) : '';
  const sourceTables = (source.tables && source.tables.length > 0) ? source.tables : [{ modelTable: source.name }];
  const existingMap = new Map((current?.table_mappings || []).map((m: any) => [String(m?.table || '').trim(), m]));
  const manifestSheets = sourceTables.map((item: any) => extractSheetName(item)).filter(Boolean);
  const existingSheets = sourceTables.map((item: any) => {
    const t = String(item.modelTable || item.table || item.name || '').trim();
    return String(existingMap.get(t)?.sheet || '').trim();
  }).filter(Boolean);
  const clobberedDuplicateSheets =
    sourceTables.length > 1 &&
    new Set(manifestSheets).size > 1 &&
    existingSheets.length === sourceTables.length &&
    new Set(existingSheets).size === 1;

  const initialSheetMappings = sourceTables.map((item: any) => {
    const table = String(item.modelTable || item.table || item.name || '').trim();
    const existing: any = existingMap.get(table);
    const manifestSheet = extractSheetName(item);
    const fallbackSheet = sourceTables.length === 1
      ? (extractSheetName(source.configuration) || current?.connection_config?.sheet || source.name || 'Sheet1')
      : table;
    const resolvedSheet = clobberedDuplicateSheets
      ? (manifestSheet || fallbackSheet)
      : String(existing?.sheet || manifestSheet || fallbackSheet).trim();
    return {
      table,
      query: item.query || existing?.query || '',
      url: item.url || existing?.url || '',
      sheet: resolvedSheet,
      storage_path: item.managedStoragePath || existing?.storage_path || '',
    };
  }).filter((item: any) => item.table);

  const initial = {
    host: source.configuration?.host || source.configuration?.server || current?.connection_config?.host || '',
    port: source.configuration?.port || current?.connection_config?.port || (source.type === 'postgresql' ? 5432 : 1433),
    database: source.configuration?.database || current?.connection_config?.database || '',
    username: '',
    password: '',
    sslmode: current?.connection_config?.sslmode || 'require',
    url: current?.connection_config?.url || source.configuration?.url || '',
    sheet: initialSheetMappings[0]?.sheet || extractSheetName(source.configuration) || current?.connection_config?.sheet || source.name || 'Sheet1',
    sheetMappings: initialSheetMappings,
    account: source.configuration?.account || current?.connection_config?.account || '',
    warehouse: source.configuration?.warehouse || current?.connection_config?.warehouse || '',
    schema: source.configuration?.schema || current?.connection_config?.schema || '',
    role: source.configuration?.role || current?.connection_config?.role || '',
    authenticator: current?.connection_config?.authenticator || source.configuration?.authenticator || 'snowflake',
  };
  const [form, setForm] = useState<any>(() => platformType ? initialConnectorState(platformType, source.configuration, sourceTables, current) : initial), [busy, setBusy] = useState(false), [error, setError] = useState('');

  const payload = () => {
    if (platformType) return connectorPayload(platformType, String(source.type).toLowerCase(), source.name, form, current);
    if (isGoogleSheets) {
      const cleanUrl = String(form.url || '').trim();
      const mappings = (form.sheetMappings && form.sheetMappings.length > 0)
        ? form.sheetMappings
        : [{ table: source.name, sheet: String(form.sheet || '').trim() }];
      const primarySheet = String(
        mappings.length === 1 ? (form.sheet || mappings[0]?.sheet || '') : (mappings[0]?.sheet || form.sheet || '')
      ).trim();
      return {
        id: current?.id,
        name: source.name,
        source_type: 'google_sheets',
        connection_config: {
          url: cleanUrl,
          sheet: primarySheet,
        },
        credentials: {
          sheet_url: cleanUrl,
        },
        authentication_method: 'anonymous',
        privacy_level: 'organizational',
        encrypted_transport: true,
        table_mappings: mappings.map((item: any) => ({
          table: item.table,
          query: item.query || '',
          url: cleanUrl || item.url || source.configuration?.url || '',
          sheet: (mappings.length === 1 ? String(form.sheet || item.sheet || '').trim() : String(item.sheet || '').trim()) || item.table,
          storage_path: item.storage_path || '',
        })).filter((item: any) => item.table),
      };
    }

    if (isSnowflake) {
      return {
        id: current?.id,
        name: source.name,
        source_type: 'snowflake',
        connection_config: {
          account: form.account,
          warehouse: form.warehouse,
          database: form.database,
          schema: form.schema || undefined,
          role: form.role || undefined,
          user: form.username,
          authenticator: form.authenticator,
        },
        credentials: form.authenticator === 'oauth' ? { token: form.password } : { password: form.password },
        authentication_method: form.authenticator === 'oauth' ? 'oauth_token' : 'username_password',
        privacy_level: 'organizational',
        encrypted_transport: true,
        table_mappings: source.tables.map((item: any) => ({
          table: item.modelTable || item.table || item.name,
          query: item.query || '',
        })).filter((item: any) => item.table),
      };
    }

    return {
      id: current?.id,
      name: source.name,
      source_type: source.type,
      connection_config: {
        host: form.host,
        port: Number(form.port),
        database: form.database,
        sslmode: form.sslmode,
      },
      credentials: {
        username: form.username,
        password: form.password,
      },
      authentication_method: 'username_password',
      privacy_level: 'organizational',
      encrypted_transport: form.sslmode === 'require',
      table_mappings: source.tables.map((item: any) => ({
        table: item.modelTable || item.table || item.name,
        query: item.query || '',
        url: item.url || '',
        storage_path: item.managedStoragePath || '',
      })).filter((item: any) => item.table),
    };
  };

  const testAndSave = async () => {
    setBusy(true);
    setError('');
    try {
      const body = payload();
      const test = await api<any>(`/service/semantic-models/${modelId}/connections/test`, {
        method: 'POST',
        body: JSON.stringify(body),
      });
      if (!test.ok) throw new Error(test.message || 'Connection test failed.');
      await api(`/service/semantic-models/${modelId}/connections`, {
        method: 'POST',
        body: JSON.stringify(body),
      });
      await onSaved();
    } catch (e: any) {
      setError(e.message || String(e));
    } finally {
      setBusy(false);
    }
  };

  const missing = platformType ? missingConnectorFields(platformType, form, current) : [];
  const canSave = platformType
    ? !missing.length
    : isGoogleSheets
    ? Boolean(String(form.url || '').trim())
    : isSnowflake
    ? Boolean(form.account && form.warehouse && form.database && form.username && (current || form.password))
    : Boolean(form.host && form.database && form.username && (current || form.password));

  return (
    <div className="pbi-direct-conn-backdrop" style={backdrop} onMouseDown={onClose}>
      <section className="pbi-direct-conn-dialog" style={dialog} onMouseDown={e => e.stopPropagation()}>
        <h3 style={{ marginTop: 0 }}>
          {current ? 'Edit' : 'Configure'} {source.name}
        </h3>
        <p style={hint}>
          {platformType
            ? CONNECTOR_FORMS[platformType].hint
            : isGoogleSheets
            ? 'Connect directly to Google Sheets for automated data refresh. Ensure sharing access is set to "Anyone with the link can view".'
            : isSnowflake
            ? 'Use a Snowflake password or a Snowflake-issued OAuth access token for unattended service refresh. Interactive Google/Microsoft browser login remains a Desktop/Data Bridge flow.'
            : 'This direct connection is tested by Services. Use Desktop Data Bridge instead when the host is localhost or private.'}
        </p>
        {error && <Notice error>{error}</Notice>}
        {platformType ? (
          <ConnectorFields type={platformType} state={form} current={current} onChange={setForm} styles={{ label, control, grid: formGrid }} />
        ) : isGoogleSheets ? (
          <div style={{ display: 'grid', gap: 12 }}>
            <Field
              label="Google Sheets URL"
              value={form.url}
              onChange={value => setForm({ ...form, url: value })}
            />
            {form.sheetMappings?.length > 1 ? (
              <div style={{ display: 'grid', gap: 8 }}>
                <span style={{ fontSize: 12, fontWeight: 700, color: 'var(--svc-text, inherit)' }}>
                  Table → Worksheet mapping
                </span>
                <div style={{ display: 'grid', gap: 8, maxHeight: 220, overflowY: 'auto', paddingRight: 2 }}>
                  {form.sheetMappings.map((item: any, idx: number) => (
                    <div key={item.table} style={{ display: 'grid', gridTemplateColumns: 'minmax(140px, 1fr) minmax(160px, 1fr)', gap: 10, alignItems: 'center' }}>
                      <span style={{ fontSize: 12, fontWeight: 600, color: 'var(--svc-text, inherit)' }}>{item.table}</span>
                      <input
                        className="pbi-settings-control"
                        type="text"
                        value={item.sheet}
                        placeholder="Worksheet tab name"
                        onChange={e => {
                          const next = form.sheetMappings.map((entry: any, i: number) =>
                            i === idx ? { ...entry, sheet: e.target.value } : entry
                          );
                          setForm({ ...form, sheetMappings: next });
                        }}
                        style={control}
                      />
                    </div>
                  ))}
                </div>
              </div>
            ) : (
              <Field
                label="Worksheet name"
                value={form.sheet}
                onChange={value => {
                  const next = (form.sheetMappings || []).map((entry: any, i: number) =>
                    i === 0 ? { ...entry, sheet: value } : entry
                  );
                  setForm({ ...form, sheet: value, sheetMappings: next });
                }}
              />
            )}
            <div
              className="pbi-connection-tip"
              style={{
                padding: '10px 12px',
                background: 'var(--svc-success-bg, #f0fdf4)',
                border: '1px solid var(--svc-success-border, #bbf7d0)',
                borderRadius: 7,
                fontSize: 12,
                color: 'var(--svc-success-text, #166534)',
                lineHeight: 1.5,
              }}
            >
              💡 <b>Google Sheets Access:</b> In Google Sheets, click <b>Share</b> → set General access to <b>&ldquo;Anyone with the link&rdquo;</b> (Role: <b>Viewer</b>). Services will securely pull the latest sheet data during refresh.
            </div>
          </div>
        ) : isSnowflake ? (
          <div style={formGrid}>
            <Field label="Account identifier" value={form.account} onChange={value => setForm({ ...form, account: value })} />
            <Field label="Warehouse" value={form.warehouse} onChange={value => setForm({ ...form, warehouse: value })} />
            <Field label="Database" value={form.database} onChange={value => setForm({ ...form, database: value })} />
            <Field label="Schema (optional)" value={form.schema} onChange={value => setForm({ ...form, schema: value })} />
            <Field label="Role (optional)" value={form.role} onChange={value => setForm({ ...form, role: value })} />
            <label style={label}>Authentication<select className="pbi-settings-control" value={form.authenticator} onChange={e=>setForm({...form,authenticator:e.target.value,password:''})} style={control}><option value="snowflake">Username and password</option><option value="oauth">OAuth access token</option></select></label>
            <Field label="User" value={form.username} onChange={value => setForm({ ...form, username: value })} />
            <Field label={form.authenticator==='oauth'?'OAuth access token':'Password'} type="password" value={form.password} onChange={value => setForm({ ...form, password: value })} />
          </div>
        ) : (
          <div style={formGrid}>
            <Field label="Host / server" value={form.host} onChange={value => setForm({ ...form, host: value })} />
            <Field label="Port" value={form.port} onChange={value => setForm({ ...form, port: value })} />
            <Field label="Database" value={form.database} onChange={value => setForm({ ...form, database: value })} />
            <Field label="Username" value={form.username} onChange={value => setForm({ ...form, username: value })} />
            <Field label="Password" type="password" value={form.password} onChange={value => setForm({ ...form, password: value })} />
            <label style={label}>
              Encryption
              <select className="pbi-settings-control" value={form.sslmode} onChange={e => setForm({ ...form, sslmode: e.target.value })} style={control}>
                <option value="require">Required</option>
                <option value="prefer">Preferred</option>
                <option value="disable">Disabled</option>
              </select>
            </label>
          </div>
        )}
        {!!missing.length && <p style={{ ...hint, margin: '14px 0 0' }}>Still needed: {missing.join(', ')}.</p>}
        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 18 }}>
          <button onClick={onClose} className="pbi-settings-btn-secondary" style={secondary}>
            Cancel
          </button>
          <button
            disabled={busy || !canSave}
            onClick={() => void testAndSave()}
            className="pbi-settings-btn-primary"
            style={primary}
          >
            {busy ? 'Testing…' : 'Test and save'}
          </button>
        </div>
      </section>
    </div>
  );
}

function Field({label:caption,value,type='text',onChange}:{label:string;value:any;type?:string;onChange:(value:string)=>void}){return <label style={label}>{caption}<input className="pbi-settings-control" type={type} value={value} onChange={e=>onChange(e.target.value)} style={control}/></label>}
function Section({title,children}:{title:string;children:any}){return <details open className="pbi-settings-section" style={section}><summary className="pbi-settings-summary" style={summary}>{title}</summary><div style={{padding:'2px 16px 17px'}}>{children}</div></details>}
function Notice({children,error=false}:{children:any;error?:boolean}){return <div className={`pbi-settings-notice ${error?'error':'success'}`} style={{padding:11,marginBottom:11,border:`1px solid ${error?'#fecaca':'#bbf7d0'}`,background:error?'var(--svc-error-bg, #fef2f2)':'var(--svc-success-bg, #f0fdf4)',color:error?'var(--svc-error-text, #991b1b)':'var(--svc-success-text, #166534)',borderRadius:7,fontSize:12}}>{children}</div>}
function Empty({text}:{text:string}){return <div className="pbi-empty-box" style={{padding:14,border:'1px dashed var(--svc-border, #cbd5e1)',borderRadius:7,color:'var(--svc-muted, #64748b)',background:'var(--svc-surface-2, transparent)',fontSize:12,marginTop:10}}>{text}</div>}

const hint:React.CSSProperties={fontSize:12,color:'var(--svc-muted, #64748b)',lineHeight:1.55,marginTop:0};
const section:React.CSSProperties={border:'1px solid var(--svc-border, #e2e8f0)',borderRadius:9,marginBottom:12,background:'var(--svc-surface, #fff)',color:'var(--svc-text, inherit)'};
const summary:React.CSSProperties={padding:'14px 16px',fontWeight:800,fontSize:14,cursor:'pointer',color:'var(--svc-text, inherit)'};
const sourceGrid:React.CSSProperties={display:'grid',gridTemplateColumns:'minmax(190px,1fr) 120px 80px 120px 100px',gap:0,alignItems:'center',border:'1px solid var(--svc-border, #e5e7eb)',borderRadius:7,overflow:'hidden',fontSize:12,background:'var(--svc-surface-2, transparent)'};
const bridgeCard:React.CSSProperties={display:'flex',alignItems:'center',gap:12,padding:13,border:'1px solid var(--svc-border, #e5e7eb)',borderRadius:7,marginBottom:12,background:'var(--svc-surface-2, transparent)',color:'var(--svc-text, inherit)'};
const statusPill:React.CSSProperties={marginLeft:'auto',padding:'5px 9px',borderRadius:12,fontSize:11,fontWeight:800};
const label:React.CSSProperties={display:'grid',gap:5,fontSize:12,fontWeight:700,color:'var(--svc-text, inherit)'};
const checkLabel:React.CSSProperties={display:'flex',alignItems:'center',gap:8,minHeight:38,fontSize:12,fontWeight:700,color:'var(--svc-text, inherit)'};
const control:React.CSSProperties={height:38,border:'1px solid var(--svc-border, #cbd5e1)',borderRadius:6,padding:'7px 9px',background:'var(--svc-surface-2, #fff)',color:'var(--svc-text, inherit)'};
const secondary:React.CSSProperties={height:38,border:'1px solid var(--svc-border, #cbd5e1)',borderRadius:6,padding:'7px 12px',background:'var(--svc-surface-3, #fff)',color:'var(--svc-text, inherit)',fontWeight:700,cursor:'pointer'};
const primary:React.CSSProperties={...secondary,background:'#6d28d9',borderColor:'#6d28d9',color:'#fff'};
const link:React.CSSProperties={border:0,background:'transparent',color:'var(--svc-accent, #5b21b6)',fontWeight:700,cursor:'pointer',textAlign:'left'};
const ready:React.CSSProperties={display:'flex',alignItems:'center',justifyContent:'space-between',gap:12,padding:12,border:'1px solid var(--svc-success-border, #bbf7d0)',background:'var(--svc-success-bg, #f0fdf4)',color:'var(--svc-success-text, #166534)',borderRadius:7,fontSize:12,fontWeight:800};
const warning:React.CSSProperties={display:'grid',gap:4,padding:12,border:'1px solid var(--svc-warning-border, #fde68a)',background:'var(--svc-warning-bg, #fffbeb)',color:'var(--svc-warning-text, #92400e)',borderRadius:7,fontSize:12};
const backdrop:React.CSSProperties={position:'fixed',inset:0,zIndex:1500,background:'rgba(15,23,42,.6)',display:'grid',placeItems:'center',padding:20};
const dialog:React.CSSProperties={width:'min(650px,95vw)',maxHeight:'90vh',overflowY:'auto',background:'var(--svc-surface, #fff)',color:'var(--svc-text, inherit)',borderRadius:10,padding:22,boxShadow:'0 24px 60px rgba(15,23,42,.3)'};
const formGrid:React.CSSProperties={display:'grid',gridTemplateColumns:'1fr 1fr',gap:12};
