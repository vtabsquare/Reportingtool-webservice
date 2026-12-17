import { useEffect, useMemo, useState } from 'react';
import { BarChart2, Database, FileText, MoreHorizontal, Plus, FolderPlus, Upload, Search, RefreshCw, Share2, Users } from 'lucide-react';
import { api } from '../api';
import SimpleSemanticModelSettings from './SimpleSemanticModelSettings';
import { CLOUD_CONNECTOR_TYPES, CONNECTOR_FORMS, connectorType } from './connectorForms';
import RlsSecurityPanel from './RlsSecurityPanel';
import FabricModelView from './FabricModelView';

export type WorkspaceReport={id:string;itemKey?:string;itemType?:string;paginatedId?:string;name:string;published_at?:string;updated_at?:string;semantic_model_id?:string;role?:string};
export type SemanticModelAsset={id:string;workspace_id:string;report_id?:string;name:string;description?:string;status?:string;updated_at?:string;reports?:WorkspaceReport[];definition?:any};
type Workspace={id:string;name:string;role:string;is_personal?:boolean;access_scope?:'workspace'|'report';can_manage_workspace?:boolean};
type Connection={id:string;name:string;source_type:string;connection_config?:any;table_mappings?:any[];gateway_id?:string;authentication_method?:string;privacy_level?:string;encrypted_transport?:boolean;status?:string;last_tested_at?:string;last_error?:string};
type Gateway={id:string;name:string;status:string;last_heartbeat?:string;version?:string;execution_mode?:'service_network'|'on_premises_agent';description?:string;region?:string;allow_cloud_sources?:boolean};
type Parameter={name:string;data_type?:string;current_value?:any;default_value?:any;allowed_values?:any[]};
type Runtime={workspace_id:string;source_manifest?:any;connections:Connection[];gateways:Gateway[];schedule?:any;parameters:Parameter[];readiness?:{refresh_ready:boolean;required_tables:string[];mapped_tables:string[];missing_tables:string[];tested_connection_count:number;blockers:string[]}};
type Props={workspace:Workspace;reports:WorkspaceReport[];onOpenReport:(r:WorkspaceReport)=>void;onReportSettings:(r:WorkspaceReport)=>void;onShareReport:(r:WorkspaceReport)=>void;onDeleteReport:(r:WorkspaceReport)=>void;onRefresh:(m:SemanticModelAsset)=>void;onNewItem?:()=>void;otherWorkspaces?:Array<{id:string;name:string;report_count?:number}>;onSelectWorkspace?:(id:string)=>void;onRefreshSuccess?:()=>void};
type View='model'|'settings'|'security'|'history';
type Content={id:string;name:string;type:'Report'|'Paginated report'|'Unified Data Model';updated_at?:string;report?:WorkspaceReport;model?:SemanticModelAsset};
const canManage=(role?:string)=>['Admin','Member','Contributor','Owner','Co-Owner'].includes(String(role||''));
const canAccessSemanticModel=(role?:string)=>['Admin','Member','Contributor','Owner','Co-Owner'].includes(String(role||''));
const when=(value?:string)=>{if(!value)return '—';const d=new Date(value);return isNaN(d.getTime())?'—':d.toLocaleString()};
const getTimestamp=(val?:string|number|null):number=>{if(!val)return 0;const t=new Date(val).getTime();return isNaN(t)?0:t};
const formatModelName=(name?:string)=>(name||'').replace(/\bSemantic Model\b/gi,'Unified Data Model');
const CLOUD_SOURCE_TYPES = new Set([
  'google_sheets', 'rest', 'odata', 'graphql',
  'sharepoint', 'onedrive', 'google_drive',
  'azure_blob', 'adls_gen2', 's3', 'gcs',
  'salesforce', 'dynamics365', 'servicenow', 'jira', 'github',
  ...CLOUD_CONNECTOR_TYPES
]);
const cleanSourceType = (value: any) => {
  const key = String(value || '').toLowerCase();
  if (key.includes('postgres')) return 'postgresql';
  if (key.includes('sqlserver') || key.includes('sql_server') || key.includes('mssql')) return 'sqlserver';
  if (key.includes('mysql')) return 'mysql';
  if (key.includes('sheet')) return 'google_sheets';
  return connectorType(key) || 'unknown';
};

export default function SemanticModelService({workspace,reports,onOpenReport,onReportSettings,onShareReport,onDeleteReport,onNewItem,otherWorkspaces,onSelectWorkspace,onRefreshSuccess}:Props){
  const[models,setModels]=useState<SemanticModelAsset[]>([]),[busy,setBusy]=useState(false),[error,setError]=useState(''),[selected,setSelected]=useState<SemanticModelAsset|null>(null),[view,setView]=useState<View>('model'),[search,setSearch]=useState(''),[menu,setMenu]=useState<string|null>(null),[readiness,setReadiness]=useState<Record<string,Runtime['readiness']|'loading'>>({}),[pendingJobId,setPendingJobId]=useState(''),[sortColumn,setSortColumn]=useState<'name'|'status'|'type'|'refreshed'>('refreshed'),[sortDirection,setSortDirection]=useState<'asc'|'desc'>('desc');
  const handleSort=(col:'name'|'status'|'type'|'refreshed')=>{
    if(sortColumn===col){
      setSortDirection(prev=>(prev==='asc'?'desc':'asc'));
    }else{
      setSortColumn(col);
      setSortDirection(col==='refreshed'?'desc':'asc');
    }
  };
  const load=async()=>{
    setBusy(true);
    setError('');
    try{
      if(workspace.access_scope==='report'){setModels([]);setReadiness({});return}
      if(!canAccessSemanticModel(workspace.role)){setModels([]);setReadiness({});return}
      const next=await api<SemanticModelAsset[]>(`/service/workspaces/${encodeURIComponent(workspace.id)}/semantic-models`);
      setModels(next);
      const initial: Record<string, 'loading'> = {};
      next.forEach(m => { initial[m.id] = 'loading'; });
      setReadiness(initial);
      await Promise.all(next.map(async model=>{
        try{
          const[rt,binding]=await Promise.all([
            api<Runtime>(`/service/semantic-models/${model.id}/runtime`),
            api<any>(`/service/semantic-models/${model.id}/data-bridge`)
          ]);
          const sources=(rt.source_manifest?.sources||[]).filter((s:any)=>
            !['managed_file','published_data','snapshot','file'].includes(cleanSourceType(s.type||s.sourceType))
          );
          const allCloud = sources.length > 0 && sources.every((s: any) =>
            CLOUD_SOURCE_TYPES.has(cleanSourceType(s.type || s.sourceType))
          );
          const hasConnectedCloud = sources.length > 0 && sources.every((s: any) =>
            CLOUD_SOURCE_TYPES.has(cleanSourceType(s.type || s.sourceType)) &&
            (rt.connections || []).some((c: any) =>
              ((c.name && c.name === s.name) || cleanSourceType(c.source_type) === cleanSourceType(s.type || s.sourceType)) &&
              c.status === 'connected'
            )
          );
          const bridgeReady = !!sources.length && binding?.bridge?.status === 'online';
          const directReady = rt.readiness?.refresh_ready === true;
          const isReady = directReady || (allCloud && hasConnectedCloud) || bridgeReady;

          const blockers = isReady ? [] : (
            !sources.length
              ? ['Republish from the updated Desktop to include source identity.']
              : allCloud
              ? (rt.readiness?.blockers?.length ? rt.readiness.blockers : ['Configure and connect every cloud data source.'])
              : bridgeReady
              ? []
              : ['Connect an online Desktop Data Bridge or configure a direct connection.']
          );

          const bridgeReadiness: NonNullable<Runtime['readiness']> = {
            refresh_ready: isReady,
            required_tables: rt.readiness?.required_tables || [],
            mapped_tables: rt.readiness?.mapped_tables || [],
            missing_tables: rt.readiness?.missing_tables || [],
            tested_connection_count: rt.readiness?.tested_connection_count || (isReady ? 1 : 0),
            blockers,
          };
          setReadiness(prev => ({ ...prev, [model.id]: bridgeReadiness }));
        }catch{
          setReadiness(prev => ({
            ...prev,
            [model.id]: {
              refresh_ready: false,
              required_tables: [],
              mapped_tables: [],
              missing_tables: [],
              tested_connection_count: 0,
              blockers: ['Failed to load status.']
            }
          }));
        }
      }));
    }catch(e:any){
      setError(e?.message||String(e));
    }finally{
      setBusy(false);
    }
  };
  useEffect(()=>{setSelected(null);setMenu(null);void load()},[workspace.id,workspace.role,workspace.access_scope]);
  useEffect(()=>{if(!menu)return;const dismiss=()=>setMenu(null);document.addEventListener('pointerdown',dismiss);return()=>document.removeEventListener('pointerdown',dismiss)},[menu]);
  useEffect(()=>{if(reports.length>0){void load()}},[reports]);
  const items=useMemo(()=>{
    const reportMap=new Map<string,WorkspaceReport>();
    reports.forEach(r=>reportMap.set(r.itemKey||r.id,r));
    models.forEach(m=>(m.reports||[]).forEach(r=>{
      if(![...reportMap.values()].some(item=>item.id===r.id&&!item.paginatedId))
        reportMap.set(r.id,{...r,semantic_model_id:m.id});
    }));

    const modelById=new Map(models.map(m=>[m.id,m])),
          groups=new Map<string,WorkspaceReport[]>(),
          usedModelIds=new Set<string>();

    [...reportMap.values()].forEach(report=>{
      groups.set(report.id,[...(groups.get(report.id)||[]),report]);
    });

    type Cluster={
      key:string;
      name:string;
      type:string;
      latestTime:number;
      items:Content[];
    };
    const clusters:Cluster[]=[];

    [...groups.values()].forEach(group=>{
      const primary=group.find(item=>item.itemType!=='Paginated report'&&!item.paginatedId)||group[0];
      const ordered=[
        ...group.filter(item=>item===primary),
        ...group.filter(item=>item!==primary).sort((a,b)=>a.name.localeCompare(b.name))
      ];
      const clusterItems:Content[]=[];
      let latestTime=0;

      ordered.forEach(report=>{
        const paginated=report.itemType==='Paginated report'||!!report.paginatedId;
        const repTime=Math.max(getTimestamp(report.updated_at),getTimestamp(report.published_at));
        if(repTime>latestTime)latestTime=repTime;
        clusterItems.push({
          id:`report:${report.itemKey||report.id}`,
          name:report.name,
          type:paginated?'Paginated report':'Report',
          updated_at:report.updated_at||report.published_at,
          report
        });
      });

      const model=(primary.semantic_model_id&&modelById.get(primary.semantic_model_id))||
        models.find(m=>m.report_id===primary.id||(m.reports||[]).some(r=>r.id===primary.id));

      if(model&&!usedModelIds.has(model.id)){
        const modTime=getTimestamp(model.updated_at);
        if(modTime>latestTime)latestTime=modTime;
        const formatted=formatModelName(model.name);
        clusterItems.push({
          id:`model:${model.id}`,
          name:formatted,
          type:'Unified Data Model',
          updated_at:model.updated_at,
          model:{...model,name:formatted}
        });
        usedModelIds.add(model.id);
      }

      clusters.push({
        key:`report-group:${primary.id}`,
        name:primary.name||'',
        type:clusterItems[0]?.type||'Report',
        latestTime,
        items:clusterItems
      });
    });

    models.filter(m=>!usedModelIds.has(m.id)).forEach(model=>{
      const modTime=getTimestamp(model.updated_at);
      const formatted=formatModelName(model.name);
      clusters.push({
        key:`model-standalone:${model.id}`,
        name:formatted,
        type:'Unified Data Model',
        latestTime:modTime,
        items:[{
          id:`model:${model.id}`,
          name:formatted,
          type:'Unified Data Model',
          updated_at:model.updated_at,
          model:{...model,name:formatted}
        }]
      });
    });

    clusters.sort((a,b)=>{
      if(sortColumn==='refreshed'){
        if(b.latestTime!==a.latestTime){
          return sortDirection==='desc'?b.latestTime-a.latestTime:a.latestTime-b.latestTime;
        }
        return a.name.localeCompare(b.name);
      }
      if(sortColumn==='name'){
        const cmp=a.name.localeCompare(b.name);
        return sortDirection==='asc'?cmp:-cmp;
      }
      if(sortColumn==='type'){
        const cmp=a.type.localeCompare(b.type)||a.name.localeCompare(b.name);
        return sortDirection==='asc'?cmp:-cmp;
      }
      if(sortColumn==='status'){
        const cmp=a.name.localeCompare(b.name);
        return sortDirection==='asc'?cmp:-cmp;
      }
      return 0;
    });

    const all:Content[]=[];
    clusters.forEach(c=>all.push(...c.items));

    const term=search.trim().toLowerCase();
    if(!term)return all;
    const matchingModelIds=new Set(
      models.filter(m=>m.name.toLowerCase().includes(term)||(m.reports||[]).some(r=>r.name.toLowerCase().includes(term))).map(m=>m.id)
    );
    return all.filter(
      item=>item.name.toLowerCase().includes(term)||
      (item.report?.semantic_model_id&&matchingModelIds.has(item.report.semantic_model_id))||
      (item.model&&matchingModelIds.has(item.model.id))
    );
  },[reports,models,search,sortColumn,sortDirection]);
  const open=async(m:SemanticModelAsset,next:View)=>{
    setMenu(null);
    setView(next);
    try{
      let full=await api<SemanticModelAsset>(`/service/semantic-models/${encodeURIComponent(m.id)}`);
      if(!full.definition?.tables||Object.keys(full.definition.tables).length===0){
        const repId=full.report_id||full.reports?.[0]?.id||m.report_id||m.reports?.[0]?.id;
        if(repId){
          try{
            const rep=await api<any>(`/published/${repId}`);
            if(rep?.project?.model?.tables){
              full={
                ...full,
                definition:{
                  ...(full.definition||{}),
                  tables:rep.project.model.tables,
                  relationships:rep.project.model.relationships||[],
                  measures:rep.project.model.measures||{},
                  hierarchies:rep.project.model.hierarchies||[],
                  columnTypes:rep.project.model.columnTypes||{}
                }
              };
            }
          }catch{}
        }
      }
      setSelected(full);
    }catch(e:any){setError(e.message||String(e))}
  };
  const refreshNow=async(m:SemanticModelAsset)=>{setMenu(null);const state=readiness[m.id];if(state==='loading'||!state?.refresh_ready){setView('settings');setSelected(await api(`/service/semantic-models/${encodeURIComponent(m.id)}`));return}try{const result=await api<any>(`/service/semantic-models/${m.id}/bridge-refresh`,{method:'POST'});setPendingJobId(result.job_id||'');setView('history');setSelected(await api(`/service/semantic-models/${encodeURIComponent(m.id)}`))}catch(e:any){alert(e.message||String(e))}};
  const removeModel=async(m:SemanticModelAsset)=>{setMenu(null);if(!confirm(`Delete Unified Data Model "${m.name}"? Connected reports keep their last published snapshot, but refresh will stop.`))return;try{await api(`/service/semantic-models/${m.id}`,{method:'DELETE'});await load()}catch(e:any){alert(e.message||String(e))}};
  return (
    <div>
      {/* Power BI Workspace Action Toolbar (Reference Images 1 & 5) */}
      <div className="pbi-workspace-toolbar" style={{display:'flex',alignItems:'center',justifyContent:'space-between',gap:12,padding:'10px 28px',background:'#ffffff',borderBottom:'1px solid #e1e1e1',flexWrap:'wrap'}}>
        <div style={{display:'flex',alignItems:'center',gap:8}}>
          {onNewItem && workspace.access_scope !== 'report' && canManage(workspace.role) && (
            <button onClick={onNewItem} className="pbi-btn-tool" style={{fontWeight:600}}>
              <Plus size={15} color="#0d6257"/> New item
            </button>
          )}
          {onNewItem && workspace.access_scope !== 'report' && canManage(workspace.role) && (
            <button onClick={onNewItem} className="pbi-btn-tool" style={{borderColor:'transparent'}}>
              <Upload size={14} color="#616161"/> Import
            </button>
          )}
        </div>
        <div style={{display:'flex',alignItems:'center',gap:8}}>
          <div className="pbi-table-search">
            <Search size={14}/>
            <input value={search} onChange={e=>setSearch(e.target.value)} placeholder="Filter by keyword"/>
          </div>
          <button onClick={load} disabled={busy} className="pbi-btn-tool">
            <RefreshCw size={14}/> {busy?'Refreshing…':'Refresh'}
          </button>
        </div>
      </div>

      {error&&<div style={{...errorStyle,margin:'16px 28px'}}>{error}</div>}

      <div className="pbi-table-container" style={{borderTop:'none'}}>
        <table className="pbi-table">
          <thead>
            <tr>
              <th style={{width:36,paddingLeft:28}}><input type="checkbox" style={{cursor:'pointer'}}/></th>
              <th onClick={()=>handleSort('name')} style={{cursor:'pointer',userSelect:'none',whiteSpace:'nowrap'}} title="Sort by Name">
                <span style={{display:'inline-flex',alignItems:'center',gap:4}}>
                  Name {sortColumn==='name'&&<span style={{fontSize:10,color:'#0d6257'}}>{sortDirection==='asc'?'▲':'▼'}</span>}
                </span>
              </th>
              <th onClick={()=>handleSort('status')} style={{cursor:'pointer',userSelect:'none',whiteSpace:'nowrap'}} title="Sort by Status">
                <span style={{display:'inline-flex',alignItems:'center',gap:4}}>
                  Status {sortColumn==='status'&&<span style={{fontSize:10,color:'#0d6257'}}>{sortDirection==='asc'?'▲':'▼'}</span>}
                </span>
              </th>
              <th onClick={()=>handleSort('type')} style={{cursor:'pointer',userSelect:'none',whiteSpace:'nowrap'}} title="Sort by Type">
                <span style={{display:'inline-flex',alignItems:'center',gap:4}}>
                  Type {sortColumn==='type'&&<span style={{fontSize:10,color:'#0d6257'}}>{sortDirection==='asc'?'▲':'▼'}</span>}
                </span>
              </th>
              <th>Owner</th>
              <th onClick={()=>handleSort('refreshed')} style={{cursor:'pointer',userSelect:'none',whiteSpace:'nowrap'}} title="Sort by Refreshed (Newest first)">
                <span style={{display:'inline-flex',alignItems:'center',gap:4}}>
                  Refreshed {sortColumn==='refreshed'&&<span style={{fontSize:10,color:'#0d6257'}}>{sortDirection==='asc'?'▲':'▼'}</span>}
                </span>
              </th>
              <th>Access</th>
              <th style={{width:48}}></th>
            </tr>
          </thead>
          <tbody>
            {items.map(item=>{
              const paginated=item.type==='Paginated report';
              const modelState=item.model?readiness[item.model.id]:undefined;
              const isLoading=item.model?(!modelState||modelState==='loading'):false;
              const isReady=item.model?(modelState&&modelState!=='loading'&&modelState.refresh_ready===true):true;
              return (
                <tr key={item.id} style={{cursor:'pointer'}} onClick={()=>item.report?onOpenReport(item.report):item.model&&canAccessSemanticModel(workspace.role)&&void open(item.model,'model')}>
                  <td style={{paddingLeft:28}} onClick={e=>e.stopPropagation()}>
                    <input type="checkbox" style={{cursor:'pointer'}}/>
                  </td>
                  <td>
                    <div style={{display:'flex',alignItems:'center',gap:10}}>
                      <span className={`pbi-item-icon ${item.type === 'Report' ? 'pbi-item-icon-report' : paginated ? 'pbi-item-icon-paginated' : 'pbi-item-icon-model'}`} style={item.type==='Report'?reportIcon:paginated?paginatedIcon:modelIcon}>
                        {item.type==='Report'?<BarChart2 size={15}/>:paginated?<FileText size={15}/>:<Database size={15}/>}
                      </span>
                      <b className="pbi-item-name" style={{color:'var(--pbi-text, #242424)',fontWeight:600}}>{item.name}</b>
                      {item.report && !paginated && canManage(item.report.role || workspace.role) && (
                        <button
                          title="Share / Manage permissions"
                          onClick={e=>{e.stopPropagation();onShareReport(item.report!)}}
                          style={{border:'none',background:'transparent',cursor:'pointer',color:'#616161',padding:2,display:'grid',placeItems:'center',marginLeft:4}}
                        >
                          <Share2 size={13}/>
                        </button>
                      )}
                      {item.model && (
                        <button
                          title={isLoading ? 'Checking readiness...' : 'Refresh Now'}
                          disabled={isLoading}
                          onClick={e=>{e.stopPropagation();void refreshNow(item.model!)}}
                          style={{border:'none',background:'transparent',cursor:isLoading?'wait':'pointer',color:'#616161',padding:2,display:'grid',placeItems:'center',marginLeft:4,opacity:isLoading?0.45:1}}
                        >
                          <RefreshCw size={13}/>
                        </button>
                      )}
                    </div>
                  </td>
                  <td>
                    {item.model ? (
                      isLoading ? (
                        <span className="pbi-model-status" data-status="loading" style={{display:'inline-flex',alignItems:'center',gap:6,color:'#64748b',fontWeight:500,fontSize:12}}>
                          <span className="vtab-status-dots">
                            <span className="vtab-status-dot"/>
                            <span className="vtab-status-dot"/>
                            <span className="vtab-status-dot"/>
                          </span>
                          <span style={{fontSize:11}}>Checking...</span>
                        </span>
                      ) : (
                        <span className="pbi-model-status" data-status={isReady ? 'ready' : 'setup'} style={{color:isReady?'#166534':'#b45309',fontWeight:600,fontSize:12}}>
                          {isReady ? 'Ready' : 'Setup required'}
                        </span>
                      )
                    ) : (
                      <span className="pbi-model-status" data-status="active" style={{color:'#166534',fontWeight:600,fontSize:12}}>
                        Active
                      </span>
                    )}
                  </td>
                  <td style={{color:'#616161'}}>{item.type}</td>
                  <td style={{color:'#616161'}}>{workspace.name}</td>
                  <td style={{color:'#616161'}}>{when(item.updated_at)}</td>
                  <td style={{color:'#616161'}}>{item.report?.role || workspace.role}</td>
                  <td style={{position:'relative'}} onClick={e=>e.stopPropagation()} onPointerDown={e=>e.stopPropagation()}>
                    <button aria-label={`More options for ${item.name}`} onClick={()=>setMenu(menu===item.id?null:item.id)} style={moreButton}>
                      <MoreHorizontal size={16}/>
                    </button>
                    {menu===item.id&&item.report&&(
                      <div className="pbi-table-row-menu" style={menuStyle}>
                        <Menu label={paginated?'Open paginated report':'Open report'} onClick={()=>{setMenu(null);onOpenReport(item.report!)}}/>
                        {!paginated&&(
                          <>
                            {canManage(item.report!.role || workspace.role)&&<Menu label="Settings" onClick={()=>{setMenu(null);onReportSettings(item.report!)}}/>}
                            {canManage(item.report!.role || workspace.role)&&<Menu label="Manage permissions" onClick={()=>{setMenu(null);onShareReport(item.report!)}}/>}
                            {canManage(item.report!.role || workspace.role)&&(
                              <>
                                <Divider/>
                                <Menu danger label="Delete" onClick={()=>{setMenu(null);onDeleteReport(item.report!)}}/>
                              </>
                            )}
                          </>
                        )}
                      </div>
                    )}
                    {menu===item.id&&item.model&&canAccessSemanticModel(workspace.role)&&(
                      <div className="pbi-table-row-menu" style={menuStyle}>
                        <Menu label="Open Unified Data Model" onClick={()=>void open(item.model!,'model')}/>
                        <Menu label="Refresh now" disabled={isLoading || !isReady} title={isLoading ? 'Checking readiness...' : ((modelState && modelState !== 'loading' && modelState.blockers?.join(' ')) || '')} onClick={()=>void refreshNow(item.model!)}/>
                        <Menu label="Refresh history" onClick={()=>void open(item.model!,'history')}/>
                        <Menu label="Security" onClick={()=>void open(item.model!,'security')}/>
                        <Menu label="Settings" onClick={()=>void open(item.model!,'settings')}/>
                        {canManage(workspace.role)&&(
                          <>
                            <Divider/>
                            <Menu danger label="Delete" onClick={()=>void removeModel(item.model!)}/>
                          </>
                        )}
                      </div>
                    )}
                  </td>
                </tr>
              );
            })}
            {!busy&&!items.length&&(
              <tr>
                <td colSpan={8} style={{padding:'56px 24px',textAlign:'center',color:'var(--pbi-text-subtle, #616161)'}}>
                  <b style={{display:'block',fontSize:15,color:'var(--pbi-text, #242424)',marginBottom:6}}>No content in {workspace.name}</b>
                  <p style={{margin:'0 0 16px',fontSize:13,color:'var(--pbi-text-subtle, #616161)'}}>Publish from Desktop or click <b>+ New item</b> to import a package into this workspace.</p>
                  {otherWorkspaces && otherWorkspaces.length > 0 && onSelectWorkspace && (
                    <div className="pbi-switch-workspace-box" style={{marginTop:20,display:'inline-flex',flexDirection:'column',alignItems:'center',gap:10,padding:'14px 20px',background:'#f8fafc',border:'1px solid #e2e8f0',borderRadius:8}}>
                      <span style={{fontSize:12,fontWeight:600,color:'#475569'}}>Switch to another workspace:</span>
                      <div style={{display:'flex',gap:8,flexWrap:'wrap',justifyContent:'center'}}>
                        {otherWorkspaces.map(w=>(
                          <button
                            key={w.id}
                            onClick={()=>onSelectWorkspace(w.id)}
                            className="pbi-btn-tool"
                            style={{color:'#0d6257',borderColor:'#0d6257',background:'#f0fdf4',fontWeight:600}}
                          >
                            <Users size={14}/> {w.name} {typeof w.report_count==='number'?`(${w.report_count})`:''}
                          </button>
                        ))}
                      </div>
                    </div>
                  )}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      {selected&&(
        view==='model' ? (
          <FabricModelView
            model={selected}
            onClose={()=>{setSelected(null);setPendingJobId('')}}
            onOpenSettings={()=>setView('settings')}
            onOpenSecurity={()=>setView('security')}
            onOpenHistory={()=>setView('history')}
            onShare={()=>{
              const rep=reports.find(r=>r.id===selected.report_id||(selected.reports||[]).some(sr=>sr.id===r.id));
              if(rep)onShareReport(rep);
              else alert('Share this model via workspace access settings.');
            }}
          />
        ) : (
          <SemanticModelDialog
            model={selected}
            initialView={view}
            role={workspace.role}
            workspaceName={workspace.name}
            pendingJobId={pendingJobId}
            onPendingCleared={()=>{setPendingJobId('');void load();onRefreshSuccess?.()}}
            onClose={()=>{setSelected(null);setPendingJobId('')}}
            onRefreshSuccess={()=>{void load();onRefreshSuccess?.()}}
          />
        )
      )}
    </div>
  );
}

function SemanticModelDialog({model,initialView,role,workspaceName,pendingJobId,onPendingCleared,onClose,onRefreshSuccess}:{model:SemanticModelAsset;initialView:View;role:string;workspaceName:string;pendingJobId:string;onPendingCleared:()=>void;onClose:()=>void;onRefreshSuccess?:()=>void}){
  const[view,setView]=useState<View>(initialView),[runtime,setRuntime]=useState<Runtime|null>(null),[history,setHistory]=useState<any[]>([]),[refreshStatus,setRefreshStatus]=useState<any>(pendingJobId?{status:'queued',message:'Refresh request accepted. Waiting for a worker.'}:null),[error,setError]=useState(''),[loading,setLoading]=useState(false);const d=model.definition||{},tables=d.tables||{},relationships=d.relationships||[],measures=d.measures||{},hierarchies=d.hierarchies||[];
  const loadRuntime=async()=>{setLoading(true);setError('');try{setRuntime(await api(`/service/semantic-models/${model.id}/runtime`))}catch(e:any){setError(e.message||String(e))}finally{setLoading(false)}};const loadHistory=async()=>{setLoading(true);setError('');try{setHistory(await api(`/service/semantic-models/${model.id}/bridge-refresh-history`))}catch(e:any){setError(e.message||String(e))}finally{setLoading(false)}};
  useEffect(()=>{if(view==='settings')void loadRuntime();if(view==='history')void loadHistory()},[view,model.id]);
  useEffect(()=>{if(!pendingJobId)return;let cancelled=false,timer:any;const poll=async()=>{try{const status=await api<any>(`/service/semantic-models/${model.id}/bridge-refresh/${pendingJobId}`);if(cancelled)return;setRefreshStatus({...status,message:status.error_message||''});await loadHistory();if(['succeeded','failed'].includes(String(status.status).toLowerCase())){if(String(status.status).toLowerCase()==='succeeded'){onRefreshSuccess?.()}onPendingCleared();return}timer=setTimeout(poll,2000)}catch(e:any){if(!cancelled){setRefreshStatus({status:'failed',message:e.message||String(e)});onPendingCleared()}}};void poll();return()=>{cancelled=true;if(timer)clearTimeout(timer)}},[pendingJobId,model.id]);
  const navItems:Array<[View,string,string]>=[['model','Overview','Tables, measures and reports'],['settings','Connections & refresh','Sources, bridge and schedule'],['security','Security','Roles, users and groups'],['history','Refresh history','Runs, status and errors']];
  return <div className="pbi-semantic-backdrop" style={backdrop} onMouseDown={e=>{if(e.target===e.currentTarget)onClose()}}><section className="pbi-semantic-dialog" style={dialog} onMouseDown={e=>e.stopPropagation()}><header className="pbi-semantic-header" style={modelHeader}><div className="pbi-semantic-glyph" style={modelGlyph}>⠿</div><div style={{minWidth:0}}><small className="pbi-semantic-kicker" style={modelKicker}>UNIFIED DATA MODEL</small><h2 className="pbi-semantic-title" style={{margin:'2px 0 2px',fontSize:17,whiteSpace:'nowrap',overflow:'hidden',textOverflow:'ellipsis'}}>{formatModelName(model.name)}</h2><span className="pbi-semantic-meta" style={modelMeta}>{workspaceName} · Updated {when(model.updated_at)} · {role}</span></div><span className="pbi-semantic-status" style={modelStatus}>{model.status||'Published'}</span><button className="pbi-semantic-close" aria-label="Close Unified Data Model" onClick={onClose} style={close}>×</button></header><div className="pbi-semantic-shell" style={modelShell}><nav className="pbi-semantic-nav" style={modelNav}>{navItems.map(([id,label,description])=><button key={id} className={`pbi-semantic-nav-btn ${view===id?'active':''}`} data-active={view===id} onClick={()=>setView(id)} style={modelNavButton(view===id)}><b>{label}</b><small>{description}</small></button>)}</nav><main className="pbi-semantic-main" style={modelMain}>{refreshStatus&&<div style={['failed','cancelled'].includes(String(refreshStatus.status).toLowerCase())?errorStyle:successStyle}><b>{statusLabel(refreshStatus.status)}</b>{refreshStatus.message&&<span> · {refreshStatus.message}</span>}</div>}{error&&<div style={errorStyle}>{error}</div>}{loading&&<p style={hint}>Loading…</p>}{view==='model'&&<><div className="pbi-overview-hero" style={overviewHero}><div><small className="pbi-semantic-kicker" style={modelKicker}>MODEL OVERVIEW</small><h2 style={{margin:'5px 0'}}>Published Unified Data Model definition</h2><p style={hint}>Review the governed model used by connected reports. Structural changes are made in Desktop and applied here on the next publish.</p></div><div className="pbi-governed-badge" style={governedBadge}>✓ Governed</div></div><div className="pbi-overview-stats"><Stats values={[[Object.keys(tables).length,'Tables'],[Object.keys(measures).length,'Measures'],[relationships.length,'Relationships'],[model.reports?.length||0,'Reports']]}/></div><div style={overviewGrid}><section className="pbi-overview-card" style={overviewCard}><h3 style={{marginTop:0}}>Tables</h3>{Object.entries<any>(tables).map(([name,value])=><details key={name} className="pbi-overview-row" style={row}><summary><b>{name}</b> · {Object.keys(value?.columns||{}).length} columns</summary><div>{Object.keys(value?.columns||{}).map(c=><span key={c} className="pbi-overview-chip" style={chip}>{c}</span>)}</div></details>)}{!Object.keys(tables).length&&<Empty text="No published tables."/>}</section><section className="pbi-overview-card" style={overviewCard}><h3 style={{marginTop:0}}>Measures & model</h3>{Object.keys(measures).map(m=><span key={m} className="pbi-overview-chip" style={chip}>{m}</span>)}{!Object.keys(measures).length&&<Empty text="No published measures."/>}<div className="pbi-overview-facts" style={modelFacts}><span><b>{relationships.length}</b> relationships</span><span><b>{hierarchies.length}</b> hierarchies</span><span><b>{model.reports?.length||0}</b> connected reports</span></div></section></div></>}{view==='settings'&&runtime&&<Settings model={model} runtime={runtime} role={role} tables={Object.keys(tables)} onReload={async()=>{await loadRuntime();onRefreshSuccess?.()}}/>} {view==='security'&&<RlsSecurityPanel modelId={model.id}/>} {view==='history'&&!loading&&<History rows={history}/>}</main></div></section></div>;
}

function Settings({model,runtime,role,onReload}:{model:SemanticModelAsset;runtime:Runtime;role:string;tables:string[];onReload:()=>Promise<void>}){
  return <SimpleSemanticModelSettings model={model} runtime={runtime} role={role} onReload={onReload}/>;
}

function LegacySettings({model,runtime,role,tables,onReload}:{model:SemanticModelAsset;runtime:Runtime;role:string;tables:string[];onReload:()=>Promise<void>}){
  const refreshReady=runtime.readiness?.refresh_ready===true,[editing,setEditing]=useState<Connection|null|undefined>(undefined),[requireGateway,setRequireGateway]=useState(false),[gatewayEditing,setGatewayEditing]=useState<Gateway|null|undefined>(undefined),[message,setMessage]=useState(''),[schedule,setSchedule]=useState<any>({enabled:false,cron_expr:'0 6 * * *',interval_label:'Daily at 06:00',timezone:'Asia/Kolkata',retry_count:3,retry_interval_minutes:5,timeout_minutes:30,notify_on_failure:true,notify_on_success:false,notification_channels:['in_app','email'],...(runtime.schedule||{})}),[parameters,setParameters]=useState<Parameter[]>(runtime.parameters||[]);
  const saveSchedule=async()=>{if(!refreshReady){setMessage(`Error: ${runtime.readiness?.blockers?.join(' ')||'Configure and test every data source first.'}`);return}try{await api(`/service/semantic-models/${model.id}/schedule`,{method:'PUT',body:JSON.stringify(schedule)});setMessage('Refresh schedule saved.');await onReload()}catch(e:any){setMessage(`Error: ${e.message||String(e)}`)}};const saveParameters=async(refresh=false)=>{if(refresh&&!refreshReady){setMessage(`Error: ${runtime.readiness?.blockers?.join(' ')||'Configure and test every data source first.'}`);return}try{await api(`/service/semantic-models/${model.id}/parameters`,{method:'PUT',body:JSON.stringify({parameters})});if(refresh)await api(`/service/semantic-models/${model.id}/refresh-now`,{method:'POST'});setMessage(refresh?'Parameters saved and refresh queued.':'Parameters saved for the next refresh.');await onReload()}catch(e:any){setMessage(`Error: ${e.message||String(e)}`)}};const remove=async(c:Connection)=>{if(!confirm(`Remove connection "${c.name}"?`))return;try{await api(`/service/semantic-models/${model.id}/connections/${c.id}`,{method:'DELETE'});await onReload()}catch(e:any){setMessage(`Error: ${e.message||String(e)}`)}};
  const expected=runtime.source_manifest?.sources||[],covered=new Set(runtime.connections.flatMap(c=>(c.table_mappings||[]).map((m:any)=>m.table))),virtual:Connection[]=expected.map((source:any)=>({id:'',name:source.name||source.id,source_type:source.type||'unknown',connection_config:source.configuration||{},status:'not_configured',table_mappings:(source.tables||[]).filter((t:any)=>!covered.has(t.modelTable)).map((t:any)=>({table:t.modelTable,query:t.query||'',url:t.url||'',storage_path:t.managedStoragePath||''}))})).filter((c:Connection)=>(c.table_mappings||[]).length>0),sourceRows=[...runtime.connections,...virtual];
  const editDirect=(c:Connection|null)=>{setRequireGateway(false);setEditing(c)};
  const editGatewayConnection=(c:Connection|null)=>{setRequireGateway(true);setEditing(c)};
  return <div style={{maxWidth:940}}><h2 style={{marginTop:0}}>Unified Data Model Settings</h2>{message&&<div style={message.toLowerCase().includes('error')?errorStyle:successStyle}>{message}</div>}
    <SettingsSection title="1. Data Source Configuration" open><p style={hint}>A published snapshot lets users open the report, but it does not prove that Services can reach the original database. Configure and test every live source before refresh is enabled.</p>{!refreshReady&&<div style={warningStyle}><b>Refresh setup required.</b><ul style={{margin:'6px 0 0',paddingLeft:18}}>{(runtime.readiness?.blockers||[]).map(x=><li key={x}>{x}</li>)}</ul></div>}{sourceRows.length?<div style={sourceTable}><b>Source Name</b><b>Type</b><b>Access</b><b>Status</b><span/>{sourceRows.map((c,index)=><Row key={c.id||`published-${index}`} values={[c.name,sourceLabel(c.source_type),sourceAccess(c),c.source_type==='managed_file'?'Published Snapshot':statusLabel(c.status)]}><span>{c.source_type==='managed_file'&&c.id?<span style={{color:'#92400e'}}>View-only snapshot</span>:<button style={linkButton} onClick={()=>editDirect(c)}>{c.id?'View / Edit':'Configure'}</button>}{c.id&&c.source_type!=='managed_file'&&<> · <button style={{...linkButton,color:'#b91c1c'}} onClick={()=>void remove(c)}>Remove</button></>}</span></Row>)}</div>:<Empty text="No source definitions were found in this published Unified Data Model. Add the live source and map every model table before enabling refresh."/>}<button disabled={!canManage(role)} onClick={()=>editDirect(null)} style={{...primary,marginTop:14}}>+ Add cloud/direct connection</button></SettingsSection>
    <SettingsSection title="2. Gateway and Cloud Connections" open><div style={guideStyle}><b>Choose the connection path</b><ol style={{margin:'7px 0 0',paddingLeft:20}}><li><b>Cloud/direct:</b> use when the deployed Services backend can reach the database host.</li><li><b>Services network gateway:</b> the backend itself connects; on Render, use the database's externally reachable hostname—not your PC's localhost.</li><li><b>On-premises gateway:</b> use only for a private office/network database after its gateway agent is installed and online.</li><li>Enter credentials, map every table, run <b>Test Connection</b>, then save.</li></ol></div><div style={{display:'flex',gap:8,marginBottom:12}}><button disabled={!canManage(role)} onClick={()=>setGatewayEditing(null)} style={secondary}>+ Register gateway cluster</button><button disabled={!canManage(role)||!runtime.gateways.some(g=>g.status==='online')} onClick={()=>editGatewayConnection(null)} style={primary}>+ New gateway connection</button></div>{runtime.gateways.length?<div style={gatewayTable}><b>Gateway cluster</b><b>Mode</b><b>Status</b><b>Last heartbeat</b><span/>{runtime.gateways.map(g=><Row key={g.id} values={[g.name,g.execution_mode==='on_premises_agent'?'On-premises agent':'Services network',statusLabel(g.status),when(g.last_heartbeat)]}><button style={linkButton} onClick={()=>setGatewayEditing(g)}>Settings</button></Row>)}</div>:<Empty text="No gateway cluster is registered. For a database reachable from the deployed Services server, direct/cloud is simplest. A private network requires a connected on-premises agent."/>}{gatewayEditing!==undefined&&<GatewayEditor workspaceId={runtime.workspace_id} current={gatewayEditing} onCancel={()=>setGatewayEditing(undefined)} onSaved={async()=>{setGatewayEditing(undefined);await onReload()}}/>}<h4>Unified Data Model data source mapping</h4>{sourceRows.map((c,index)=><div key={c.id||`mapping-${index}`} style={mappingRow}><span>{c.name}</span><span>→</span><b>{c.source_type==='managed_file'?'Published snapshot only':c.gateway_id?(runtime.gateways.find(g=>g.id===c.gateway_id)?.name||'Unavailable gateway'):c.id?'Cloud / Direct':'Not Configured'}</b></div>)}{editing!==undefined&&<ConnectionEditor modelId={model.id} current={editing} tables={tables} gateways={runtime.gateways} requireGateway={requireGateway} onCancel={()=>setEditing(undefined)} onSaved={async()=>{setEditing(undefined);await onReload()}}/>}</SettingsSection>
    <SettingsSection title="3. Refresh Schedule"><fieldset disabled={!refreshReady} style={{border:0,padding:0,margin:0,opacity:refreshReady?1:.55}}><div style={formGrid}><Check caption="Enable scheduled refresh" checked={schedule.enabled!==false} onChange={v=>setSchedule({...schedule,enabled:v})}/><Field caption="Cron schedule" value={schedule.cron_expr||''} onChange={v=>setSchedule({...schedule,cron_expr:v})}/><Field caption="Time zone" value={schedule.timezone||''} onChange={v=>setSchedule({...schedule,timezone:v})}/><Field caption="Retry count" type="number" value={schedule.retry_count} onChange={v=>setSchedule({...schedule,retry_count:Number(v)})}/><Field caption="Retry interval (minutes)" type="number" value={schedule.retry_interval_minutes} onChange={v=>setSchedule({...schedule,retry_interval_minutes:Number(v)})}/><Field caption="Timeout (minutes)" type="number" value={schedule.timeout_minutes} onChange={v=>setSchedule({...schedule,timeout_minutes:Number(v)})}/><Check caption="Notify me when refresh fails" checked={schedule.notify_on_failure!==false} onChange={v=>setSchedule({...schedule,notify_on_failure:v})}/><Check caption="Notify me after successful refresh" checked={schedule.notify_on_success===true} onChange={v=>setSchedule({...schedule,notify_on_success:v})}/></div><p style={hint}>{refreshReady?'The model is ready. Refresh notifications follow your global in-app and email preferences. Success messages are opt-in to avoid unnecessary email.':'Refresh controls are locked until every model table is mapped to a successfully tested live connection.'}</p><button onClick={()=>void saveSchedule()} style={primary}>Save Schedule</button></fieldset></SettingsSection>{!!parameters.length&&<SettingsSection title="4. Parameters"><p style={hint}>Values apply on the next refresh and do not immediately change the report.</p>{parameters.map((p,i)=><div key={p.name} style={parameterRow}><div><b>{p.name}</b><small style={{display:'block'}}>{p.data_type||'Text'}</small></div><input value={p.current_value??''} onChange={e=>setParameters(parameters.map((x,n)=>n===i?{...x,current_value:e.target.value}:x))} style={control}/></div>)}<div style={{display:'flex',gap:8,justifyContent:'flex-end'}}><button onClick={()=>void saveParameters()} style={secondary}>Apply</button><button disabled={!refreshReady} onClick={()=>void saveParameters(true)} style={{...primary,opacity:refreshReady?1:.55}}>Apply & Refresh Now</button></div></SettingsSection>}</div>;
}

function ConnectionEditor({modelId,current,tables,gateways,requireGateway=false,onCancel,onSaved}:{modelId:string;current:Connection|null;tables:string[];gateways:Gateway[];requireGateway?:boolean;onCancel:()=>void;onSaved:()=>void}){
  const cfg=current?.connection_config||{},existing=new Map((current?.table_mappings||[]).map((x:any)=>[x.table,x]));const firstOnline=gateways.find(g=>g.status==='online')?.id||'';const[form,setForm]=useState<any>({id:current?.id,name:current?.name||'',source_type:current?.source_type||'sqlserver',host:cfg.host||cfg.server||'',port:cfg.port||'',database:cfg.database||'',username:cfg.username||cfg.user||'',password:'',base_url:cfg.base_url||cfg.url||'',api_key:'',headers:JSON.stringify(cfg.headers||{},null,2),timeout:cfg.timeout||30,gateway_id:current?.gateway_id||(requireGateway?firstOnline:''),authentication_method:current?.authentication_method||'database',privacy_level:current?.privacy_level||'organizational',encrypted_transport:current?.encrypted_transport!==false,mappings:tables.map(t=>({table:t,enabled:existing.has(t),value:(existing.get(t) as any)?.query||(existing.get(t) as any)?.url||''}))}),[test,setTest]=useState<any>(null),[busy,setBusy]=useState(false);const update=(p:any)=>{setForm({...form,...p});setTest(null)};
  const payload=()=>{let headers={};try{headers=JSON.parse(form.headers||'{}')}catch{throw new Error('REST headers must be valid JSON.')}const rest=form.source_type==='rest';return{id:form.id,name:form.name,source_type:form.source_type,gateway_id:form.gateway_id||null,authentication_method:form.authentication_method,privacy_level:form.privacy_level,encrypted_transport:form.encrypted_transport,connection_config:rest?{base_url:form.base_url,url:form.base_url,headers,timeout:Number(form.timeout)||30}:{host:form.host,server:form.host,port:form.port?Number(form.port):undefined,database:form.database,username:form.username,user:form.username,trustedConnection:form.source_type==='sqlserver'&&form.authentication_method==='windows',sslmode:form.encrypted_transport?'require':'prefer'},credentials:rest?{api_key:form.api_key}:{password:form.password},table_mappings:form.mappings.filter((m:any)=>m.enabled).map((m:any)=>rest?{table:m.table,url:m.value||form.base_url}:{table:m.table,query:m.value||`SELECT * FROM ${m.table}`})}};const testIt=async()=>{setBusy(true);try{if(requireGateway&&!form.gateway_id)throw new Error('Select an online gateway cluster.');setTest(await api(`/service/semantic-models/${modelId}/connections/test`,{method:'POST',body:JSON.stringify(payload())}))}catch(e:any){setTest({ok:false,message:e.message||String(e)})}finally{setBusy(false)}};const save=async()=>{if(!test?.ok){setTest({ok:false,message:'Test the connection successfully before saving.'});return}setBusy(true);try{await api(`/service/semantic-models/${modelId}/connections`,{method:'POST',body:JSON.stringify({...payload(),tested_at:new Date().toISOString()})});onSaved()}catch(e:any){setTest({ok:false,message:e.message||String(e)})}finally{setBusy(false)}};
  return <div style={editor}><h3>{current?'View / Edit Connection':requireGateway?'New gateway connection':'New cloud/direct connection'}</h3><div style={formGrid}>{requireGateway&&<label style={label}>Gateway cluster name<select value={form.gateway_id} onChange={e=>update({gateway_id:e.target.value})} style={control}><option value="">Select a gateway</option>{gateways.map(g=><option key={g.id} disabled={g.status!=='online'} value={g.id}>{g.name} · {statusLabel(g.status)}</option>)}</select></label>}<Field caption="Connection name" value={form.name} onChange={v=>update({name:v})}/><label style={label}>Connection type<select value={form.source_type} onChange={e=>update({source_type:e.target.value,authentication_method:e.target.value==='rest'?'api_key':'database'})} style={control}><option value="sqlserver">SQL Server</option><option value="postgresql">PostgreSQL</option><option value="mysql">MySQL</option><option value="mariadb">MariaDB</option><option value="rest">REST API</option></select></label>{form.source_type==='rest'?<><Field caption="Base URL" value={form.base_url} onChange={v=>update({base_url:v})}/><Field caption="API key / OAuth token" type="password" value={form.api_key} onChange={v=>update({api_key:v})}/><label style={label}>Headers (JSON)<textarea rows={3} value={form.headers} onChange={e=>update({headers:e.target.value})} style={control}/></label><Field caption="Timeout (seconds)" type="number" value={form.timeout} onChange={v=>update({timeout:v})}/></>:<><Field caption={form.source_type==='sqlserver'?'Server':'Host'} value={form.host} onChange={v=>update({host:v})}/><Field caption="Port" type="number" value={form.port} onChange={v=>update({port:v})}/><Field caption="Database" value={form.database} onChange={v=>update({database:v})}/><label style={label}>Authentication method<select value={form.authentication_method} onChange={e=>update({authentication_method:e.target.value})} style={control}><option value="database">Database</option><option value="basic">Basic</option><option value="windows">Windows</option><option value="anonymous">Anonymous</option></select></label><Field caption="Username" value={form.username} onChange={v=>update({username:v})}/><Field caption="Password" type="password" value={form.password} onChange={v=>update({password:v})}/></>}<label style={label}>Privacy level<select value={form.privacy_level} onChange={e=>update({privacy_level:e.target.value})} style={control}><option value="private">Private</option><option value="organizational">Organizational</option><option value="public">Public</option></select></label><Check caption="Require encrypted transport" checked={form.encrypted_transport} onChange={v=>update({encrypted_transport:v})}/>{!requireGateway&&<label style={label}>Connection path<select value={form.gateway_id} onChange={e=>update({gateway_id:e.target.value})} style={control}><option value="">Cloud / direct from Services</option>{gateways.map(g=><option key={g.id} value={g.id}>{g.name} · {statusLabel(g.status)}</option>)}</select></label>}</div><h4>Model table mappings</h4>{form.mappings.map((m:any,i:number)=><div key={m.table} style={mappingEdit}><input type="checkbox" checked={m.enabled} onChange={e=>update({mappings:form.mappings.map((x:any,n:number)=>n===i?{...x,enabled:e.target.checked}:x)})}/><b>{m.table}</b><input disabled={!m.enabled} value={m.value} placeholder={form.source_type==='rest'?'Endpoint URL':'Read-only SELECT query'} onChange={e=>update({mappings:form.mappings.map((x:any,n:number)=>n===i?{...x,value:e.target.value}:x)})} style={control}/></div>)}{test&&<div style={test.ok?successStyle:errorStyle}>{test.ok?'✓ ':'✕ '}{test.message}</div>}<div style={{display:'flex',justifyContent:'flex-end',gap:8}}><button onClick={onCancel} style={secondary}>Cancel</button><button onClick={()=>void testIt()} disabled={busy} style={secondary}>Test Connection</button><button onClick={()=>void save()} disabled={busy||!form.name||(requireGateway&&!form.gateway_id)||!form.mappings.some((m:any)=>m.enabled)} style={primary}>Save</button></div></div>;
}

function GatewayEditor({workspaceId,current,onCancel,onSaved}:{workspaceId:string;current:Gateway|null;onCancel:()=>void;onSaved:()=>void}){
  const[form,setForm]=useState<any>({id:current?.id,name:current?.name||'',execution_mode:current?.execution_mode||'service_network',description:current?.description||'',region:current?.region||'',allow_cloud_sources:!!current?.allow_cloud_sources}),[busy,setBusy]=useState(false),[error,setError]=useState('');const save=async()=>{setBusy(true);setError('');try{await api(`/service/workspaces/${workspaceId}/gateways`,{method:'POST',body:JSON.stringify(form)});onSaved()}catch(e:any){setError(e.message||String(e))}finally{setBusy(false)}};
  return <div style={editor}><h3>{current?'Gateway cluster settings':'Register gateway cluster'}</h3><div style={formGrid}><Field caption="Gateway cluster name" value={form.name} onChange={v=>setForm({...form,name:v})}/><label style={label}>Execution location<select value={form.execution_mode} onChange={e=>setForm({...form,execution_mode:e.target.value})} style={control}><option value="service_network">Services backend network</option><option value="on_premises_agent">On-premises gateway agent</option></select></label><Field caption="Region / location" value={form.region} onChange={v=>setForm({...form,region:v})}/><Field caption="Description" value={form.description} onChange={v=>setForm({...form,description:v})}/><Check caption="Allow cloud sources through this cluster" checked={form.allow_cloud_sources} onChange={v=>setForm({...form,allow_cloud_sources:v})}/></div>{form.execution_mode==='service_network'?<div style={successStyle}>The deployed Services backend performs the connection test and refresh. The database host must be reachable from that server. On Render, localhost means the Render service itself—not your computer.</div>:<div style={warningStyle}>This cluster remains Offline until a separately installed on-premises gateway agent authenticates and sends a heartbeat. Do not select it until the agent is online.</div>}{error&&<div style={errorStyle}>{error}</div>}<div style={{display:'flex',justifyContent:'flex-end',gap:8}}><button onClick={onCancel} style={secondary}>Cancel</button><button onClick={()=>void save()} disabled={busy||!form.name} style={primary}>{busy?'Saving…':'Save cluster'}</button></div></div>;
}

function History({rows}:{rows:any[]}){return <div><h2 style={{marginTop:0}}>Refresh History</h2>{rows.length?<div style={historyTable}><b>Date / Time</b><b>Completed</b><b>Status</b><b>Details</b>{rows.map(r=><Row key={r.id} values={[when(r.created_at),when(r.completed_at),statusLabel(r.status),r.error_message||`${r.result?.tables?.length||0} tables · ${Number(r.result?.rows||0).toLocaleString()} rows`]}/>)}</div>:<Empty text="No bridge refresh runs yet."/>}</div>}
function SettingsSection({title,children,open=false}:{title:string;children:any;open?:boolean}){return <details open={open} style={{borderBottom:'1px solid #e5e7eb',padding:'12px 0'}}><summary style={{cursor:'pointer',fontSize:15,fontWeight:650}}>{title}</summary><div style={{padding:'16px 12px 5px'}}>{children}</div></details>}
function Row({values,children}:{values:any[];children?:any}){return <>{values.map((v,i)=><span key={i}>{v??'—'}</span>)}{children}</>}
function Field({caption,value,onChange,type='text'}:{caption:string;value:any;onChange:(v:string)=>void;type?:string}){return <label style={label}>{caption}<input type={type} value={value??''} onChange={e=>onChange(e.target.value)} style={control}/></label>}
function Check({caption,checked,onChange}:{caption:string;checked:boolean;onChange:(v:boolean)=>void}){return <label style={{...label,display:'flex',alignItems:'center'}}><input type="checkbox" checked={checked} onChange={e=>onChange(e.target.checked)}/>{caption}</label>}
function Empty({text}:{text:string}){return <div style={{padding:12,border:'1px solid #e5e7eb',borderRadius:7,background:'#f8fafc',fontSize:12,color:'#64748b'}}>{text}</div>}
function Menu({label,onClick,danger=false,disabled=false,title=''}:{label:string;onClick:()=>void;danger?:boolean;disabled?:boolean;title?:string}){return <button title={title} disabled={disabled} onClick={onClick} style={{display:'block',width:'100%',border:0,background:'transparent',padding:'9px 11px',textAlign:'left',cursor:disabled?'not-allowed':'pointer',fontSize:13,color:disabled?'#9ca3af':danger?'#b91c1c':'var(--pbi-text, #202124)'}}>{label}</button>}
function Divider(){return <div style={{height:1,background:'#e5e7eb',margin:'4px 0'}}/>} function Stats({values}:{values:Array<[number,string]>}){return <div style={{display:'grid',gridTemplateColumns:'repeat(4,1fr)',gap:10,marginBottom:22}}>{values.map(([v,l])=><div key={l} style={{padding:14,border:'1px solid #e5e7eb',borderRadius:8}}><b style={{fontSize:22,display:'block'}}>{v}</b><small>{l}</small></div>)}</div>}
const sourceLabel=(v?:string)=>({sqlserver:'SQL Server',postgresql:'PostgreSQL',mysql:'MySQL',mariadb:'MariaDB',rest:'REST API',managed_file:'Published Data',google_sheets:'Google Sheets'} as any)[v||'']||CONNECTOR_FORMS[connectorType(v)]?.label||v||'Unknown';const statusLabel=(v?:string)=>String(v||'not_configured').split('_').map(x=>x[0]?.toUpperCase()+x.slice(1)).join(' ');const sourceAccess=(c:Connection)=>c.source_type==='managed_file'?'Snapshot':!c.id?'Not Configured':c.gateway_id?'Gateway':'Direct';
const control:React.CSSProperties={border:'1px solid var(--svc-border, #cbd5e1)',borderRadius:7,padding:'8px 10px',background:'var(--svc-surface-2, #fff)',color:'var(--svc-text, inherit)',fontSize:13};const secondary:React.CSSProperties={border:'1px solid var(--svc-border, #cbd5e1)',borderRadius:7,padding:'8px 11px',background:'var(--svc-surface-3, #fff)',color:'var(--svc-text, inherit)',cursor:'pointer',fontWeight:650};const primary:React.CSSProperties={...secondary,background:'#6d28d9',borderColor:'#6d28d9',color:'#fff'};const errorStyle:React.CSSProperties={padding:12,marginBottom:12,border:'1px solid #fecaca',background:'#fef2f2',color:'#991b1b',borderRadius:8,fontSize:13};const successStyle:React.CSSProperties={padding:12,marginBottom:12,border:'1px solid #bbf7d0',background:'#f0fdf4',color:'#166534',borderRadius:8,fontSize:13};const warningStyle:React.CSSProperties={padding:12,marginBottom:12,border:'1px solid #fde68a',background:'#fffbeb',color:'#92400e',borderRadius:8,fontSize:13};
const gridHeader:React.CSSProperties={display:'grid',gridTemplateColumns:'minmax(280px,1fr) 110px 150px 120px 180px 50px',padding:'11px 16px',borderBottom:'1px solid var(--svc-border, #e5e7eb)',fontSize:11,fontWeight:800,color:'var(--svc-muted, #64748b)'};const gridRow:React.CSSProperties={position:'relative',display:'grid',gridTemplateColumns:'minmax(280px,1fr) 110px 150px 120px 180px 50px',padding:'12px 16px',borderBottom:'1px solid var(--svc-border-soft, #f1f5f9)',alignItems:'center',fontSize:13,color:'var(--svc-text, #475569)'};const nameButton:React.CSSProperties={display:'flex',alignItems:'center',gap:10,border:0,background:'transparent',textAlign:'left',cursor:'pointer',padding:0,color:'var(--svc-text, #111827)'};const reportIcon:React.CSSProperties={width:28,height:28,border:'1px solid #d1d5db',borderRadius:5,display:'grid',placeItems:'center',color:'#d97706',background:'#fffbeb'};const modelIcon:React.CSSProperties={...reportIcon,color:'#7c3aed',background:'#f5f3ff'};const moreButton:React.CSSProperties={width:34,height:30,border:'none',background:'transparent',fontSize:22,cursor:'pointer',color:'var(--svc-muted, inherit)'};const menuStyle:React.CSSProperties={position:'absolute',right:0,top:34,zIndex:20,width:220,background:'var(--svc-surface, #fff)',color:'var(--svc-text, inherit)',border:'1px solid var(--svc-border, #d1d5db)',borderRadius:7,padding:5,boxShadow:'0 10px 28px rgba(0,0,0,.3)'};
const paginatedIcon:React.CSSProperties={...reportIcon,color:'#0369a1',background:'#f0f9ff'};
const backdrop:React.CSSProperties={position:'fixed',inset:0,zIndex:1250,background:'rgba(15,23,42,.65)',display:'grid',placeItems:'center',padding:'24px 16px'};const dialog:React.CSSProperties={width:'min(1080px,90vw)',height:'min(680px,85vh)',background:'var(--svc-surface, #fff)',color:'var(--svc-text, inherit)',borderRadius:12,overflow:'hidden',display:'flex',flexDirection:'column',boxShadow:'0 24px 60px rgba(0,0,0,0.35)'};const dialogHeader:React.CSSProperties={height:60,padding:'0 20px',display:'flex',alignItems:'center',borderBottom:'1px solid var(--svc-border, #e5e7eb)'};const close:React.CSSProperties={border:0,background:'transparent',fontSize:24,cursor:'pointer',color:'var(--svc-muted, inherit)'};const linkButton:React.CSSProperties={border:0,background:'transparent',padding:0,color:'var(--svc-accent, #0f766e)',textDecoration:'underline',cursor:'pointer',fontSize:12};const row:React.CSSProperties={border:'1px solid var(--svc-border, #e5e7eb)',borderRadius:8,padding:13,marginBottom:9,background:'var(--svc-surface-2, transparent)'};const chip:React.CSSProperties={display:'inline-block',padding:'4px 8px',margin:3,borderRadius:12,background:'var(--svc-surface-3, #f1f5f9)',color:'var(--svc-text, inherit)',fontSize:11};const hint:React.CSSProperties={fontSize:12,color:'var(--svc-muted, #64748b)',lineHeight:1.55,margin:'3px 0'};const label:React.CSSProperties={display:'grid',gap:5,fontSize:12,fontWeight:700,marginBottom:12,color:'var(--svc-text, inherit)'};const simpleTable:React.CSSProperties={display:'grid',gridTemplateColumns:'2fr 1.2fr 1.2fr 1.5fr',gap:10,alignItems:'center',padding:10,border:'1px solid var(--svc-border, #e5e7eb)',borderRadius:8,fontSize:12,background:'var(--svc-surface, transparent)'};const gatewayTable:React.CSSProperties={...simpleTable,gridTemplateColumns:'1.5fr 1.2fr .8fr 1.2fr .6fr'};const sourceTable:React.CSSProperties={...simpleTable,gridTemplateColumns:'1.7fr 1fr 1fr 1fr 1.3fr'};const historyTable:React.CSSProperties={...simpleTable,gridTemplateColumns:'1.4fr .8fr .8fr 2fr'};const mappingRow:React.CSSProperties={display:'grid',gridTemplateColumns:'1fr 30px 1fr',gap:8,padding:'8px 0',borderBottom:'1px solid var(--svc-border-soft, #f1f5f9)',fontSize:12};const mappingEdit:React.CSSProperties={display:'grid',gridTemplateColumns:'22px 160px 1fr',alignItems:'center',gap:8,marginBottom:8};const editor:React.CSSProperties={marginTop:16,padding:18,border:'1px solid var(--svc-border, #c4b5fd)',borderRadius:10,background:'var(--svc-surface-2, #fafaff)'};const formGrid:React.CSSProperties={display:'grid',gridTemplateColumns:'repeat(2,minmax(0,1fr))',gap:'4px 16px'};const parameterRow:React.CSSProperties={display:'grid',gridTemplateColumns:'1fr 1.5fr',gap:14,alignItems:'center',padding:'8px 0',borderBottom:'1px solid var(--svc-border-soft, #f1f5f9)'};
const guideStyle:React.CSSProperties={padding:14,marginBottom:14,border:'1px solid var(--svc-border, #bae6fd)',background:'var(--svc-surface-2, #f0f9ff)',color:'var(--svc-text, #0c4a6e)',borderRadius:9,fontSize:12,lineHeight:1.55};
const modelHeader:React.CSSProperties={minHeight:62,padding:'10px 20px',display:'flex',alignItems:'center',gap:12,borderBottom:'1px solid var(--svc-border, #e2e8f0)',background:'var(--svc-header-gradient, linear-gradient(135deg,#ffffff,#f8fafc))'};const modelGlyph:React.CSSProperties={width:36,height:36,display:'grid',placeItems:'center',borderRadius:9,background:'var(--svc-glyph-bg, #ede9fe)',color:'var(--svc-glyph-color, #6d28d9)',fontSize:18,fontWeight:900};const modelKicker:React.CSSProperties={fontSize:9,fontWeight:800,letterSpacing:'1.2px',color:'var(--svc-kicker-color, #6d28d9)'};const modelMeta:React.CSSProperties={display:'block',fontSize:11,color:'var(--svc-muted, #64748b)'};const modelStatus:React.CSSProperties={marginLeft:'auto',padding:'5px 9px',borderRadius:999,background:'var(--svc-status-bg, #dcfce7)',color:'var(--svc-status-color, #166534)',fontSize:10,fontWeight:800,textTransform:'capitalize'};const modelShell:React.CSSProperties={display:'grid',gridTemplateColumns:'220px minmax(0,1fr)',flex:1,minHeight:0};const modelNav:React.CSSProperties={padding:'12px 10px',background:'var(--svc-surface, #f8fafc)',borderRight:'1px solid var(--svc-border, #e2e8f0)',display:'flex',flexDirection:'column',gap:4};const modelNavButton=(active:boolean):React.CSSProperties=>({display:'grid',gap:2,border:'1px solid '+(active?'var(--svc-nav-active-border, #c4b5fd)':'transparent'),borderRadius:8,borderLeft:`3px solid ${active?'var(--svc-nav-active-accent, #7c3aed)':'transparent'}`,background:active?'var(--svc-nav-active-bg, #f5f3ff)':'transparent',color:active?'var(--svc-nav-active-text, #4c1d95)':'var(--svc-text, #334155)',padding:'9px 11px',textAlign:'left',cursor:'pointer',fontSize:13});const modelMain:React.CSSProperties={padding:20,overflow:'auto',minWidth:0,background:'var(--svc-canvas, #f8fafc)',color:'var(--svc-text, inherit)'};const overviewHero:React.CSSProperties={display:'flex',justifyContent:'space-between',gap:16,alignItems:'flex-start',padding:18,marginBottom:16,border:'1px solid var(--svc-border, #e2e8f0)',borderRadius:12,background:'var(--svc-surface, #fff)',color:'var(--svc-text, inherit)'};const governedBadge:React.CSSProperties={padding:'7px 10px',borderRadius:8,background:'var(--svc-status-bg, #ecfdf5)',border:'1px solid var(--svc-status-border, #bbf7d0)',color:'var(--svc-status-color, #166534)',fontSize:11,fontWeight:800};const overviewGrid:React.CSSProperties={display:'grid',gridTemplateColumns:'1.35fr 1fr',gap:14};const overviewCard:React.CSSProperties={padding:16,border:'1px solid var(--svc-border, #e2e8f0)',borderRadius:11,background:'var(--svc-surface, #fff)',color:'var(--svc-text, inherit)'};const modelFacts:React.CSSProperties={display:'grid',gap:8,marginTop:16,paddingTop:14,borderTop:'1px solid var(--svc-border, #e2e8f0)',fontSize:12,color:'var(--svc-muted, #475569)'};
