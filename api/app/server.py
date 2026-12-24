from __future__ import annotations
import logging
import re
import uuid
import tempfile
import threading
import time
import os
import json
import secrets
import hashlib
import hmac
import urllib.request
import urllib.error
import urllib.parse
import io
import copy
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from collections import defaultdict, deque
from pathlib import Path
from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Response, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, FileResponse
from pydantic import BaseModel

logger = logging.getLogger("vtab.server")
from .storage import Store, META, DEMO, mask_sensitive_config, restore_masked_config, strip_sensitive_config
from .demo import seed, default_project, blank_project
from .transform_engine import preview, materialize, join_profile, ai_suggestions, suggest_calculated_column
from .semantic_engine import execute, measure, compile_query, cache_stats, clear_cache, semantic_query_health
from .dax_engine import dax_engine_health, diagnose_dax_definition, parse_measure_definition, repair_dax_definition
from .dax_v2 import analyze_measure as analyze_dax_v2, correct_measure, ensure_semantic_catalog, reconstruct_measure
from .dax_v2.service import engine_health as dax_v2_health
from .measure_registry import merge_measure_registry
from .measure_catalog import generate_measure_catalog
from .gemini import generate
from .local_engine import bootstrap_from_sqlite, ensure_analytics_ready, analytics_status, storage_stats, optimize_storage, delete_managed_table, create_calendar_table, calendar_column_catalog, table_columns, table_types, materialize_query, connect, promote_staged_table
from .connectors import demo_metadata,test_connection,import_file,import_file_path,import_cloud,import_database,workbook_sheets,SOURCE_CATALOG,safe_table_name,friendly_table_name,list_google_sheets,list_database_tables,refresh_table_name,stage_table_name,resolve_source_url,WEB_SOURCE_TYPES,FILE_SOURCE_TYPES
from .exports import report_pdf,report_pptx,send_report_email
from .paginated_reports import PaginatedReportError, render_paginated_pdf
from .package_service import export_package, import_package, inspect_package, FORMATS
from .data_bridge import router as data_bridge_router
from .reporting_service import (
    ServiceConflictError,
    ServiceValidationError,
    authenticate as service_authenticate,
    clear_service_runtime_caches,
    hydrate_snapshot_sources,
    get_semantic_model as service_get_semantic_model,
    list_workspace_semantic_models as service_list_workspace_semantic_models,
    list_versions as service_list_versions,
    list_workspace_reports as service_list_workspace_reports,
    publish_context as service_publish_context,
    publish_report as service_publish_report,
    restore_version as service_restore_version,
    update_semantic_model as service_update_semantic_model,
    register_cache_invalidator,
    invalidate_report_cache,
)
from .version import PRODUCT_VERSION
from .update_agent import update_agent, verify_agent_token, verify_webhook_signature

# Metadata initialization is deliberately non-destructive. Never unlink studio_meta.db
# on Windows: an active SQLite handle causes WinError 32 and deleting metadata can lose
# reports/projects. Store uses WAL + busy_timeout and retry instead.
try:
    seed()
except Exception as exc:
    raise RuntimeError(f"VTAB metadata initialization failed without deleting existing data: {exc}") from exc
# The analytical engine is intentionally NOT initialized during module import.
# Home/project metadata must be able to load even if DuckDB is unavailable, locked,
# or needs recovery. Data/Transform/Model endpoints initialize it lazily.
store=Store(); app=FastAPI(title='VTAB Reporting Studio API',version=PRODUCT_VERSION)

def _ticket_center_request(path: str, *, method: str = 'GET', payload: dict | None = None, timeout: int = 90) -> dict:
    base = os.environ.get('VTAB_TICKET_CENTER_URL', 'https://ticketing.139.59.32.39.nip.io').rstrip('/')
    key = os.environ.get('VTAB_TICKET_INTEGRATION_KEY', '').strip()
    if not key:
        raise HTTPException(503, 'VTAB Ticket Center integration is not configured.')
    headers = {'X-VTAB-Integration-Key': key}
    data = None
    if payload is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(payload).encode('utf-8')
    request = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as error:
        detail = error.read().decode('utf-8', errors='replace')
        raise HTTPException(error.code, f'Ticket Center rejected the request: {detail}') from error
    except Exception as error:
        raise HTTPException(502, 'VTAB Ticket Center is currently unavailable.') from error

def _ticket_center_link(payload: dict) -> dict:
    return _ticket_center_request('/api/integrations/link', method='POST', payload=payload, timeout=12)

def _jwt_email_claim(authorization: str | None) -> str:
    token = (authorization or '').replace('Bearer ', '', 1).strip() if authorization else ''
    parts = token.split('.')
    if len(parts) != 3:
        return ''
    try:
        import base64 as _b64
        padded = parts[1] + '=' * (-len(parts[1]) % 4)
        claims = json.loads(_b64.urlsafe_b64decode(padded.encode('ascii')).decode('utf-8'))
        return str(claims.get('email') or '').strip().lower()
    except Exception:
        return ''

def _resolve_ticket_email(user: dict, payload: dict, authorization: str | None, fallback: str = 'services-user@vtab.local') -> str:
    placeholders = {'', 'cloud@vtab', 'reporter@vtab.local', 'services-user@vtab.local', 'desktop-user@vtab.local'}
    for candidate in (
        user.get('email'),
        _jwt_email_claim(authorization),
        payload.get('reporter_email'),
        payload.get('actor_email'),
        payload.get('author_email'),
        payload.get('email'),
    ):
        clean = str(candidate or '').strip().lower()
        if clean and '@' in clean and clean not in placeholders:
            return clean
    return fallback

@app.post('/api/v1/service/ticket-center/link')
def service_ticket_center_link(payload: dict, authorization: str | None = Header(default=None)):
    user = _workspace_user(authorization)
    email = _resolve_ticket_email(user, payload, authorization)
    return _ticket_center_link({
        'user_id': str(user.get('id') or email),
        'email': email,
        'role': 'user',
        'app_version': PRODUCT_VERSION,
        'os_info': payload.get('os_info') or {},
        'workspace_id': payload.get('workspace_id'),
        'recent_errors': payload.get('recent_errors'),
        'source': str(payload.get('source') or 'services'),
        'open_view': payload.get('open_view') or 'submit',
    })

@app.post('/api/v1/service/ticket-center/tickets')
def service_ticket_center_create(payload: dict, authorization: str | None = Header(default=None)):
    user = _workspace_user(authorization)
    email = _resolve_ticket_email(user, payload, authorization)
    return _ticket_center_request('/api/integrations/tickets', method='POST', payload={
        'title': str(payload.get('title') or '').strip(),
        'description': str(payload.get('description') or '').strip(),
        'steps_to_reproduce': payload.get('steps_to_reproduce'),
        'category': str(payload.get('category') or 'bug').strip().lower(),
        'severity': str(payload.get('severity') or 'medium').strip().lower(),
        'source': str(payload.get('source') or 'services'),
        'app_version': str(payload.get('app_version') or PRODUCT_VERSION),
        'os_info': payload.get('os_info') or {},
        'diagnostic_logs': payload.get('diagnostic_logs'),
        'workspace_id': payload.get('workspace_id'),
        'reporter_email': email,
        'reporter_user_id': email if user.get('id') == 'supabase-cloud-user' else str(user.get('id') or email),
        'attachments': payload.get('attachments') or [],
    }, timeout=90)

@app.get('/api/v1/service/ticket-center/tickets')
def service_ticket_center_list(limit: int = 6, email: str | None = None, authorization: str | None = Header(default=None)):
    user = _workspace_user(authorization)
    resolved = _resolve_ticket_email(user, {'email': email or ''}, authorization, fallback='')
    q = f'limit={max(1, min(int(limit or 6), 20))}'
    if resolved:
        q += f'&email={urllib.parse.quote(resolved, safe="")}'
    return _ticket_center_request(f'/api/integrations/tickets?{q}', method='GET', timeout=15)

@app.get('/api/v1/service/ticket-center/tickets/{ticket_ref}')
def service_ticket_center_get(ticket_ref: str, authorization: str | None = Header(default=None)):
    _workspace_user(authorization)
    return _ticket_center_request(f'/api/integrations/tickets/{urllib.parse.quote(str(ticket_ref).strip().lstrip("#"), safe="")}', method='GET', timeout=20)

@app.post('/api/v1/service/ticket-center/tickets/{ticket_ref}/escalate')
def service_ticket_center_escalate(ticket_ref: str, payload: dict, authorization: str | None = Header(default=None)):
    user = _workspace_user(authorization)
    email = _resolve_ticket_email(user, payload, authorization)
    return _ticket_center_request(f'/api/integrations/tickets/{urllib.parse.quote(str(ticket_ref).strip().lstrip("#"), safe="")}/escalate', method='POST', payload={
        'reason': str(payload.get('reason') or 'User requested escalation via Services Support Chatbot').strip(),
        'actor_email': email,
    }, timeout=20)

@app.post('/api/v1/service/ticket-center/chat')
def service_ticket_center_chat(payload: dict, authorization: str | None = Header(default=None)):
    user = _workspace_user(authorization)
    email = _resolve_ticket_email(user, payload, authorization)
    return _ticket_center_request('/api/integrations/chat/message', method='POST', payload={
        'message': str(payload.get('message') or '').strip(),
        'history': payload.get('history') or [],
        'source': str(payload.get('source') or 'services'),
        'current_view': payload.get('current_view'),
        'workspace_id': payload.get('workspace_id'),
        'app_version': str(payload.get('app_version') or PRODUCT_VERSION),
        'os_info': payload.get('os_info') or {},
        'diagnostic_logs': payload.get('diagnostic_logs'),
        'reporter_email': email,
        'reporter_user_id': email if user.get('id') == 'supabase-cloud-user' else str(user.get('id') or email),
        'attachments': payload.get('attachments') or [],
    }, timeout=90)

@app.post('/api/v1/service/ticket-center/tickets/{ticket_ref}/chat/request')
def service_ticket_center_chat_request(ticket_ref: str, payload: dict, authorization: str | None = Header(default=None)):
    user = _workspace_user(authorization)
    email = _resolve_ticket_email(user, payload, authorization)
    ref = urllib.parse.quote(str(ticket_ref).strip().lstrip('#'), safe='')
    return _ticket_center_request(f'/api/integrations/tickets/{ref}/chat/request', method='POST', payload={
        'reason': str(payload.get('reason') or 'User requested live chat with a developer').strip(),
        'actor_email': email,
    }, timeout=20)

@app.get('/api/v1/service/ticket-center/tickets/{ticket_ref}/chat/messages')
def service_ticket_center_chat_messages(ticket_ref: str, authorization: str | None = Header(default=None)):
    _workspace_user(authorization)
    ref = urllib.parse.quote(str(ticket_ref).strip().lstrip('#'), safe='')
    return _ticket_center_request(f'/api/integrations/tickets/{ref}/chat/messages', method='GET', timeout=20)

@app.post('/api/v1/service/ticket-center/tickets/{ticket_ref}/chat/messages')
def service_ticket_center_chat_send(ticket_ref: str, payload: dict, authorization: str | None = Header(default=None)):
    user = _workspace_user(authorization)
    email = _resolve_ticket_email(user, payload, authorization)
    ref = urllib.parse.quote(str(ticket_ref).strip().lstrip('#'), safe='')
    return _ticket_center_request(f'/api/integrations/tickets/{ref}/chat/messages', method='POST', payload={
        'body': str(payload.get('body') or '').strip(),
        'author_email': email,
    }, timeout=20)

app.include_router(data_bridge_router)
# Compress larger API responses (report definitions, visual rows and export
# metadata) before they cross the public network. Static assets should also be
# compressed by the reverse proxy; see deploy/nginx-reportservices.conf.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
_extra_origins = [o.strip() for o in os.environ.get('VTAB_ALLOWED_ORIGINS','').split(',') if o.strip()]
_allow_all_origins = '*' in _extra_origins
app.add_middleware(
    CORSMiddleware,
    # tauri://localhost  → Tauri v2 on Linux / macOS
    # http://tauri.localhost  → Tauri v2 on Windows (WebView2, plain HTTP)
    # https://tauri.localhost → Tauri v2 on Windows (some configs)
    allow_origins=['*'] if _allow_all_origins else (['tauri://localhost','http://tauri.localhost','https://tauri.localhost'] + _extra_origins),
    allow_origin_regex=None if _allow_all_origins else r'https?://(127\.0\.0\.1|localhost):\d+',
    allow_credentials=not _allow_all_origins,  # credentials cannot be used with wildcard
    allow_methods=['*'],
    allow_headers=['*'],
)


_LOGIN_ATTEMPTS=defaultdict(deque)
_PASSWORD_RESET_OTP={}
_REGISTRATION_OTP={}  # email -> {hash, expires, name}

def _client_key(request):
    host=getattr(request.client,'host',None) or 'unknown'
    return host

@app.middleware('http')
async def security_headers(request, call_next):
    response=await call_next(request)
    response.headers.setdefault('X-Content-Type-Options','nosniff')
    response.headers.setdefault('Referrer-Policy','no-referrer')
    response.headers.setdefault('Permissions-Policy','camera=(), microphone=(), geolocation=(), payment=()')
    if request.url.path.startswith('/api/'):
        response.headers.setdefault('X-Frame-Options','DENY')
        response.headers.setdefault('Cache-Control','no-store' if request.url.path.startswith('/api/v1/auth') else 'no-cache')
        response.headers.setdefault('Content-Security-Policy',"default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
    else:
        response.headers.setdefault('X-Frame-Options','SAMEORIGIN')
        response.headers.setdefault('Content-Security-Policy',"default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; font-src 'self' data: https:; connect-src 'self' https: wss: blob: data:; worker-src 'self' blob:; frame-ancestors 'self'")
    return response


@app.middleware('http')
async def secure_authoring_api(request, call_next):
    """Protect desktop authoring APIs when launched in secure mode.

    Tests and library usage remain unaffected unless VTAB_ENFORCE_API_AUTH=1.
    Published-report endpoints retain their existing Workspace authentication policy.
    """
    path=request.url.path
    # Browsers send an unauthenticated OPTIONS preflight before authenticated
    # cross-origin requests that carry the Authorization header. Never apply
    # authoring authentication to preflight; CORSMiddleware must answer it.
    if request.method.upper() == 'OPTIONS':
        return await call_next(request)
    enforce=os.environ.get('VTAB_ENFORCE_API_AUTH','0')=='1'
    public=path in ('/api/v1/health','/api/v1/auth/status','/api/v1/auth/login','/api/v1/auth/me','/api/v1/auth/password-reset/request','/api/v1/auth/password-reset/confirm','/api/v1/auth/register/request','/api/v1/auth/register/confirm') or path.startswith('/api/v1/update') or path.startswith('/api/v1/webhook')
    consumer=path.startswith('/api/v1/published') or path.startswith('/api/v1/service/') or path.startswith('/api/v1/map/') or path.startswith('/api/v1/public/')
    if enforce and path.startswith('/api/v1/') and not public and not consumer:
        token=(request.headers.get('authorization') or '').replace('Bearer ','',1).strip()
        user=store.session_user(token)
        if not user:
            # When the Desktop App is configured with Supabase, it sends a Supabase JWT.
            # Local FastAPI doesn't have the JWT secret, but since this is bound to localhost
            # for a single desktop user, we trust long JWTs as the local Admin.
            if token.startswith('eyJ') and len(token) > 100:
                user = {'id': 'supabase-cloud-user', 'email': 'cloud@vtab', 'memberships': [{'role': 'Admin'}]}
            else:
                return JSONResponse({'detail':'Secure authoring sign-in required.'},status_code=401)
        roles={m.get('role') for m in user.get('memberships',[])}
        if path.startswith('/api/v1/admin/') and 'Admin' not in roles:
            return JSONResponse({'detail':'Administrator role required.'},status_code=403)
        if roles and roles.isdisjoint({'Admin','Contributor','Member'}):
            return JSONResponse({'detail':'This account has Viewer access only.'},status_code=403)
        request.state.vtab_user=user
    return await call_next(request)

class QueryReq(BaseModel):
    visualId:str|None=None; dimensions:list[str]=[]; measures:list[str]=[]; filters:list[dict]=[]; sort:list[dict]=[]; limit:int=200; roleId:str|None=None; distinct:bool=False
class PublishedBatchQueryReq(BaseModel):
    visualIds:list[str]=[]
    filters:list[dict]=[]
class PublishedSnapshotQueryReq(QueryReq):
    project:dict
class AuthoringSnapshotQueryReq(QueryReq):
    project:dict
class PaginatedPdfReq(BaseModel):
    project:dict|None=None; definitionId:str; filters:list[dict]=[]; parameters:dict={}; roleId:str|None=None; filename:str|None=None
class TransformReq(BaseModel):source:str;steps:list[dict];limit:int=200
class JoinProfileReq(BaseModel):source:str;steps:list[dict];otherTable:str;keys:list[dict]
class MeasureReq(BaseModel):name:str='';expression:str;project:dict|None=None
class MeasurePromptReq(BaseModel):prompt:str;project:dict|None=None
class AssistReq(BaseModel):prompt:str;context:dict
class SaveMeasureReq(BaseModel):name:str='';expression:str;originalName:str|None=None;project:dict|None=None
class MeasureCatalogReq(BaseModel):limit:int=360
class BulkMeasureItem(BaseModel):name:str;expression:str;originalName:str|None=None
class BulkMeasureReq(BaseModel):measures:list[BulkMeasureItem]
class CloudImportReq(BaseModel):sourceType:str;url:str;name:str|None=None;accessToken:str|None=None;sheetRange:str|None=None;options:dict|None=None;targetTable:str|None=None
class SheetsListReq(BaseModel):url:str;accessToken:str|None=None
class DatabaseImportReq(BaseModel):sourceType:str;config:dict;query:str;name:str|None=None;targetTable:str|None=None
class DataTablesReq(BaseModel):tables:list[str]|None=None
class ReconnectReq(BaseModel):tables:list[str];connectionId:str|None=None;sourceType:str|None=None;name:str|None=None;config:dict|None=None;refresh:bool=False
class DeleteMeasureReq(BaseModel):name:str;project:dict|None=None
class DatabaseTablesListReq(BaseModel):sourceType:str;config:dict
class AddModelTableReq(BaseModel):physicalTable:str;semanticName:str|None=None;sourceType:str|None=None
class ApplyTransformReq(BaseModel):source:str;steps:list[dict];name:str
class NewProjectReq(BaseModel):name:str
class AddTransformSourceReq(BaseModel):physicalTable:str;queryName:str|None=None
class AppendTablesReq(BaseModel):
    tables:list[str]; name:str='Folder_Append'; schemaMode:str='by_name'; removeSources:bool=True
class CalculatedColumnReq(BaseModel):source:str;steps:list[dict];name:str;expression:str
class CalculatedColumnPromptReq(BaseModel):source:str;steps:list[dict];prompt:str
class CalendarReq(BaseModel):
    name:str='Calendar'; mode:str='manual'; startDate:str|None=None; endDate:str|None=None; sourceTable:str|None=None; sourceColumn:str|None=None; columns:list[str]|None=None
class PasswordResetRequestReq(BaseModel):email:str
class PasswordResetConfirmReq(BaseModel):email:str; otp:str; newPassword:str
class RegisterRequestReq(BaseModel):email:str; name:str=''
class RegisterConfirmReq(BaseModel):email:str; otp:str; password:str; name:str=''
class ServicePublishReq(BaseModel):
    workspaceId:str
    reportName:str
    project:dict
    reportId:str|None=None
    desktopVersion:str=''
    reportSchemaVersion:str='1.0'
    changeDescription:str=''
    metadata:dict={}
    overwrite:bool=False
class SemanticModelUpdateReq(BaseModel):
    name:str|None=None
    description:str|None=None


def _is_date_column(column_name:str, db_type:str|None=None):
    n=(column_name or '').lower()
    t=(db_type or '').lower()
    # When database metadata is available it is authoritative. This prevents Calendar360
    # labels such as DateKey / DateISO from incorrectly creating hundreds of hierarchies.
    if t:
        return 'date' in t or 'time' in t or 'timestamp' in t
    return n in ('date','orderdate','shipdate','joindate','created','updated') or n.endswith('_date')

def _ensure_model_hierarchies(p:dict):
    model=p.setdefault('model',{})
    model.setdefault('columnTypes',{})
    model.setdefault('hierarchies',[])
    # Loading the project must never depend on DuckDB. Hierarchy enrichment is
    # optional metadata decoration; if the analytical engine is not ready, preserve
    # the model exactly as stored and allow the application shell to open.
    if not model.get('tables'):
        return p
    try:
        metadata={m['name']:m for m in demo_metadata()}
    except Exception:
        metadata={}
    existing_sources={h.get('sourceField') for h in model['hierarchies']}
    for table_name,table in model.get('tables',{}).items():
        meta=metadata.get(table.get('physical'),{})
        meta_types={c.get('name'):c.get('type','') for c in meta.get('columns',[])}
        for semantic_col,physical_col in table.get('columns',{}).items():
            semantic_field=f'{table_name}.{semantic_col}'
            db_type=meta_types.get(physical_col,'')
            if _is_date_column(semantic_col,db_type):
                model['columnTypes'][semantic_field]='date'
                if semantic_field not in existing_sources:
                    hid='date-'+re.sub(r'[^a-z0-9]+','-',semantic_field.lower()).strip('-')
                    model['hierarchies'].append({
                        'id':hid,'name':f'{semantic_col} Hierarchy','table':table_name,
                        'sourceField':semantic_field,'auto':True,
                        'levels':[
                            {'name':'Year','field':semantic_field+'::year'},
                            {'name':'Quarter','field':semantic_field+'::quarter'},
                            {'name':'Month','field':semantic_field+'::month'},
                            {'name':'Week','field':semantic_field+'::week'},
                            {'name':'Day','field':semantic_field+'::day'}
                        ]
                    })
                    existing_sources.add(semantic_field)
    return p


def _norm_model_token(value:str)->str:
    return re.sub(r'[^a-z0-9]+','',str(value or '').lower())

def _key_stem(column:str)->str:
    token=_norm_model_token(column)
    return re.sub(r'(identifier|id|key|code)$','',token)

def _fact_like_table(name:str)->bool:
    token=_norm_model_token(name)
    return bool(re.search(r'(fact|sales|sale|orders|order|transaction|transactions|activity|events|ledger|detail)',token))

def _auto_detect_model_relationships(p:dict)->list[dict]:
    """Create only high-confidence key relationships for newly materialized model tables.

    Detection is intentionally conservative: keys must have the same normalized name,
    look like an ID/key/code, and one table must clearly match the key stem while the
    other looks fact/transaction-like. This makes SalesData.CustomerID -> Customers.CustomerID
    and SalesData.ProductID -> Products.ProductID automatic without guessing weak joins.
    """
    model=p.setdefault('model',{})
    tables=model.setdefault('tables',{})
    rels=model.setdefault('relationships',[])
    added=[]
    names=list(tables)
    existing_pairs={(r.get('fromTable'),r.get('fromColumn'),r.get('toTable'),r.get('toColumn')) for r in rels}
    existing_pairs|={(r.get('toTable'),r.get('toColumn'),r.get('fromTable'),r.get('fromColumn')) for r in rels}
    for i,a in enumerate(names):
        for b in names[i+1:]:
            acols=list((tables[a].get('columns') or {}).keys())
            bcols=list((tables[b].get('columns') or {}).keys())
            bnorm={_norm_model_token(c):c for c in bcols}
            for ca in acols:
                token=_norm_model_token(ca)
                cb=bnorm.get(token)
                if not cb or not re.search(r'(id|key|code)$',token) or token in {'id','key','code'}:
                    continue
                stem=_key_stem(ca)
                if len(stem)<3:
                    continue
                an=_norm_model_token(a);bn=_norm_model_token(b)
                a_dim=stem in an and not _fact_like_table(a)
                b_dim=stem in bn and not _fact_like_table(b)
                a_fact=_fact_like_table(a);b_fact=_fact_like_table(b)
                if a_dim and b_fact:
                    dim,dim_col,fact,fact_col=a,ca,b,cb
                elif b_dim and a_fact:
                    dim,dim_col,fact,fact_col=b,cb,a,ca
                else:
                    continue
                if (dim,dim_col,fact,fact_col) in existing_pairs:
                    continue
                rel={'id':'auto-'+str(uuid.uuid4()),'fromTable':dim,'fromColumn':dim_col,'toTable':fact,'toColumn':fact_col,'cardinality':'1:*','filterDirection':'single','active':True,'autoDetected':True}
                rels.append(rel);added.append(rel)
                existing_pairs.add((dim,dim_col,fact,fact_col));existing_pairs.add((fact,fact_col,dim,dim_col))
    return added

def _retarget_relationship_table(model:dict,old_name:str,new_name:str):
    if old_name==new_name:return
    for r in model.get('relationships',[]):
        if r.get('fromTable')==old_name:r['fromTable']=new_name
        if r.get('toTable')==old_name:r['toTable']=new_name
    for h in model.get('hierarchies',[]):
        if h.get('table')==old_name:h['table']=new_name
        sf=h.get('sourceField')
        if isinstance(sf,str) and sf.startswith(old_name+'.'):h['sourceField']=new_name+sf[len(old_name):]

def _workspace_auth_required():
    return bool((store.get_setting('workspace_email',{}) or {}).get('requireWorkspaceLogin',False))

def _authoring_auth_required():
    return bool((store.get_setting('workspace_email',{}) or {}).get('requireAuthoringLogin',False))


def _enforce_viewer_block(authorization: str | None, report_id: str):
    if not authorization: return
    token = authorization.replace('Bearer ', '', 1).strip()
    if token.startswith('eyJ') and len(token) > 50:
        try:
            import base64, json as _json
            payload_b64 = token.split('.')[1]
            padding = 4 - len(payload_b64) % 4
            payload = _json.loads(base64.urlsafe_b64decode(payload_b64 + '=' * padding))
            user_id = payload.get('sub')
            if not user_id: return

            from .supabase_store import _admin_client
            sb = _admin_client()
            ws_id = None
            rep = sb.table('published_reports').select('workspace_id, owner_id').eq('id', report_id).limit(1).execute()
            if rep.data and rep.data[0].get('owner_id') == user_id:
                return # Report owner has full rights
            if rep.data and rep.data[0].get('workspace_id'):
                ws_id = rep.data[0]['workspace_id']
            
            allowed_export_roles = {'admin', 'owner', 'co-owner', 'coowner', 'contributor', 'member'}
            
            # Check workspace membership first
            if ws_id:
                mem = sb.table('workspace_members').select('role').eq('workspace_id', ws_id).eq('user_id', user_id).limit(1).execute()
                if mem.data and mem.data[0].get('role'):
                    ws_role = str(mem.data[0].get('role') or '').strip().lower()
                    if ws_role in allowed_export_roles:
                        return # User has export rights via workspace membership
                    if ws_role == 'viewer':
                        # Check if a direct grant elevates access (e.g. Co-Owner)
                        grant = sb.table('report_access_grants').select('role').eq('report_id', report_id).eq('user_id', user_id).limit(1).execute()
                        if grant.data and str(grant.data[0].get('role') or '').strip().lower() in allowed_export_roles:
                            return
                        raise HTTPException(403, 'Viewers are strictly prohibited from downloading or exporting reports.')

            # If not in workspace_members, check direct report access grant
            grant = sb.table('report_access_grants').select('role').eq('report_id', report_id).eq('user_id', user_id).limit(1).execute()
            if grant.data:
                g_role = str(grant.data[0].get('role') or '').strip().lower()
                if g_role in allowed_export_roles:
                    return
                if g_role == 'viewer':
                    raise HTTPException(403, 'Viewers are strictly prohibited from downloading or exporting reports.')
        except HTTPException:
            raise
        except Exception as e:
            print(f"Error in _enforce_viewer_block: {e}", flush=True)

# ── Embed-permissions helper ──────────────────────────────────────────────────
# The designated public viewer account whose Admin Console UI-permission
# settings are enforced for every iframe-embedded report view.
_EMBED_VIEWER_EMAIL = 'vtabpublicuser@gmail.com'

# Permission keys and their defaults (all enabled by default).
_EMBED_PERMISSION_DEFAULTS: dict = {
    'all_commands': True,
    'can_file': True,
    'can_home': True,
    'can_view': True,
    'can_share': True,
    'can_pdf': True,
    'can_ppt': True,
    'can_refresh': True,
    'can_subscribe': True,
    'can_alert': True,
    'can_download': True,
}

# Alias map: canonical key → legacy keys that may appear in older workspace data
_EMBED_PERMISSION_ALIASES: dict = {
    'can_file':      ('file_menu', 'file_ribbon'),
    'can_home':      ('home_ribbon',),
    'can_view':      ('view_ribbon',),
    'can_share':     ('share',),
    'can_pdf':       ('pdf',),
    'can_ppt':       ('ppt', 'powerpoint'),
    'can_refresh':   ('refresh',),
    'can_subscribe': ('subscribe',),
    'can_alert':     ('alerts', 'alert'),
    'can_download':  ('download_project', 'download'),
}

def _resolve_member_ui_permissions(description: dict, user_id: str = '', user_email: str = '') -> dict:
    """Resolve one member's flags without using the summary switch as a deny-all."""
    permission_map = description.get('member_ui_permissions') or {}
    configured: dict = {}
    if user_id and isinstance(permission_map.get(user_id), dict):
        configured = permission_map[user_id]
    if not configured and user_email:
        wanted = user_email.strip().lower()
        for key, value in permission_map.items():
            if str(key).strip().lower() == wanted and isinstance(value, dict):
                configured = value
                break
    normalized = dict(configured)
    for canonical, legacy_keys in _EMBED_PERMISSION_ALIASES.items():
        if canonical not in normalized:
            for legacy_key in legacy_keys:
                if legacy_key in normalized:
                    normalized[canonical] = normalized[legacy_key]
                    break
    resolved = {key: bool(normalized.get(key, default)) for key, default in _EMBED_PERMISSION_DEFAULTS.items()}
    command_keys = [key for key in resolved if key != 'all_commands']
    resolved['all_commands'] = all(resolved[key] for key in command_keys)
    return resolved

@app.get('/api/v1/published/{report_id}/embed-permissions')
def published_embed_permissions(report_id: str):
    """Return UI-permission settings for the public embed viewer account.

    Uses the service-role key internally so no user Bearer token is needed.
    This lets unauthenticated iframe viewers (Edge, Chrome, Safari) inherit
    exactly the permissions configured in the Admin Console for
    vtabpublicuser@gmail.com in the report's workspace.

    Non-embed (direct portal) flows never call this endpoint and are
    completely unaffected by this implementation.
    """
    defaults = {**_EMBED_PERMISSION_DEFAULTS}
    try:
        from .supabase_store import _admin_client
        sb = _admin_client()

        # 1. Look up the embed account's vtab_users row by email (case-insensitive).
        user_rows = (
            sb.table('vtab_users')
            .select('id')
            .ilike('email', _EMBED_VIEWER_EMAIL)
            .limit(1)
            .execute()
            .data or []
        )
        embed_user_id = str(user_rows[0].get('id') or '') if user_rows else ''

        # 2. Find the report and its workspace.
        report_rows = (
            sb.table('published_reports')
            .select('workspace_id,owner_id')
            .eq('id', report_id)
            .limit(1)
            .execute()
            .data or []
        )
        if not report_rows:
            return defaults

        workspace_id = report_rows[0].get('workspace_id')
        if not workspace_id:
            return defaults

        # 3. Read workspace description → member_ui_permissions.
        ws_rows = (
            sb.table('workspaces')
            .select('description')
            .eq('id', workspace_id)
            .limit(1)
            .execute()
            .data or []
        )
        if not ws_rows:
            return defaults

        try:
            description = json.loads(ws_rows[0].get('description') or '{}')
        except Exception:
            description = {}

        return _resolve_member_ui_permissions(description, embed_user_id, _EMBED_VIEWER_EMAIL)

    except Exception as exc:
        logger.warning('embed-permissions lookup failed for %s: %s', report_id, exc)
        return defaults


@app.get('/api/v1/published/{report_id}/ui-permissions')
def published_ui_permissions(report_id: str, authorization: str | None = Header(default=None)):
    """Return the authenticated user's authoritative command permissions."""
    token = _service_access_token(authorization)
    try:
        authenticated_user = service_authenticate(token)
        user_id = str(authenticated_user.get('id') or '')
        user_email = str(authenticated_user.get('email') or '')
        from .supabase_store import _admin_client
        sb = _admin_client()
        report_rows = sb.table('published_reports').select('workspace_id,owner_id').eq('id', report_id).limit(1).execute().data or []
        if not report_rows:
            raise HTTPException(404, 'Published report not found')
        report_row = report_rows[0]
        if str(report_row.get('owner_id') or '') == user_id:
            return {**_EMBED_PERMISSION_DEFAULTS}
        workspace_id = report_row.get('workspace_id')
        if not workspace_id:
            return {**_EMBED_PERMISSION_DEFAULTS}
        workspace_rows = sb.table('workspaces').select('description,owner_id,created_by').eq('id', workspace_id).limit(1).execute().data or []
        if not workspace_rows:
            raise HTTPException(404, 'Workspace not found')
        workspace = workspace_rows[0]
        if str(workspace.get('owner_id') or workspace.get('created_by') or '') == user_id:
            return {**_EMBED_PERMISSION_DEFAULTS}
        try:
            description = json.loads(workspace.get('description') or '{}')
        except Exception:
            description = {}
        return _resolve_member_ui_permissions(description, user_id, user_email)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning('ui-permissions lookup failed for %s: %s', report_id, exc)
        raise HTTPException(403, 'Unable to verify report command permissions.') from exc


def _enforce_report_ui_permission(authorization: str | None, report_id: str, permission: str):
    """Enforce the same per-user command policy used by the Services ribbon."""
    token = _service_access_token(authorization)
    try:
        authenticated_user = service_authenticate(token)
        user_id = str(authenticated_user.get('id') or '')
        user_email = str(authenticated_user.get('email') or '')
        from .supabase_store import _admin_client
        sb = _admin_client()
        report_rows = sb.table('published_reports').select('workspace_id,owner_id').eq('id', report_id).limit(1).execute().data or []
        if not report_rows:
            raise HTTPException(404, 'Published report not found')
        report_row = report_rows[0]
        if str(report_row.get('owner_id') or '') == user_id:
            return
        workspace_id = report_row.get('workspace_id')
        if not workspace_id:
            return
        workspace_rows = sb.table('workspaces').select('description,owner_id,created_by').eq('id', workspace_id).limit(1).execute().data or []
        if not workspace_rows:
            return
        workspace = workspace_rows[0]
        if str(workspace.get('owner_id') or workspace.get('created_by') or '') == user_id:
            return
        try:
            description = json.loads(workspace.get('description') or '{}')
        except Exception:
            description = {}
        configured = _resolve_member_ui_permissions(description, user_id, user_email)
        if configured.get(permission, True) is False:
            raise HTTPException(403, 'This command is disabled for your workspace role.')
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(403, 'Unable to verify this report command permission.') from error

def _workspace_user(authorization:str|None):
    if not (_workspace_auth_required() or _authoring_auth_required()): return {'id':'local','displayName':'Local Author','memberships':[{'role':'Admin'}]}
    token=(authorization or '').replace('Bearer ','',1).strip() if authorization else ''
    user=store.session_user(token)
    if not user and token.startswith('eyJ') and len(token)>100:
        return {'id':'supabase-cloud-user','email':'cloud@vtab','memberships':[{'role':'Admin'}]}
    if not user: raise HTTPException(401,'Workspace sign-in required.')
    return user

@app.get('/api/v1/auth/status')
def auth_status(): return {'required':_workspace_auth_required(),'authoringRequired':_authoring_auth_required()}

@app.post('/api/v1/auth/login')
def auth_login(payload:dict, request:Request):
    key=_client_key(request)+':' + str(payload.get('email') or '').lower().strip()
    now=time.time(); q=_LOGIN_ATTEMPTS[key]
    while q and now-q[0]>300:q.popleft()
    if len(q)>=10:raise HTTPException(429,'Too many failed login attempts. Try again later.')
    user=store.authenticate(payload.get('email'),payload.get('password'))
    if not user:
        q.append(now);time.sleep(min(0.8,0.08*len(q)));raise HTTPException(401,'Invalid email/password or disabled account.')
    q.clear()
    return {'token':store.create_session(user['id']),'user':user}

@app.get('/api/v1/auth/me')
def auth_me(authorization:str|None=Header(default=None)):
    return _workspace_user(authorization)

def _smtp_cfg():
    cfg=store.get_setting('workspace_email',{}) or {}
    return {
        'host':cfg.get('smtpHost') or os.environ.get('VTAB_SMTP_HOST'),
        'port':cfg.get('smtpPort') or os.environ.get('VTAB_SMTP_PORT') or 587,
        'username':cfg.get('smtpUsername') or os.environ.get('VTAB_SMTP_USERNAME'),
        'password':cfg.get('smtpPassword') or os.environ.get('VTAB_SMTP_PASSWORD'),
        'fromEmail':cfg.get('smtpFrom') or os.environ.get('VTAB_SMTP_FROM'),
        'ssl':cfg.get('smtpSsl',False) or os.environ.get('VTAB_SMTP_SSL','0')=='1',
        'startTls':cfg.get('smtpStartTls',True) if 'smtpStartTls' in cfg else os.environ.get('VTAB_SMTP_STARTTLS','1')!='0'
    }

def _supabase_admin(method,path,payload=None):
    url=(os.environ.get('VITE_SUPABASE_URL') or '').rstrip('/')
    key=os.environ.get('SUPABASE_SERVICE_ROLE_KEY') or os.environ.get('VITE_SUPABASE_SERVICE_ROLE_KEY') or ''
    if not url or not key:raise HTTPException(500,'Server password reset requires VITE_SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.')
    body=json.dumps(payload).encode('utf-8') if payload is not None else None
    req=urllib.request.Request(url+'/auth/v1'+path,data=body,method=method,headers={'apikey':key,'Authorization':'Bearer '+key,'Content-Type':'application/json'})
    try:
        with urllib.request.urlopen(req,timeout=20) as r:
            text=r.read().decode('utf-8')
            return json.loads(text) if text else {}
    except urllib.error.HTTPError as e:
        detail=e.read().decode('utf-8','ignore')
        raise HTTPException(e.code,detail or e.reason)

def _supabase_user_by_email(email:str):
    data=_supabase_admin('GET','/admin/users?per_page=1000')
    for u in data.get('users',[]) or []:
        if (u.get('email') or '').lower()==email:return u
    return None

@app.post('/api/v1/auth/password-reset/request')
def password_reset_request(req:PasswordResetRequestReq,request:Request):
    email=(req.email or '').strip().lower()
    if not email:raise HTTPException(400,'Enter your registered email address.')
    key='reset:'+_client_key(request)+':'+email;now=time.time();q=_LOGIN_ATTEMPTS[key]
    while q and now-q[0]>300:q.popleft()
    if len(q)>=3:raise HTTPException(429,'Too many reset attempts. Try again later.')
    user=_supabase_user_by_email(email)
    q.append(now)
    if not user:return {'ok':True}
    otp=f'{secrets.randbelow(1000000):06d}'
    _PASSWORD_RESET_OTP[email]={'hash':hashlib.sha256(otp.encode()).hexdigest(),'expires':now+600,'user_id':user.get('id')}
    send_report_email(smtp_cfg=_smtp_cfg(),to=[email],subject='Your Reporting tool password reset OTP',body=f'Use this 6-digit OTP to reset your password: {otp}\n\nThis code expires in 10 minutes. Do not share it with anyone.')
    return {'ok':True}

@app.post('/api/v1/auth/password-reset/confirm')
def password_reset_confirm(req:PasswordResetConfirmReq):
    email=(req.email or '').strip().lower();otp=(req.otp or '').strip();new_password=req.newPassword or ''
    if not email or not otp or not new_password:raise HTTPException(400,'Enter email, 6-digit OTP and new password.')
    if len(otp)!=6 or not otp.isdigit():raise HTTPException(400,'Enter the 6-digit OTP from your email.')
    if len(new_password)<6:raise HTTPException(400,'Password must be at least 6 characters.')
    
    calc_hash = hashlib.sha256(otp.encode()).hexdigest()

    # 1. Check in-memory password reset OTP (requested via Forgot Password)
    item=_PASSWORD_RESET_OTP.get(email)
    if item and time.time()<=item.get('expires', 0) and hmac.compare_digest(item.get('hash', ''), calc_hash):
        _supabase_admin('PUT','/admin/users/'+item['user_id'],{'password':new_password})
        _PASSWORD_RESET_OTP.pop(email,None)
        return {'ok':True}

    # 2. Check onboarding first-login OTP from Supabase user_metadata (set when Admin onboards user)
    user=_supabase_user_by_email(email)
    if user:
        meta = user.get('user_metadata') or {}
        first_hash = meta.get('first_login_otp_hash', '')
        first_expires = meta.get('first_login_otp_expires', 0)
        if first_hash and (time.time() <= first_expires or not first_expires):
            if hmac.compare_digest(first_hash, calc_hash) or secrets.compare_digest(first_hash, calc_hash):
                clean_meta = dict(meta)
                clean_meta.pop('first_login_otp_hash', None)
                clean_meta.pop('first_login_otp_expires', None)
                _supabase_admin('PUT', '/admin/users/' + user['id'], {
                    'password': new_password,
                    'user_metadata': clean_meta
                })
                _PASSWORD_RESET_OTP.pop(email, None)
                return {'ok': True}

    raise HTTPException(400, 'Invalid or expired OTP. Please enter the 6-digit OTP received in your email.')

@app.post('/api/v1/auth/register/request')
def register_request(req:RegisterRequestReq, request:Request):
    """Send a 6-digit OTP to the given email to verify it before account creation."""
    email=(req.email or '').strip().lower()
    name=(req.name or '').strip()
    if not email: raise HTTPException(400,'Enter your email address.')
    # Rate-limit: max 3 OTP sends per 5 minutes per IP+email
    key='reg:'+_client_key(request)+':'+email; now=time.time(); q=_LOGIN_ATTEMPTS[key]
    while q and now-q[0]>300: q.popleft()
    if len(q)>=3: raise HTTPException(429,'Too many registration attempts. Try again later.')
    q.append(now)
    # Check whether a Supabase user already exists with this email
    existing=_supabase_user_by_email(email)
    if existing: raise HTTPException(409,'An account with this email already exists. Please sign in.')
    otp=f'{secrets.randbelow(1000000):06d}'
    _REGISTRATION_OTP[email]={'hash':hashlib.sha256(otp.encode()).hexdigest(),'expires':now+600,'name':name}
    cfg=_smtp_cfg()
    subject='Your registration code'
    body=(
        f'Hello{" "+name if name else ""},\n\n'
        f'Your registration verification code is: {otp}\n\n'
        f'This code expires in 10 minutes. Do not share it with anyone.\n\n'
        f'If you did not request this, you can safely ignore this email.'
    )
    send_report_email(smtp_cfg=cfg, to=[email], subject=subject, body=body)
    return {'ok':True}

@app.post('/api/v1/auth/register/confirm')
def register_confirm(req:RegisterConfirmReq):
    """Verify OTP and create a new Supabase account with the given password."""
    email=(req.email or '').strip().lower()
    otp=(req.otp or '').strip()
    password=req.password or ''
    name=(req.name or '').strip()
    if not email or not otp or not password: raise HTTPException(400,'Email, OTP and password are all required.')
    if len(otp)!=6 or not otp.isdigit(): raise HTTPException(400,'Enter the 6-digit OTP from your email.')
    if len(password)<6: raise HTTPException(400,'Password must be at least 6 characters.')
    item=_REGISTRATION_OTP.get(email)
    if not item or time.time()>item['expires']: raise HTTPException(400,'OTP expired or not found. Request a new code.')
    if not hmac.compare_digest(item['hash'],hashlib.sha256(otp.encode()).hexdigest()): raise HTTPException(400,'Invalid OTP.')
    display_name=name or item.get('name') or ''
    # Create the user in Supabase (email is pre-confirmed because we verified the OTP ourselves)
    payload:dict={'email':email,'password':password,'email_confirm':True}
    if display_name: payload['user_metadata']={'display_name':display_name,'full_name':display_name}
    try:
        _supabase_admin('POST','/admin/users',payload)
    except HTTPException as e:
        detail=str(e.detail).lower()
        if 'already' in detail or 'exist' in detail or '422' in str(e.status_code):
            raise HTTPException(409,'An account with this email already exists. Please sign in.')
        raise
    _REGISTRATION_OTP.pop(email,None)
    return {'ok':True}


@app.get('/api/v1/health')
def health():
    return {'status':'ok','product':'VTAB Reporting Studio','version':PRODUCT_VERSION,'demoDatabase':DEMO.exists(),'metadataDatabase':META.exists(),'analyticalEngine':'DuckDB + Parquet ZSTD','analytics':analytics_status()}

def _authorize_update_request(authorization:str|None,agent_token:str|None)->dict:
    if verify_agent_token(agent_token):
        return {'kind':'agent'}
    token=(authorization or '').replace('Bearer ','',1).strip()
    if not token:
        raise HTTPException(401,'An authenticated Services administrator or update agent token is required.')
    user=store.session_user(token)
    if user:
        roles={str(item.get('role') or '') for item in user.get('memberships',[])}
        if roles and 'Admin' not in roles:
            raise HTTPException(403,'Administrator role required to manage Services updates.')
        return {'kind':'local','user':user}
    try:
        cloud_user=service_authenticate(token)
        return {'kind':'cloud','user':cloud_user}
    except Exception as exc:
        try:
            uid=_supabase_user_id_from_token(authorization)
            if uid:
                return {'kind':'cloud','user':{'id':uid}}
        except Exception:
            pass
        raise HTTPException(401,'The Services administrator session is invalid or expired.') from exc

@app.get('/api/v1/update/status')
def update_status(response: Response, authorization:str|None=Header(default=None),x_vtab_agent_token:str|None=Header(default=None)):
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    # Update availability is UI-only, non-sensitive metadata.
    # Allow read without authentication so the update banner displays
    # for all signed-in users regardless of Supabase token state.
    # Agent tokens and admin sessions are still accepted for compatibility.
    return update_agent.public_status()

@app.post('/api/v1/update/apply')
def update_apply(authorization:str|None=Header(default=None),x_vtab_agent_token:str|None=Header(default=None)):
    _authorize_update_request(authorization,x_vtab_agent_token)
    try:return update_agent.apply()
    except RuntimeError as exc:raise HTTPException(409,str(exc)) from exc

@app.post('/api/v1/update/cancel')
def update_cancel(payload:dict|None=None,authorization:str|None=Header(default=None),x_vtab_agent_token:str|None=Header(default=None)):
    _authorize_update_request(authorization,x_vtab_agent_token)
    try:return update_agent.cancel(str((payload or {}).get('reason') or 'Update offer cancelled by an administrator.'))
    except RuntimeError as exc:raise HTTPException(409,str(exc)) from exc

@app.post('/api/v1/update/complete')
def update_complete(payload:dict|None=None,authorization:str|None=Header(default=None),x_vtab_agent_token:str|None=Header(default=None)):
    _authorize_update_request(authorization,x_vtab_agent_token)
    p = payload or {}
    return update_agent.complete(p.get('commit_sha') or p.get('commitSha'), p.get('version'))

@app.post('/api/v1/update/offer')
@app.post('/api/v1/update/webhook')
@app.post('/api/v1/webhook/update')
async def update_offer(request:Request,authorization:str|None=Header(default=None),x_vtab_agent_token:str|None=Header(default=None),x_vtab_signature_256:str|None=Header(default=None),x_vtab_event_id:str|None=Header(default=None)):
    raw=await request.body()
    authorized=verify_agent_token(x_vtab_agent_token) or verify_webhook_signature(raw,x_vtab_signature_256)
    if not authorized and authorization:
        try:
            _authorize_update_request(authorization,x_vtab_agent_token)
            authorized=True
        except Exception:
            authorized=False
    if not authorized:
        raise HTTPException(401,'Valid update-agent authentication or webhook signature required.')
    try:
        payload=json.loads(raw.decode('utf-8')) if raw else {}
        if str(payload.get('event') or '').lower() in ('update_cancelled', 'cancelled'):
            return update_agent.cancel(payload.get('reason') or 'Update offer cancelled by Manager.')
        if str(payload.get('event') or '').lower() in ('update_completed', 'completed'):
            return update_agent.complete(payload.get('commit_sha') or payload.get('commitSha'), payload.get('version'))
        return update_agent.offer(payload,x_vtab_event_id)
    except (ValueError,json.JSONDecodeError) as exc:
        raise HTTPException(400,str(exc)) from exc

@app.get('/api/v1/analytics/health')
def analytics_health():
    try:
        return ensure_analytics_ready()
    except Exception as exc:
        raise HTTPException(503, 'Analytical engine is not ready. The authoring shell and project metadata remain available. Details: '+str(exc))
@app.get('/api/v1/diagnostics')
def diagnostics():
    p=None;err=None
    try:p=store.get_project('current')
    except Exception as e:err=str(e)
    return {'health':'ok','demoDatabase':str(DEMO),'demoExists':DEMO.exists(),'metadataDatabase':str(META),'metadataExists':META.exists(),'projectLoaded':bool(p),'projectName':p.get('name') if p else None,'error':err}
@app.get('/api/v1/project')
def project():
    last=None
    for attempt in range(4):
        try:
            p=store.get_project('current')
            if not p:
                p=blank_project('Untitled Report')
                store.save_project(p)
            p=_ensure_model_hierarchies(p)
            store.save_project(p)
            return p
        except Exception as exc:
            last=exc
            msg=str(exc).lower()
            if 'locked' not in msg and 'busy' not in msg and 'winerror 32' not in msg:
                break
            time.sleep(0.35*(attempt+1))
    msg=str(last or 'Unknown project initialization error')
    low=msg.lower()
    if 'locked' in low or 'busy' in low or 'winerror 32' in low:
        raise HTTPException(503,
            'Project metadata is temporarily busy. Your data was NOT deleted. '
            'Close any duplicate VTAB instance and retry. Details: '+msg)
    raise HTTPException(500,
        'Project initialization failed. No project data was deleted. '
        'Run DIAGNOSE_363.bat and review logs/api.err.log. Details: '+msg)

@app.post('/api/v1/projects/new')
def new_project(req:NewProjectReq):
    name=(req.name or '').strip()
    if not name:raise HTTPException(400,'Report name is required')
    p=blank_project(name);store.save_project(p);store.log('project.new',{'reportId':p['report']['id'],'name':name});return p

@app.put('/api/v1/project')
def save_project(payload:dict):
    payload['id']='current';payload['name']=payload.get('report',{}).get('name') or payload.get('name') or 'Untitled Report';store.save_project(payload)
    if payload.get('report'):store.save_report(payload['report'],payload)
    store.log('project.save',{'id':'current','reportId':payload.get('report',{}).get('id')});clear_cache();return {'ok':True}
@app.post('/api/v1/project/reset')
def reset():store.save_project(blank_project('Untitled Report'));return store.get_project('current')

@app.get('/api/v1/reports')
def list_reports():
    return store.list_reports()

@app.get('/api/v1/reports/{report_id}')
def get_report(report_id:str):
    item=store.get_report(report_id)
    if not item:
        raise HTTPException(404,'Report not found')
    return item

@app.post('/api/v1/reports')
def create_report(payload:dict):
    try:
        current=store.get_project('current')
        item=store.save_report(payload,current)
        store.log('report.create',{'id':item['id'],'name':item['name']})
        return item
    except Exception as e:
        raise HTTPException(400,str(e))

@app.put('/api/v1/reports/{report_id}')
def update_report(report_id:str,payload:dict):
    try:
        payload['id']=report_id
        current=store.get_project('current')
        if current:current['report']=payload;current['name']=payload.get('name') or current.get('name')
        item=store.save_report(payload,current)
        store.log('report.save',{'id':report_id,'name':item['name']})
        return item
    except Exception as e:
        raise HTTPException(400,str(e))

@app.put('/api/v1/reports/{report_id}/project')
def save_report_project(report_id:str,payload:dict):
    """Save one report's authoring snapshot without replacing another open report."""
    try:
        report=payload.get('report') or {}
        if report.get('id') and report.get('id')!=report_id:
            raise HTTPException(409,'Report identity does not match the save target')
        report['id']=report_id
        payload['report']=report
        payload['name']=report.get('name') or payload.get('name') or 'Untitled Report'
        current=store.get_project('current')
        if current and current.get('report',{}).get('id')==report_id:
            current_snapshot=json.loads(json.dumps(payload));current_snapshot['id']='current';store.save_project(current_snapshot)
        item=store.save_report(report,payload)
        store.log('report.project.save',{'id':report_id,'name':item['name']})
        clear_cache()
        return {'ok':True,'reportId':report_id,'updatedAt':item.get('updated_at')}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400,str(e))

@app.post('/api/v1/reports/{report_id}/open')
def open_report(report_id:str):
    item=store.get_report(report_id)
    if not item:raise HTTPException(404,'Report not found')
    if item.get('project'):
        p=item['project'];p['id']='current';p['report']=item['report'];p['name']=item['report'].get('name') or p.get('name')
    else:
        p=blank_project(item['report'].get('name') or 'Report');p['report']=item['report']
    p=_ensure_model_hierarchies(p);store.save_project(p);store.log('report.open',{'id':report_id});return p

@app.post('/api/v1/reports/{report_id}/duplicate')
def duplicate_report(report_id:str):
    item=store.duplicate_report(report_id)
    if not item:
        raise HTTPException(404,'Report not found')
    store.log('report.duplicate',{'id':report_id,'newId':item['id']})
    return item

@app.post('/api/v1/reports/{report_id}/rename')
def rename_report(report_id:str,payload:dict):
    name=(payload.get('name') or '').strip()
    if not name:
        raise HTTPException(400,'Report name is required')
    item=store.rename_report(report_id,name)
    if not item:
        raise HTTPException(404,'Report not found')
    store.log('report.rename',{'id':report_id,'name':name})
    return item

@app.delete('/api/v1/reports/{report_id}')
def delete_report(report_id:str):
    store.delete_report(report_id)
    store.log('report.delete',{'id':report_id})
    return {'ok':True}

@app.get('/api/v1/map/config')
def map_config():
    """Return non-secret map settings. Provider credentials never enter report JSON."""
    styles={}
    for name in ('light','dark','streets','satellite','minimal'):
        value=os.environ.get(f'VTAB_MAP_STYLE_{name.upper()}_URL','').strip()
        if value:styles[name]=value
    return {
        'defaultStyle':os.environ.get('VTAB_MAP_DEFAULT_STYLE_URL','https://demotiles.maplibre.org/style.json'),
        'styles':styles,
        'geocodingEnabled':True,
        'offlineTilesEnabled':bool(os.environ.get('VTAB_MAP_OFFLINE_STYLE_URL','').strip()),
    }

def _map_geocode_key(query):
    return hashlib.sha256(' '.join(str(query or '').strip().lower().split()).encode('utf-8')).hexdigest()

def _map_geocode_provider(query):
    base=os.environ.get('VTAB_MAP_GEOCODER_URL','').strip() or 'https://nominatim.openstreetmap.org/search'
    encoded=urllib.parse.quote(query,safe='')
    if '{query}' in base:url=base.replace('{query}',encoded)
    else:
        separator='&' if '?' in base else '?';url=f'{base}{separator}q={encoded}&format=json&limit=5'
    api_key=os.environ.get('VTAB_MAP_GEOCODER_API_KEY','').strip()
    if api_key:
        key_name=os.environ.get('VTAB_MAP_GEOCODER_KEY_PARAM','key').strip() or 'key'
        url+=('&' if '?' in url else '?')+urllib.parse.urlencode({key_name:api_key})
    headers={'Accept':'application/json','User-Agent':os.environ.get('VTAB_MAP_GEOCODER_USER_AGENT','VTAB-Reporting-Studio/5.0')}
    try:
        with urllib.request.urlopen(urllib.request.Request(url,headers=headers),timeout=6) as response:
            payload=json.loads(response.read().decode('utf-8'))
    except Exception:
        return {'status':'unmatched','candidates':[]}
    raw=payload.get('features') if isinstance(payload,dict) and isinstance(payload.get('features'),list) else payload.get('results') if isinstance(payload,dict) and isinstance(payload.get('results'),list) else payload if isinstance(payload,list) else []
    candidates=[]
    for item in raw[:5]:
        center=item.get('center') or item.get('geometry',{}).get('coordinates') or []
        lon=item.get('lon',item.get('longitude',center[0] if len(center)>1 else None));lat=item.get('lat',item.get('latitude',center[1] if len(center)>1 else None))
        try:lat=float(lat);lon=float(lon)
        except (TypeError,ValueError):continue
        if not (-90<=lat<=90 and -180<=lon<=180):continue
        candidates.append({'latitude':lat,'longitude':lon,'displayName':item.get('display_name') or item.get('place_name') or item.get('name') or query})
    if not candidates:return {'status':'unmatched','candidates':[]}
    first=candidates[0]
    return {'status':'ambiguous' if len(candidates)>1 else 'resolved','latitude':first['latitude'],'longitude':first['longitude'],'display_name':first['displayName'],'candidates':candidates}

@app.post('/api/v1/map/geocode')
def map_geocode(body:dict):
    queries=[]
    for value in body.get('queries') or []:
        query=' '.join(str(value or '').strip().split())
        if query and query not in queries:queries.append(query)
    if len(queries)>250:raise HTTPException(400,'A maximum of 250 unique locations can be geocoded per request.')
    results=[]
    for query in queries:
        key=_map_geocode_key(query);cached=store.get_map_geocode(key)
        if cached:
            results.append({'query':query,'status':cached['status'],'latitude':cached.get('latitude'),'longitude':cached.get('longitude'),'displayName':cached.get('display_name'),'candidates':cached.get('candidates',[]),'cached':True});continue
        resolved=_map_geocode_provider(query);store.save_map_geocode({'query_key':key,'query_text':query,**resolved})
        results.append({'query':query,'status':resolved['status'],'latitude':resolved.get('latitude'),'longitude':resolved.get('longitude'),'displayName':resolved.get('display_name'),'candidates':resolved.get('candidates',[]),'cached':False})
    return {'results':results}

@app.post('/api/v1/map/geocode/corrections')
def map_geocode_corrections(body:dict):
    saved=0
    for correction in body.get('corrections') or []:
        query=' '.join(str(correction.get('query') or '').strip().split())
        try:latitude=float(correction.get('latitude'));longitude=float(correction.get('longitude'))
        except (TypeError,ValueError):continue
        if not query or not (-90<=latitude<=90 and -180<=longitude<=180):continue
        store.save_map_geocode({'query_key':_map_geocode_key(query),'query_text':query,'status':'resolved','latitude':latitude,'longitude':longitude,'display_name':correction.get('displayName') or query,'candidates':[]});saved+=1
    return {'saved':saved}

@app.get('/api/v1/metadata')
def metadata():
    try:p=store.get_project('current')
    except Exception as e:
        store.log('metadata.error',{'error':str(e)})
        p=None
    is_demo=p and p.get('id')=='demo'
    all_meta=demo_metadata()
    if not is_demo:
        if not p: return []
        referenced=set()
        for q in p.get('transform',{}).get('queries',[]):
            if q.get('source'):referenced.add(q['source'])
        for t in p.get('model',{}).get('tables',{}).values():
            if t.get('physical'):referenced.add(t['physical'])
        return [m for m in all_meta if m['name'] in referenced and not m['name'].startswith('ETL_')]
    hidden={'Calendar'}
    return [m for m in all_meta if m['name'] not in hidden and not m['name'].startswith('ETL_')]
@app.delete('/api/v1/data/tables/{physical_table}')
def delete_data_table(physical_table:str):
    try:
        result=delete_managed_table(physical_table)
        p=project()
        # Remove ETL queries whose source was deleted and model tables that point to it.
        removed_queries=[q.get('id') for q in p.get('transform',{}).get('queries',[]) if q.get('source')==physical_table]
        p['transform']['queries']=[q for q in p.get('transform',{}).get('queries',[]) if q.get('source')!=physical_table]
        removed_tables=[n for n,x in p.get('model',{}).get('tables',{}).items() if x.get('physical')==physical_table]
        for n in removed_tables:p['model']['tables'].pop(n,None)
        if removed_tables:
            p['model']['relationships']=[r for r in p['model'].get('relationships',[]) if r.get('fromTable') not in removed_tables and r.get('toTable') not in removed_tables]
            p['model']['hierarchies']=[h for h in p['model'].get('hierarchies',[]) if h.get('table') not in removed_tables]
        store.save_project(p);clear_cache();store.log('data.table.delete',{'physicalTable':physical_table,'queries':removed_queries,'semanticTables':removed_tables})
        return {**result,'removedQueries':removed_queries,'removedSemanticTables':removed_tables,'project':p}
    except Exception as e:raise HTTPException(400,str(e))

@app.get('/api/v1/transform/calendar-columns')
def calendar_columns():
    return calendar_column_catalog()


@app.post('/api/v1/transform/calendar')
def create_calendar(req:CalendarReq):
    try:
        if req.mode=='column':
            result=create_calendar_table(req.name,source_table=req.sourceTable,source_column=req.sourceColumn,selected_columns=req.columns)
        else:
            result=create_calendar_table(req.name,start_date=req.startDate,end_date=req.endDate,selected_columns=req.columns)
        # Calendar first lands in Transform so the author can add/modify columns before Close & Apply.
        added=add_transform_source(AddTransformSourceReq(physicalTable=result['table'],queryName=req.name))
        store.log('transform.calendar.create',{'name':req.name,'table':result['table'],'rows':result['rows'],'mode':req.mode})
        return {**result,'queryId':added['queryId'],'queryName':added['queryName'],'project':added['project']}
    except Exception as e:raise HTTPException(400,str(e))


@app.get('/api/v1/published')
def list_published_reports(authorization:str|None=Header(default=None)):
    _workspace_user(authorization);return store.list_published()

@app.get('/api/v1/published/{report_id}')
def get_published_report(report_id:str,request:Request,authorization:str|None=Header(default=None)):
    try:
        _workspace_user(authorization)
    except HTTPException:
        pass
    bypass = bool(request.query_params.get('_t') or request.query_params.get('bypass_cache'))
    if bypass:
        invalidate_report_cache(report_id)
    item=store.get_published(report_id)
    if not bypass and item and item.get('project'):
        return item
    cloud_project=_get_cloud_project(report_id, bypass_cache=bypass)
    if cloud_project:
        report_name=(cloud_project.get('report') or {}).get('name') or cloud_project.get('name') or 'Published Report'
        return {
            'id': report_id,
            'name': report_name,
            'project': cloud_project,
            'role': 'Viewer',
            'updated_at': cloud_project.get('updated_at') or (cloud_project.get('report') or {}).get('updated_at'),
            'published_at': cloud_project.get('published_at') or (cloud_project.get('report') or {}).get('published_at')
        }
    if item and item.get('project'):
        return item
    raise HTTPException(404,'Published report not found')

@app.get('/api/v1/published/{report_id}/definition')
def published_report_definition(report_id:str,request:Request):
    """Return published report definition for viewers and iframe embeds."""
    bypass = bool(request.query_params.get('_t') or request.query_params.get('bypass_cache'))
    if bypass:
        invalidate_report_cache(report_id)
    item=store.get_published(report_id)
    if not bypass and item and item.get('project'):
        return item
    cloud_project=_get_cloud_project(report_id, bypass_cache=bypass)
    if cloud_project:
        report_name=(cloud_project.get('report') or {}).get('name') or cloud_project.get('name') or 'Published Report'
        return {
            'id': report_id,
            'name': report_name,
            'project': cloud_project,
            'role': 'Viewer',
            'updated_at': cloud_project.get('updated_at') or (cloud_project.get('report') or {}).get('updated_at'),
            'published_at': cloud_project.get('published_at') or (cloud_project.get('report') or {}).get('published_at')
        }
    raise HTTPException(404,'Published report not found')

@app.get('/api/v1/published/{report_id}/model-readiness')
def get_published_report_model_readiness(report_id: str):
    """Return Unified Data Model ID and refresh readiness for a published report."""
    try:
        from .supabase_store import _admin_client
        from .data_bridge import _CLOUD_SOURCE_TYPES
        sb = _admin_client()

        rep_row = sb.table('published_reports').select('id, workspace_id, semantic_model_id').eq('id', report_id).limit(1).execute().data or []
        rep = rep_row[0] if rep_row else {}
        model_id = str(rep.get('semantic_model_id') or '').strip()
        workspace_id = str(rep.get('workspace_id') or '').strip()

        if not model_id:
            m_row = sb.table('semantic_models').select('id, workspace_id, name').eq('report_id', report_id).limit(1).execute().data or []
            if m_row:
                model_id = str(m_row[0].get('id') or '').strip()
                if not workspace_id:
                    workspace_id = str(m_row[0].get('workspace_id') or '').strip()

        if not model_id:
            return {
                'ok': True,
                'has_model': False,
                'model_id': None,
                'workspace_id': workspace_id or None,
                'is_ready': False,
                'status': 'no_model',
                'blockers': ['No Unified Data Model connected to this report.']
            }

        model_rows = sb.table('semantic_models').select('id,workspace_id,report_id,name,definition').eq('id', model_id).limit(1).execute().data or []
        model = model_rows[0] if model_rows else {}
        model_name = model.get('name') or 'Unified Data Model'
        definition = model.get('definition') or {}
        if isinstance(definition, str):
            import json
            try:
                definition = json.loads(definition or '{}')
            except Exception:
                definition = {}

        source_manifest = definition.get('sourceManifest') or {}
        raw_sources = source_manifest.get('sources') or []
        definition_tables = set((definition.get('tables') or {}).keys())

        connections = sb.table('semantic_model_connections').select('id,name,source_type,status,table_mappings').eq('semantic_model_id', model_id).execute().data or []

        def _clean_type(val):
            k = str(val or '').lower()
            if 'postgres' in k: return 'postgresql'
            if 'sqlserver' in k or 'sql_server' in k or 'mssql' in k: return 'sqlserver'
            if 'mysql' in k: return 'mysql'
            if 'sheet' in k: return 'google_sheets'
            k = {'oracledb': 'oracle', 'supabase': 'supabase_db', 'aws_s3': 's3', 'web': 'web_api'}.get(k, k)
            return k or 'unknown'

        sources = [s for s in raw_sources if _clean_type(s.get('type') or s.get('sourceType')) not in ('managed_file', 'published_data', 'snapshot', 'file')]

        all_cloud = bool(sources) and all(_clean_type(s.get('type') or s.get('sourceType')) in _CLOUD_SOURCE_TYPES for s in sources)
        has_connected_cloud = bool(sources) and all(
            _clean_type(s.get('type') or s.get('sourceType')) in _CLOUD_SOURCE_TYPES and
            any(
                ((c.get('name') and c.get('name') == s.get('name')) or _clean_type(c.get('source_type')) == _clean_type(s.get('type') or s.get('sourceType'))) and
                c.get('status') == 'connected'
                for c in connections
            )
            for s in sources
        )

        # Bridge binding check
        bridge_online = False
        binding_rows = sb.table('semantic_model_bridge_bindings').select('bridge_id').eq('semantic_model_id', model_id).limit(1).execute().data or []
        if binding_rows and binding_rows[0].get('bridge_id'):
            b_rows = sb.table('vtab_data_bridges').select('status').eq('id', binding_rows[0]['bridge_id']).limit(1).execute().data or []
            if b_rows:
                bridge_online = b_rows[0].get('status') == 'online'

        bridge_ready = bool(sources) and bridge_online

        # Check table mappings
        live_connections = [row for row in connections if row.get('source_type') != 'managed_file']
        mapped_tables = {
            str(item.get('table') or '').strip()
            for row in live_connections if row.get('status') == 'connected'
            for item in (row.get('table_mappings') or []) if item.get('table')
        }
        untested = [str(row.get('name') or row.get('id')) for row in live_connections if row.get('table_mappings') and row.get('status') != 'connected']
        missing = sorted(definition_tables.difference(mapped_tables))
        direct_ready = not (not live_connections or untested or missing)

        is_ready = direct_ready or (all_cloud and has_connected_cloud) or bridge_ready

        blockers = []
        if not is_ready:
            if not sources:
                blockers = ['Republish from the updated Desktop to include source identity.']
            elif all_cloud:
                blockers = ['Configure and connect all cloud data sources.'] if not has_connected_cloud else []
            elif bridge_ready:
                blockers = []
            else:
                blockers = ['Connect an online Desktop Data Bridge or configure a direct connection.']

        return {
            'ok': True,
            'has_model': True,
            'model_id': model_id,
            'model_name': model_name,
            'workspace_id': workspace_id or None,
            'is_ready': is_ready,
            'status': 'ready' if is_ready else 'setup_required',
            'blockers': blockers,
        }
    except Exception as exc:
        return {
            'ok': False,
            'has_model': False,
            'model_id': None,
            'is_ready': False,
            'status': 'error',
            'blockers': [str(exc)]
        }

@app.post('/api/v1/publish')
def publish_current_project():
    p=store.get_project('current')
    if not p:raise HTTPException(404,'No current project')
    item=store.publish_project(p);store.log('report.publish',{'id':item['id'],'name':item['name']})
    return {'ok':True,'id':item['id'],'name':item['name'],'viewerPath':f'/?viewer={item["id"]}','publishedAt':item.get('published_at')}

@app.delete('/api/v1/published/{report_id}')
def unpublish_report(report_id:str):
    store.unpublish(report_id);store.log('report.unpublish',{'id':report_id});return {'ok':True}

# ── Cloud (Supabase) endpoints ────────────────────────────────────────────────
# These are ADDITIVE. The existing SQLite-backed endpoints above are unchanged.

@app.post('/api/v1/publish-cloud')
def publish_to_cloud(authorization:str|None=Header(default=None)):
    """Publish the current project to Supabase cloud storage."""
    try:
        from .supabase_store import publish_to_cloud as _pub, grant_owner as _grant_owner
    except ImportError:
        raise HTTPException(503,'supabase package not installed. Run: pip install supabase')
    p=store.get_project('current')
    if not p:raise HTTPException(404,'No current project')
    try:
        token = authorization.split(' ')[1] if authorization and authorization.startswith('Bearer ') else None
        result=_pub(p, token)
        if token:
            try:
                owner_id=_supabase_user_id_from_token(authorization)
                _grant_owner(result['id'], owner_id, token)
            except Exception:
                pass
        store.log('report.publish_cloud',{'id':result['id'],'name':result['name']})
        return {'ok':True,'id':result['id'],'name':result['name'],'publishedAt':result.get('published_at')}
    except RuntimeError as e:raise HTTPException(503,str(e))

@app.post('/api/v1/cloud/share')
def cloud_share_report(payload:dict,authorization:str|None=Header(default=None)):
    """Grant a registered user Viewer or Co-Owner access to a cloud report."""
    try:
        from .supabase_store import grant_access as _grant
    except ImportError:
        raise HTTPException(503,'supabase package not installed')
    report_id=payload.get('report_id');email=payload.get('email');role=payload.get('role','Viewer')
    if not report_id or not email:raise HTTPException(400,'report_id and email are required')
    try:
        granter_id=_supabase_user_id_from_token(authorization)
    except Exception as e:
        raise HTTPException(401,f'Unauthorized: {e}')
    token = authorization.split(' ')[1] if authorization and authorization.startswith('Bearer ') else None
    try:
        result=_grant(report_id, email, role, granter_id, token)
        return result
    except PermissionError as e:raise HTTPException(403,str(e))
    except ValueError as e:raise HTTPException(404,str(e))

@app.get('/api/v1/cloud/reports')
def cloud_list_reports(authorization:str|None=Header(default=None)):
    """List all cloud reports accessible to the authenticated Supabase user."""
    try:
        from .supabase_store import list_accessible_reports as _list
    except ImportError:
        raise HTTPException(503,'supabase package not installed')
    try:
        user_id=_supabase_user_id_from_token(authorization)
    except Exception:
        return []
    try:
        return _list(user_id)
    except Exception as exc:
        logger.warning(f"Failed to fetch reports from Supabase: {exc}")
        return []

@app.post('/api/v1/cloud/sync-data')
def cloud_sync_data(project: dict, authorization: str | None = Header(default=None)):
    import os, hashlib
    supabase_url = os.environ.get('VITE_SUPABASE_URL', '').rstrip('/')
    anon_key = os.environ.get('VITE_SUPABASE_ANON_KEY', '')
    if not supabase_url or not anon_key:
        raise HTTPException(503, 'Reporting Service storage is not configured. Check the Supabase URL and public anon key in desktop.env.')
    token = _service_access_token(authorization)
    try:
        cloud_user = service_authenticate(token)
    except PermissionError as error:
        raise HTTPException(401, str(error))
    bearer = token

    try:
        from storage3._sync.client import SyncStorageClient
        headers = {
            'apiKey': anon_key,
            'Authorization': f'Bearer {bearer}'
        }
        sb_storage = SyncStorageClient(f'{supabase_url}/storage/v1', headers)
    except Exception as e:
        raise HTTPException(503, f'Could not initialize private report storage: {e}')
        
    from .local_engine import COLUMNAR
    from pathlib import Path as _Path
    
    def _find_parquet(t_name: str, t_def: dict):
        """Try multiple name variants to find the physical parquet file.
        
        Uses COLUMNAR directly (AppData path) rather than _parquet_path which
        may resolve relative to the source directory in dev mode.
        """
        physical = t_def.get('physical', '')
        candidates = [
            t_name,                          # exact semantic name
            physical,                        # physical name from model definition
            f'ETL_{t_name}',                 # ETL transform prefix
            f'Imported_{t_name}',            # Direct import prefix
        ]
        if physical:
            candidates += [
                f'ETL_{physical}',
                f'Imported_{physical}',
                # physical already has prefix; also try stripping it
                physical.removeprefix('ETL_'),
                physical.removeprefix('Imported_'),
            ]
        # Build the real columnar path (AppData) - sanitize same way as _parquet_path
        real_columnar = _Path(str(COLUMNAR))
        for name in dict.fromkeys(candidates):  # deduplicate, preserve order
            if not name:
                continue
            safe = ''.join(c if c.isalnum() or c == '_' else '_' for c in name).strip('_') or 'Table'
            p = real_columnar / f'{safe[:100]}.parquet'
            if p.exists():
                return p
        return None

    report_id = str((project.get('report') or {}).get('id') or project.get('id') or 'unassigned')
    report_id = ''.join(c if c.isalnum() or c in ('-', '_') else '_' for c in report_id)[:100]

    def _upload_bytes(file_bytes: bytes, safe_name: str, suffix: str) -> str:
        """Upload bytes to a private user/report prefix and return its storage path."""
        h = hashlib.md5(file_bytes).hexdigest()[:8]
        filename = f"{safe_name}_{h}{suffix}"
        storage_path = f"{cloud_user['id']}/{report_id}/{filename}"
        try:
            sb_storage.from_('vtab-reports').upload(
                storage_path,
                file_bytes,
                {"content-type": "application/octet-stream", "upsert": "true"}
            )
        except Exception as exc:
            raise HTTPException(502, f"Private report data upload failed: {exc}")
        return storage_path

    tables = project.get('model', {}).get('tables', {})
    synced_tables = []
    failed_tables = []
    for t_name, t_def in tables.items():
        safe_name = ''.join(c if c.isalnum() else '_' for c in t_name)
        path = _find_parquet(t_name, t_def)
        if path is None:
            if t_def.get('sourceStoragePath'):
                synced_tables.append(t_name)
                t_def.pop('sourceUrl', None)
            else:
                failed_tables.append(f'{t_name} (local Parquet snapshot not found)')
            continue
        try:
            with open(path, 'rb') as source_file:
                file_bytes = source_file.read()
            if not file_bytes:
                raise ValueError('snapshot file is empty')
            t_def['sourceStoragePath'] = _upload_bytes(file_bytes, safe_name, '.parquet')
            t_def.pop('sourceUrl', None)
            synced_tables.append(t_name)
        except HTTPException:
            raise
        except Exception as error:
            failed_tables.append(f'{t_name} ({error})')

    if failed_tables:
        raise HTTPException(
            502,
            'Publish stopped because report data could not be prepared: ' + '; '.join(failed_tables) +
            '. Refresh or re-import these tables in Desktop, then publish again.'
        )
    if tables and len(synced_tables) != len(tables):
        raise HTTPException(502, 'Publish stopped because not every semantic table received a private data snapshot.')
    return {'project': project, 'syncedTables': synced_tables, 'tableCount': len(tables)}

@app.post('/api/v1/cloud/upload-package')
async def cloud_upload_package(file:UploadFile=File(...), authorization:str|None=Header(default=None)):
    """Upload a .vtabpkg or .vtabapp to the cloud."""
    try:
        from .supabase_store import upload_package as _upload
    except ImportError:
        raise HTTPException(503,'supabase package not installed')
    user_id=_supabase_user_id_from_token(authorization)
    token=authorization.split(' ')[1] if authorization else None
    content = await file.read()
    try:
        return _upload(content, file.filename, user_id, token)
    except ValueError as e: raise HTTPException(400,str(e))
    except Exception as e: raise HTTPException(500,str(e))

@app.get('/api/v1/cloud/workspaces')
def cloud_list_workspaces(authorization:str|None=Header(default=None)):
    """List workspaces the user is a member of."""
    try:
        from .supabase_store import list_workspaces as _list
    except ImportError:
        raise HTTPException(503,'supabase package not installed')
    user_id=_supabase_user_id_from_token(authorization)
    try:
        return _list(user_id)
    except Exception as e:
        logger.warning(f"Failed to fetch workspaces from Supabase: {e}")
        return []

@app.get('/api/v1/cloud/workspaces/{workspace_id}')
def cloud_get_workspace(workspace_id:str, authorization:str|None=Header(default=None)):
    """Get workspace details, members, and reports."""
    try:
        from .supabase_store import get_workspace_detail as _get
    except ImportError:
        raise HTTPException(503,'supabase package not installed')
    user_id=_supabase_user_id_from_token(authorization)
    try:
        return _get(workspace_id, user_id)
    except PermissionError as e: raise HTTPException(403,str(e))
    except ValueError as e: raise HTTPException(404,str(e))
    except Exception as e: raise HTTPException(400,str(e))

@app.post('/api/v1/cloud/workspaces')
def cloud_create_workspace(payload:dict, authorization:str|None=Header(default=None)):
    """Create a new workspace."""
    raise HTTPException(403, "Workspace creation is restricted to the Admin Application.")
    try:
        from .supabase_store import create_workspace as _create
    except ImportError:
        raise HTTPException(503,'supabase package not installed')
    user_id=_supabase_user_id_from_token(authorization)
    name = payload.get('name')
    if not name: raise HTTPException(400,'name is required')
    try:
        return _create(name, user_id)
    except Exception as e: raise HTTPException(400,str(e))

@app.delete('/api/v1/cloud/workspaces/{workspace_id}')
def cloud_delete_workspace(workspace_id:str, authorization:str|None=Header(default=None)):
    raise HTTPException(403, "Only administrators using the Admin Panel can delete workspaces.")


@app.delete('/api/v1/cloud/reports/{report_id}')
def cloud_delete_report(report_id:str, authorization:str|None=Header(default=None)):
    """Delete a cloud report."""
    try:
        from .supabase_store import delete_published_report_cloud as _delete
    except ImportError:
        raise HTTPException(503,'supabase package not installed')
    user_id=_supabase_user_id_from_token(authorization)
    try:
        return _delete(report_id, user_id)
    except PermissionError as e: raise HTTPException(403,str(e))
    except Exception as e: raise HTTPException(400,str(e))


@app.post('/api/v1/cloud/workspaces/{workspace_id}/members')
def cloud_add_workspace_member(workspace_id:str, payload:dict, authorization:str|None=Header(default=None)):
    """Add a member to a workspace."""
    try:
        from .supabase_store import add_workspace_member as _add
    except ImportError:
        raise HTTPException(503,'supabase package not installed')
    user_id=_supabase_user_id_from_token(authorization)
    email = payload.get('email')
    role = payload.get('role', 'Member')
    if not email: raise HTTPException(400,'email is required')
    try:
        return _add(workspace_id, email, role, user_id)
    except PermissionError as e: raise HTTPException(403,str(e))
    except ValueError as e: raise HTTPException(404,str(e))
    except Exception as e: raise HTTPException(400,str(e))


@app.delete('/api/v1/cloud/workspaces/{workspace_id}/members/{target_user_id}')
def cloud_remove_workspace_member(workspace_id:str, target_user_id:str, authorization:str|None=Header(default=None)):
    """Remove a member from a workspace."""
    try:
        from .supabase_store import remove_workspace_member as _remove
    except ImportError:
        raise HTTPException(503,'supabase package not installed')
    user_id=_supabase_user_id_from_token(authorization)
    try:
        return _remove(workspace_id, target_user_id, user_id)
    except PermissionError as e: raise HTTPException(403,str(e))
    except ValueError as e: raise HTTPException(400,str(e))
    except Exception as e: raise HTTPException(400,str(e))


@app.post('/api/v1/cloud/workspaces/{workspace_id}/reports')
def cloud_share_report_to_workspace(workspace_id:str, payload:dict, authorization:str|None=Header(default=None)):
    """Share a report into a workspace."""
    try:
        from .supabase_store import share_report_to_workspace as _share
    except ImportError:
        raise HTTPException(503,'supabase package not installed')
    user_id=_supabase_user_id_from_token(authorization)
    report_id = payload.get('report_id')
    if not report_id: raise HTTPException(400,'report_id is required')
    try:
        return _share(report_id, workspace_id, user_id)
    except PermissionError as e: raise HTTPException(403,str(e))
    except Exception as e: raise HTTPException(400,str(e))



@app.get('/api/v1/cloud/users/search')
def cloud_search_users(q: str = '', authorization: str | None = Header(default=None)):
    """Search registered users by email prefix for autocomplete."""
    try:
        from .supabase_store import search_users as _search
    except ImportError:
        raise HTTPException(503, 'supabase package not installed')
    _supabase_user_id_from_token(authorization)  # Require auth
    try:
        return _search(q.strip() if q else '')
    except Exception as e:
        raise HTTPException(400, str(e))


def _service_access_token(authorization: str | None) -> str:
    if not authorization or not authorization.startswith('Bearer '):
        raise HTTPException(401, 'Sign in to the Reporting Service first.')
    token = authorization.split(' ', 1)[1].strip()
    if not token:
        raise HTTPException(401, 'Sign in to the Reporting Service first.')
    return token


def _service_error(error: Exception):
    if isinstance(error, ServiceConflictError):
        raise HTTPException(409, str(error))
    if isinstance(error, PermissionError):
        raise HTTPException(403, str(error))
    if isinstance(error, ServiceValidationError):
        raise HTTPException(400, str(error))
    if isinstance(error, ValueError):
        raise HTTPException(400, str(error))
    message = str(error)
    if 'session' in message.lower() or 'jwt' in message.lower() or 'token' in message.lower():
        raise HTTPException(401, message)
    raise HTTPException(503, message)


@app.get('/api/v1/service/publish-context')
def reporting_service_publish_context(authorization: str | None = Header(default=None)):
    """Return only workspaces in which the authenticated user may publish."""
    try:
        return service_publish_context(_service_access_token(authorization))
    except Exception as error:
        _service_error(error)


@app.get('/api/v1/service/workspaces/{workspace_id}/reports')
def reporting_service_workspace_reports(workspace_id: str, authorization: str | None = Header(default=None)):
    """List reports in a selected workspace so Desktop can confirm replacement."""
    try:
        return service_list_workspace_reports(workspace_id, _service_access_token(authorization))
    except Exception as error:
        _service_error(error)


@app.get('/api/v1/service/workspaces/{workspace_id}/semantic-models')
def reporting_service_workspace_semantic_models(workspace_id: str, authorization: str | None = Header(default=None)):
    """List Unified Data Models as independent workspace assets."""
    try:
        return service_list_workspace_semantic_models(workspace_id, _service_access_token(authorization))
    except Exception as error:
        _service_error(error)


@app.get('/api/v1/service/semantic-models/{semantic_model_id}')
def reporting_service_semantic_model(semantic_model_id: str, authorization: str | None = Header(default=None)):
    """Return model metadata, definition, versions and connected reports."""
    try:
        return service_get_semantic_model(semantic_model_id, _service_access_token(authorization))
    except Exception as error:
        _service_error(error)


@app.get('/api/v1/service/semantic-models/{semantic_model_id}/rls')
def semantic_model_rls(semantic_model_id: str, authorization: str | None = Header(default=None)):
    from .rls_runtime import get_configuration
    try:return get_configuration(semantic_model_id, _service_access_token(authorization))
    except Exception as error:_service_error(error)


@app.post('/api/v1/service/semantic-models/{semantic_model_id}/rls/members')
def semantic_model_rls_add_member(semantic_model_id: str, payload: dict, authorization: str | None = Header(default=None)):
    from .rls_runtime import add_member
    try:return add_member(semantic_model_id, str(payload.get('roleId') or ''), str(payload.get('principalType') or 'user'), str(payload.get('principal') or ''), _service_access_token(authorization))
    except Exception as error:_service_error(error)


@app.delete('/api/v1/service/semantic-models/{semantic_model_id}/rls/members/{membership_id}')
def semantic_model_rls_remove_member(semantic_model_id: str, membership_id: str, authorization: str | None = Header(default=None)):
    from .rls_runtime import remove_member
    try:return remove_member(semantic_model_id, membership_id, _service_access_token(authorization))
    except Exception as error:_service_error(error)


@app.post('/api/v1/service/semantic-models/{semantic_model_id}/rls/test-user')
def semantic_model_rls_test_user(semantic_model_id: str, payload: dict, authorization: str | None = Header(default=None)):
    from .rls_runtime import test_user
    try:return test_user(semantic_model_id, str(payload.get('email') or ''), _service_access_token(authorization))
    except Exception as error:_service_error(error)


@app.post('/api/v1/service/semantic-models/{semantic_model_id}/rls/groups')
def semantic_model_rls_create_group(semantic_model_id: str, payload: dict, authorization: str | None = Header(default=None)):
    from .rls_runtime import create_group
    try:return create_group(semantic_model_id,str(payload.get('name') or ''),_service_access_token(authorization))
    except Exception as error:_service_error(error)


@app.post('/api/v1/service/semantic-models/{semantic_model_id}/rls/groups/{group_id}/members')
def semantic_model_rls_add_group_user(semantic_model_id: str, group_id: str, payload: dict, authorization: str | None = Header(default=None)):
    from .rls_runtime import add_group_user
    try:return add_group_user(semantic_model_id,group_id,str(payload.get('email') or ''),_service_access_token(authorization))
    except Exception as error:_service_error(error)


@app.patch('/api/v1/service/semantic-models/{semantic_model_id}')
def reporting_service_update_semantic_model(
    semantic_model_id: str,
    payload: SemanticModelUpdateReq,
    authorization: str | None = Header(default=None),
):
    """Update safe semantic-model metadata; definitions still change only through Publish."""
    try:
        return service_update_semantic_model(
            semantic_model_id,
            payload.model_dump(exclude_none=True),
            _service_access_token(authorization),
        )
    except Exception as error:
        _service_error(error)


@app.get('/api/v1/service/semantic-models/{semantic_model_id}/runtime')
def semantic_model_runtime(semantic_model_id: str, authorization: str | None = Header(default=None)):
    from .supabase_store import get_semantic_model_runtime
    try:
        return get_semantic_model_runtime(semantic_model_id, _supabase_user_id_from_token(authorization))
    except Exception as error:
        _service_error(error)


def _validate_google_sheets_table_mappings(model: dict, config: dict, mappings: list[dict]) -> dict | None:
    """Verify every mapped worksheet exists and matches its model table columns."""
    import io
    import openpyxl
    import pandas as pd
    from .connectors import _download_public_xlsx, list_google_sheets
    from .refresh_worker import validate_refresh_frame
    from .reporting_service import _extract_sheet_name

    if not mappings:
        return None
    definition = model.get('definition') or {}
    if isinstance(definition, str):
        definition = json.loads(definition or '{}')
    model_tables = (definition.get('tables') or {}) if isinstance(definition, dict) else {}
    token = config.get('access_token') or config.get('token')
    xlsx_cache: dict[str, bytes] = {}

    for raw_mapping in mappings:
        if not isinstance(raw_mapping, dict):
            continue
        table_name = str(raw_mapping.get('table') or '').strip()
        if not table_name:
            continue
        url = str(raw_mapping.get('url') or config.get('url') or config.get('sheet_url') or '').strip()
        if not url or '/spreadsheets/d/' not in url:
            continue
        sheet_name = str(raw_mapping.get('sheet') or raw_mapping.get('sheet_name') or '').strip() or _extract_sheet_name(raw_mapping)
        if token:
            sheets = list_google_sheets(url, token)
            titles = [str(item.get('title') or '') for item in sheets if item.get('title')]
            if sheet_name and titles and sheet_name not in titles:
                return {'ok': False, 'message': f'Worksheet "{sheet_name}" for table "{table_name}" was not found. Available worksheets: {", ".join(titles)}.'}
            continue
        if url not in xlsx_cache:
            xlsx_cache[url] = _download_public_xlsx(url)
        xlsx_data = xlsx_cache[url]
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_data), read_only=True, data_only=True)
        try:
            titles = list(wb.sheetnames)
        finally:
            wb.close()
        if sheet_name and sheet_name not in titles:
            return {'ok': False, 'message': f'Worksheet "{sheet_name}" for table "{table_name}" was not found. Available worksheets: {", ".join(titles)}.'}
        target_sheet: Any = sheet_name or (titles[0] if titles else 0)
        try:
            frame = pd.read_excel(io.BytesIO(xlsx_data), sheet_name=target_sheet, nrows=5, engine='openpyxl')
        except Exception as err:
            return {'ok': False, 'message': f'Could not read worksheet "{target_sheet}" for table "{table_name}": {err}'}
        if table_name in model_tables:
            try:
                validate_refresh_frame(frame, table_name, model_tables[table_name])
            except ValueError as err:
                return {'ok': False, 'message': str(err)}
    return None


def _validate_native_query_mappings(payload: dict) -> str | None:
    """Catch a missing or unsafe query while saving instead of at the next refresh."""
    from .connectors import NATIVE_FRAME_FAMILIES, _database_family, _mongodb_query, _safe_select
    family = _database_family(str(payload.get('source_type') or ''))
    if family not in NATIVE_FRAME_FAMILIES:
        return None
    for item in payload.get('table_mappings') or []:
        table, query = str(item.get('table') or ''), str(item.get('query') or '')
        try:
            (_mongodb_query if family == 'mongodb' else _safe_select)(query)
        except ValueError as error:
            return f'Table "{table}": {error if query.strip() else "enter the source query or collection."}'
    return None


def _test_semantic_model_connection_payload(semantic_model_id: str, payload: dict, authorization: str | None) -> dict:
    from .supabase_store import _admin_client, _semantic_model_manager, resolve_connection_secrets
    sb = _admin_client()
    model = _semantic_model_manager(sb, semantic_model_id, _supabase_user_id_from_token(authorization))
    gateway_id = str(payload.get('gateway_id') or '').strip()
    if gateway_id:
        gateways = sb.table('vtab_gateways').select('name,status,execution_mode').eq('id', gateway_id).eq('workspace_id', model['workspace_id']).limit(1).execute().data or []
        if not gateways:
            return {'ok': False, 'message': 'The selected gateway cluster is not available in this workspace.'}
        gateway = gateways[0]
        if gateway.get('status') != 'online':
            return {'ok': False, 'message': f'Gateway "{gateway.get("name") or gateway_id}" is offline.'}
        if gateway.get('execution_mode') != 'service_network':
            return {'ok': False, 'message': 'This on-premises gateway has no connected agent runtime. Install/connect the gateway agent before testing.'}
    connection_id = str(payload.get('id') or '').strip()
    rows = []
    if connection_id:
        rows = sb.table('semantic_model_connections').select('source_type,connection_config,credentials_enc').eq('id', connection_id).eq('semantic_model_id', semantic_model_id).limit(1).execute().data or []
    safe_config, credentials = resolve_connection_secrets(payload, rows[0] if rows else None)
    config = {**safe_config, **credentials}
    mapping_error = _validate_native_query_mappings(payload)
    if mapping_error:
        return {'ok': False, 'message': mapping_error}
    result = test_connection({'type': payload.get('source_type'), 'config': config})
    if result.get('ok') and str(payload.get('source_type') or '').strip().lower() == 'google_sheets':
        mapping_error = _validate_google_sheets_table_mappings(model, config, payload.get('table_mappings') or [])
        if mapping_error is not None:
            return mapping_error
    return result


@app.post('/api/v1/service/semantic-models/{semantic_model_id}/connections/test')
def semantic_model_test_connection(semantic_model_id: str, payload: dict, authorization: str | None = Header(default=None)):
    try:
        return _test_semantic_model_connection_payload(semantic_model_id, payload, authorization)
    except Exception as error:
        return {'ok': False, 'message': str(error)}


@app.post('/api/v1/service/workspaces/{workspace_id}/gateways')
def semantic_model_save_gateway(workspace_id: str, payload: dict, authorization: str | None = Header(default=None)):
    from .supabase_store import save_workspace_gateway
    try:
        return save_workspace_gateway(workspace_id, payload, _supabase_user_id_from_token(authorization))
    except Exception as error:
        _service_error(error)


@app.post('/api/v1/service/semantic-models/{semantic_model_id}/connections')
def semantic_model_save_connection(semantic_model_id: str, payload: dict, authorization: str | None = Header(default=None)):
    from .supabase_store import save_semantic_model_connection
    try:
        test_result = _test_semantic_model_connection_payload(semantic_model_id, payload, authorization)
        if not test_result.get('ok'):
            raise ValueError(test_result.get('message') or 'Connection test failed. Correct the settings before saving.')
        payload = {**payload, 'tested_at': datetime.now(timezone.utc).isoformat()}
        return save_semantic_model_connection(semantic_model_id, payload, _supabase_user_id_from_token(authorization))
    except Exception as error:
        _service_error(error)


@app.delete('/api/v1/service/semantic-models/{semantic_model_id}/connections/{connection_id}')
def semantic_model_remove_connection(semantic_model_id: str, connection_id: str, authorization: str | None = Header(default=None)):
    from .supabase_store import delete_semantic_model_connection
    try:
        return delete_semantic_model_connection(semantic_model_id, connection_id, _supabase_user_id_from_token(authorization))
    except Exception as error:
        _service_error(error)


@app.put('/api/v1/service/semantic-models/{semantic_model_id}/parameters')
def semantic_model_save_parameters(semantic_model_id: str, payload: dict, authorization: str | None = Header(default=None)):
    from .supabase_store import save_semantic_model_parameters
    try:
        return save_semantic_model_parameters(semantic_model_id, payload.get('parameters') or [], _supabase_user_id_from_token(authorization))
    except Exception as error:
        _service_error(error)


@app.put('/api/v1/service/semantic-models/{semantic_model_id}/schedule')
def semantic_model_save_schedule(semantic_model_id: str, payload: dict, authorization: str | None = Header(default=None)):
    from .supabase_store import save_semantic_model_schedule
    try:
        return save_semantic_model_schedule(semantic_model_id, payload, _supabase_user_id_from_token(authorization))
    except Exception as error:
        _service_error(error)


@app.post('/api/v1/service/semantic-models/{semantic_model_id}/refresh-now')
def semantic_model_run_now(semantic_model_id: str, authorization: str | None = Header(default=None)):
    from .supabase_store import semantic_model_refresh_now
    try:
        return semantic_model_refresh_now(semantic_model_id, _supabase_user_id_from_token(authorization))
    except Exception as error:
        _service_error(error)


@app.get('/api/v1/service/semantic-models/{semantic_model_id}/refresh-history')
def semantic_model_history(semantic_model_id: str, limit: int = 50, authorization: str | None = Header(default=None)):
    from .supabase_store import semantic_model_refresh_history
    try:
        return semantic_model_refresh_history(semantic_model_id, _supabase_user_id_from_token(authorization), limit)
    except Exception as error:
        _service_error(error)


@app.get('/api/v1/service/semantic-models/{semantic_model_id}/refresh-status/{job_id}')
def semantic_model_run_status(semantic_model_id: str, job_id: str, authorization: str | None = Header(default=None)):
    from .supabase_store import semantic_model_refresh_status
    try:
        return semantic_model_refresh_status(semantic_model_id, job_id, _supabase_user_id_from_token(authorization))
    except Exception as error:
        _service_error(error)


@app.post('/api/v1/service/semantic-models/{semantic_model_id}/test-refresh-notification')
def semantic_model_test_notification(semantic_model_id: str, payload: dict | None = None, authorization: str | None = Header(default=None)):
    user_id = _supabase_user_id_from_token(authorization)
    from .supabase_store import _admin_client, _semantic_model_manager
    from .notification_service import create_notification
    try:
        sb = _admin_client()
        model = _semantic_model_manager(sb, semantic_model_id, user_id)
        report_id = str(model.get('report_id') or '')
        body = payload or {}
        mode = str(body.get('mode') or 'success')
        model_name = str(model.get('name') or 'Unified Data Model')

        if mode == 'failure':
            title = f"Refresh failed: {model_name}"
            message = "Test notification: The data refresh could not connect to the remote source (simulated test failure)."
            severity = "error"
            event_type = "refresh.failed"
        else:
            title = f"Refresh completed: {model_name}"
            message = "Test notification: The data refresh completed successfully. All mapped tables refreshed."
            severity = "success"
            event_type = "refresh.succeeded"

        ws_id = model.get('workspace_id')
        if ws_id:
            from .notification_service import notify_workspace_members
            member_results = notify_workspace_members(
                workspace_id=ws_id,
                event_type=event_type,
                title=title,
                message=message,
                category="refresh",
                severity=severity,
                report_id=report_id,
                object_type="semantic_model",
                object_id=semantic_model_id,
                action_url=f"/?viewer={report_id}" if report_id else "/",
                override_channels=["in_app", "email"],
                fallback_user_id=user_id,
            )
            return {"ok": True, "title": title, "result": member_results}

        res = create_notification(
            user_id=user_id,
            event_type=event_type,
            category="refresh",
            severity=severity,
            title=title,
            message=message,
            organization_id=model.get('organization_id'),
            workspace_id=model.get('workspace_id'),
            report_id=report_id,
            object_type="semantic_model",
            object_id=semantic_model_id,
            action_url=f"/?viewer={report_id}" if report_id else "/",
            override_channels=["in_app", "email"],
        )
        return {"ok": True, "title": title, "result": res}
    except Exception as error:
        _service_error(error)


@app.delete('/api/v1/service/semantic-models/{semantic_model_id}')
def semantic_model_delete(semantic_model_id: str, authorization: str | None = Header(default=None)):
    from .supabase_store import delete_semantic_model
    try:
        return delete_semantic_model(semantic_model_id, _supabase_user_id_from_token(authorization))
    except Exception as error:
        _service_error(error)


@app.post('/api/v1/service/publish')
def reporting_service_publish(payload: ServicePublishReq, request: Request, authorization: str | None = Header(default=None)):
    """Validate and transactionally publish a versioned common report definition."""
    try:
        configured_url = os.environ.get('VTAB_WEB_URL', '').strip().rstrip('/')
        if not configured_url:
            forwarded_proto = request.headers.get('x-forwarded-proto') or request.url.scheme
            forwarded_host = request.headers.get('x-forwarded-host') or request.headers.get('host') or ''
            configured_url = f'{forwarded_proto}://{forwarded_host}'.rstrip('/') if forwarded_host else ''
        result = service_publish_report(payload.model_dump(), _service_access_token(authorization), configured_url)
        report_id = str(result.get('reportId') or payload.reportId or '')
        invalidate_report_cache(report_id)
        return result
    except Exception as error:
        _service_error(error)


@app.get('/api/v1/service/reports/{report_id}/versions')
def reporting_service_versions(report_id: str, authorization: str | None = Header(default=None)):
    try:
        return service_list_versions(report_id, _service_access_token(authorization))
    except Exception as error:
        _service_error(error)


@app.post('/api/v1/service/reports/{report_id}/versions/{version_id}/restore')
def reporting_service_restore_version(report_id: str, version_id: str, authorization: str | None = Header(default=None)):
    try:
        result = service_restore_version(report_id, version_id, _service_access_token(authorization))
        invalidate_report_cache(report_id)
        return result
    except Exception as error:
        _service_error(error)


@app.get('/api/v1/scheduler/jobs')
def scheduler_list_jobs(report_id: str, authorization: str | None = Header(default=None)):
    """List scheduled refresh jobs for a report."""
    try:
        from .supabase_store import list_scheduled_jobs as _list
    except ImportError:
        raise HTTPException(503, 'supabase package not installed')
    user_id = _supabase_user_id_from_token(authorization)
    try:
        return _list(report_id, user_id)
    except Exception as e:
        raise HTTPException(400, str(e))


@app.get('/api/v1/scheduler/preflight')
def scheduler_preflight(authorization: str | None = Header(default=None)):
    from .supabase_store import refresh_preflight
    return refresh_preflight(_supabase_user_id_from_token(authorization))


@app.post('/api/v1/scheduler/jobs')
def scheduler_create_job(payload: dict, authorization: str | None = Header(default=None)):
    """Create or update a scheduled data refresh job."""
    try:
        from .supabase_store import upsert_scheduled_job as _upsert
    except ImportError:
        raise HTTPException(503, 'supabase package not installed')
    user_id = _supabase_user_id_from_token(authorization)
    report_id = payload.get('report_id')
    source_type = payload.get('source_type')
    cron_expr = payload.get('cron_expr')
    interval_label = payload.get('interval_label', '')
    credentials = payload.get('credentials', {})
    job_id = payload.get('job_id')
    timezone_name = payload.get('timezone', 'UTC')
    source_config = payload.get('source_config') or {}
    notify_on_failure = payload.get('notify_on_failure', True)
    notify_on_success = payload.get('notify_on_success', False)
    if not report_id or not source_type or not cron_expr:
        raise HTTPException(400, 'report_id, source_type, and cron_expr are required')
    allowed = ('google_sheets', 'postgresql', 'postgres', 'redshift', 'sqlserver', 'synapse', 'fabric_warehouse', 'mysql', 'mariadb', 'snowflake', 'supabase', 'supabase_db', 'oracle', 'oracledb', 'databricks', 'bigquery', 'mongodb',
               'web_api', 'azure_blob', 'adls_gen2', 's3', 'aws_s3', 'gcs')
    if source_type not in allowed:
        raise HTTPException(400, f"source_type must be one of: {', '.join(allowed)}")
    try:
        return _upsert(report_id, source_type, cron_expr, interval_label, credentials, user_id, job_id, timezone_name, source_config, notify_on_failure, notify_on_success)
    except Exception as e:
        raise HTTPException(400, str(e))


@app.delete('/api/v1/scheduler/jobs/{job_id}')
def scheduler_delete_job(job_id: str, authorization: str | None = Header(default=None)):
    """Delete a scheduled job."""
    try:
        from .supabase_store import delete_scheduled_job as _delete
    except ImportError:
        raise HTTPException(503, 'supabase package not installed')
    user_id = _supabase_user_id_from_token(authorization)
    try:
        return _delete(job_id, user_id)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post('/api/v1/scheduler/jobs/{job_id}/test-connection')
def scheduler_test_connection(job_id: str, payload: dict, authorization: str | None = Header(default=None)):
    """Test a data source connection using provided credentials."""
    _supabase_user_id_from_token(authorization)
    source_type = payload.get('source_type', '')
    credentials = payload.get('credentials', {})
    try:
        if source_type == 'google_sheets':
            from .connectors import list_google_sheets
            url = str(credentials.get('sheet_url') or credentials.get('url') or '').strip()
            if not url:
                raise ValueError('A shared Google Sheets URL is required.')
            try:
                sheets = list_google_sheets(url)
            except Exception as error:
                raise ValueError(
                    'Could not access this Google Sheet. Confirm the URL is correct and '
                    'sharing is set to "Anyone with the link - Viewer". '
                    f'Details: {error}'
                ) from error
            if not sheets:
                raise ValueError('Google Sheets returned no worksheets.')
            return {
                'ok': True,
                'message': f'Google Sheets connection successful ({len(sheets)} worksheet{"s" if len(sheets) != 1 else ""} found).'
            }
        from .connectors import test_connection as _test_connection
        return _test_connection({'type': source_type, 'config': dict(credentials)})
    except Exception as e:
        return {'ok': False, 'message': str(e)}


@app.post('/api/v1/scheduler/discover-tables')
def scheduler_discover_tables(payload: dict, authorization: str | None = Header(default=None)):
    """Connect to a tested database and return its selectable table navigator."""
    _supabase_user_id_from_token(authorization)
    source_type = str(payload.get('source_type') or '').lower()
    credentials = payload.get('credentials') or {}
    if source_type == 'google_sheets':
        url = str(credentials.get('sheet_url') or credentials.get('url') or '').strip()
        if not url:
            raise HTTPException(400, 'A shared Google Sheets URL is required.')
        try:
            from .connectors import list_google_sheets
            sheets = list_google_sheets(url)
            return [
                {
                    'schema': 'Google Sheets',
                    'name': str(sheet.get('title') or ''),
                    'qualifiedName': str(sheet.get('title') or ''),
                    'url': url,
                    'sheet': str(sheet.get('title') or '')
                }
                for sheet in sheets
                if str(sheet.get('title') or '').strip()
            ]
        except Exception as error:
            raise HTTPException(400, f'Unable to discover Google Sheets worksheets: {error}')
    try:
        from .connectors import list_database_tables
        if source_type not in ('postgresql', 'postgres', 'redshift', 'sqlserver', 'synapse', 'fabric_warehouse', 'mysql', 'mariadb', 'snowflake', 'supabase', 'supabase_db', 'oracle', 'oracledb', 'databricks', 'bigquery', 'mongodb'):
            raise ValueError(f'Table discovery is not available for {source_type}.')
        return list_database_tables(source_type, credentials)
    except Exception as error:
        raise HTTPException(400, str(error))


@app.post('/api/v1/scheduler/jobs/{job_id}/run-now')
def scheduler_run_now(job_id: str, authorization: str | None = Header(default=None)):
    from .supabase_store import request_refresh_now
    try:
        return request_refresh_now(job_id, _supabase_user_id_from_token(authorization))
    except PermissionError as error:
        raise HTTPException(403, str(error))
    except ValueError as error:
        raise HTTPException(404, str(error))


@app.patch('/api/v1/scheduler/jobs/{job_id}/status')
def scheduler_change_status(job_id: str, payload: dict, authorization: str | None = Header(default=None)):
    from .supabase_store import set_scheduled_job_status
    try:
        return set_scheduled_job_status(job_id, _supabase_user_id_from_token(authorization), payload.get('status', ''))
    except PermissionError as error:
        raise HTTPException(403, str(error))
    except ValueError as error:
        raise HTTPException(400, str(error))


@app.get('/api/v1/scheduler/history')
def scheduler_history(report_id: str, limit: int = 50, authorization: str | None = Header(default=None)):
    from .supabase_store import list_refresh_runs
    try:
        return list_refresh_runs(report_id, _supabase_user_id_from_token(authorization), limit)
    except PermissionError as error:
        raise HTTPException(403, str(error))
    except ValueError as error:
        raise HTTPException(404, str(error))


@app.get('/api/v1/scheduler/reports/{report_id}/schema')
def scheduler_report_schema(report_id: str, authorization: str | None = Header(default=None)):
    from .supabase_store import get_refresh_schema
    try:
        return get_refresh_schema(report_id, _supabase_user_id_from_token(authorization))
    except PermissionError as error:
        raise HTTPException(403, str(error))
    except ValueError as error:
        raise HTTPException(404, str(error))


def _supabase_user_id_from_token(authorization:str|None)->str:
    """Decode the Supabase JWT and return the user's UUID. Raises 401 on failure."""
    import base64,json as _json
    if not authorization or not authorization.startswith('Bearer '):
        raise HTTPException(401,'Missing or invalid Authorization header')
    token=authorization.split(' ',1)[1]
    try:
        payload_b64=token.split('.')[1]
        padding=4-len(payload_b64)%4
        payload=_json.loads(base64.urlsafe_b64decode(payload_b64+'='*padding))
        uid=payload.get('sub')
        if not uid:raise ValueError('No sub claim')
        return uid
    except Exception:
        raise HTTPException(401,'Invalid Supabase JWT')


# ── Notification and email automation foundation ───────────────────────────

@app.get('/api/v1/service/notifications')
def service_notifications(limit:int=30,cursor:str|None=None,unread_only:bool=False,authorization:str|None=Header(default=None)):
    from .notification_service import list_notifications
    try:
        return list_notifications(_supabase_user_id_from_token(authorization),limit=limit,cursor=cursor,unread_only=unread_only)
    except Exception as error:
        logger.warning(f"Failed to fetch notifications from Supabase: {error}")
        return {'notifications': [], 'unread_count': 0}


@app.patch('/api/v1/service/notifications/{notification_id}')
def service_update_notification(notification_id:str,payload:dict,authorization:str|None=Header(default=None)):
    from .notification_service import update_notification
    try:
        return update_notification(_supabase_user_id_from_token(authorization),notification_id,read=payload.get('read'),dismissed=payload.get('dismissed'))
    except ValueError as error: raise HTTPException(404,str(error))
    except RuntimeError as error: raise HTTPException(503,str(error))


@app.post('/api/v1/service/notifications/read-all')
def service_read_all_notifications(authorization:str|None=Header(default=None)):
    from .notification_service import mark_all_read
    try:return mark_all_read(_supabase_user_id_from_token(authorization))
    except RuntimeError as error:raise HTTPException(503,str(error))


@app.get('/api/v1/service/notification-preferences')
def service_notification_preferences(authorization:str|None=Header(default=None)):
    from .notification_service import get_preferences
    try:return get_preferences(_supabase_user_id_from_token(authorization))
    except RuntimeError as error:raise HTTPException(503,str(error))


@app.put('/api/v1/service/notification-preferences')
def service_save_notification_preferences(payload:dict,authorization:str|None=Header(default=None)):
    from .notification_service import save_preferences
    try:return save_preferences(_supabase_user_id_from_token(authorization),payload)
    except RuntimeError as error:raise HTTPException(503,str(error))


@app.get('/api/v1/service/admin/automation-health')
def service_automation_health(authorization:str|None=Header(default=None)):
    from .supabase_store import _admin_client,is_admin_user
    user_id=_supabase_user_id_from_token(authorization)
    if not is_admin_user(user_id):raise HTTPException(403,'System administrator access is required.')
    sb=_admin_client()
    try:
        queued=sb.table('email_delivery_jobs').select('id',count='exact').in_('status',['queued','retrying']).execute().count or 0
        failed=sb.table('email_delivery_jobs').select('id',count='exact').eq('status','failed').execute().count or 0
        latest=sb.table('email_delivery_jobs').select('created_at,updated_at,status,last_error').order('updated_at',desc=True).limit(1).execute().data or []
        return {'emailWorkerEnabled':os.environ.get('VTAB_EMAIL_WORKER_ENABLED','1')!='0','refreshWorkerEnabled':os.environ.get('VTAB_REFRESH_WORKER_ENABLED','1')!='0','queuedEmails':queued,'failedEmails':failed,'latestEmailJob':latest[0] if latest else None}
    except Exception as error:raise HTTPException(503,'Apply migration 017_notification_email_foundation.sql. '+str(error))


@app.post('/api/v1/service/admin/email-provider/send-test')
def service_send_test_email(payload:dict,authorization:str|None=Header(default=None)):
    from .supabase_store import is_admin_user,_admin_client
    from .notification_service import enqueue_email
    user_id=_supabase_user_id_from_token(authorization)
    if not is_admin_user(user_id):raise HTTPException(403,'System administrator access is required.')
    recipient=str(payload.get('recipient') or '').strip()
    if not recipient:
        rows=_admin_client().table('vtab_users').select('email').eq('id',user_id).limit(1).execute().data or []
        recipient=str(rows[0].get('email') or '') if rows else ''
    try:
        job=enqueue_email(user_id=user_id,recipient_email=recipient,subject='VTAB Services email delivery test',text_body='VTAB Services queued and processed this test through the configured email provider.',html_body='<h2>VTAB Services</h2><p>Email delivery is configured and the durable queue accepted this test.</p>',idempotency_key=f'admin-test:{user_id}:{uuid.uuid4()}',category='system')
        return {'ok':True,'queued':True,'jobId':job.get('id'),'message':'Test email queued. Provider acceptance will appear in delivery logs.'}
    except ValueError as error:raise HTTPException(400,str(error))
    except RuntimeError as error:raise HTTPException(503,str(error))


def _automation_error(error:Exception):
    if isinstance(error,PermissionError):raise HTTPException(403,str(error))
    if isinstance(error,ValueError):raise HTTPException(400,str(error))
    message=str(error)
    if 'does not exist' in message or 'schema cache' in message.lower():raise HTTPException(503,'Apply Supabase migration 018_subscriptions_and_alerts.sql. '+message)
    raise HTTPException(500,message)


@app.get('/api/v1/service/subscriptions')
def service_list_subscriptions(report_id:str|None=None,authorization:str|None=Header(default=None)):
    from .automation_service import list_subscriptions
    try:return list_subscriptions(_supabase_user_id_from_token(authorization),report_id=report_id)
    except HTTPException:raise
    except Exception as error:_automation_error(error)


@app.post('/api/v1/service/subscriptions')
def service_create_subscription(payload:dict,authorization:str|None=Header(default=None)):
    from .automation_service import save_subscription
    try:
        report_id=str(payload.get('report_id') or '')
        if report_id:_enforce_report_ui_permission(authorization,report_id,'can_subscribe')
        return save_subscription(payload,_supabase_user_id_from_token(authorization))
    except HTTPException:raise
    except Exception as error:_automation_error(error)


@app.put('/api/v1/service/subscriptions/{subscription_id}')
def service_update_subscription(subscription_id:str,payload:dict,authorization:str|None=Header(default=None)):
    from .automation_service import save_subscription
    try:return save_subscription(payload,_supabase_user_id_from_token(authorization),subscription_id)
    except Exception as error:_automation_error(error)


@app.delete('/api/v1/service/subscriptions/{subscription_id}')
def service_delete_subscription(subscription_id:str,authorization:str|None=Header(default=None)):
    from .automation_service import delete_subscription
    try:return delete_subscription(subscription_id,_supabase_user_id_from_token(authorization))
    except Exception as error:_automation_error(error)


@app.post('/api/v1/service/subscriptions/{subscription_id}/status')
def service_subscription_status(subscription_id:str,payload:dict,authorization:str|None=Header(default=None)):
    from .automation_service import set_subscription_status
    try:return set_subscription_status(subscription_id,str(payload.get('status') or ''),_supabase_user_id_from_token(authorization))
    except Exception as error:_automation_error(error)


@app.post('/api/v1/service/subscriptions/{subscription_id}/test')
def service_test_subscription(subscription_id:str,authorization:str|None=Header(default=None)):
    from .automation_service import test_subscription
    try:return test_subscription(subscription_id,_supabase_user_id_from_token(authorization))
    except Exception as error:_automation_error(error)


@app.get('/api/v1/service/subscriptions/{subscription_id}/executions')
def service_subscription_executions(subscription_id:str,authorization:str|None=Header(default=None)):
    from .automation_service import _managed_row
    from .supabase_store import _admin_client
    try:
        user_id=_supabase_user_id_from_token(authorization);sb=_admin_client();_managed_row(sb,'report_subscriptions',subscription_id,user_id)
        return sb.table('subscription_executions').select('*').eq('subscription_id',subscription_id).order('created_at',desc=True).limit(100).execute().data or []
    except Exception as error:_automation_error(error)


@app.get('/api/v1/service/reports/{report_id}/workspace-members')
def service_get_report_workspace_members(report_id:str,authorization:str|None=Header(default=None)):
    from .supabase_store import _admin_client
    from .notification_service import get_workspace_member_users
    try:
        sb = _admin_client()
        rep = sb.table("published_reports").select("workspace_id").eq("id", report_id).limit(1).execute().data or []
        if not rep or not rep[0].get("workspace_id"):
            return {"workspace_id": None, "members": []}
        ws_id = rep[0]["workspace_id"]
        members = get_workspace_member_users(ws_id)
        return {"workspace_id": ws_id, "members": members}
    except Exception as error:_automation_error(error)


@app.get('/api/v1/service/workspaces/{workspace_id}/notification-policy')
def service_get_workspace_notification_policy(workspace_id: str):
    from .notification_service import get_workspace_notification_policy, get_workspace_owner_info
    from .supabase_store import _admin_client
    try:
        sb = _admin_client()
        ws_row = sb.table("workspaces").select("id, name").eq("id", workspace_id).limit(1).execute().data or []
        ws_name = ws_row[0].get("name") if ws_row else "Workspace"
        policy = get_workspace_notification_policy(workspace_id)
        owner = get_workspace_owner_info(workspace_id)
        return {
            "workspace_id": workspace_id,
            "workspace_name": ws_name,
            "owner": owner,
            "policy": policy
        }
    except Exception as error:
        raise HTTPException(500, str(error))


@app.put('/api/v1/service/workspaces/{workspace_id}/notification-policy')
@app.patch('/api/v1/service/workspaces/{workspace_id}/notification-policy')
def service_update_workspace_notification_policy(workspace_id: str, payload: dict):
    from .notification_service import save_workspace_notification_policy, get_workspace_owner_info
    from .supabase_store import _admin_client
    try:
        updated = save_workspace_notification_policy(workspace_id, payload)
        sb = _admin_client()
        ws_row = sb.table("workspaces").select("id, name").eq("id", workspace_id).limit(1).execute().data or []
        ws_name = ws_row[0].get("name") if ws_row else "Workspace"
        owner = get_workspace_owner_info(workspace_id)
        return {
            "ok": True,
            "workspace_id": workspace_id,
            "workspace_name": ws_name,
            "owner": owner,
            "policy": updated
        }
    except Exception as error:
        raise HTTPException(500, str(error))



@app.get('/api/v1/service/alerts')
def service_list_alerts(report_id:str|None=None,authorization:str|None=Header(default=None)):
    from .automation_service import list_alerts
    try:return list_alerts(_supabase_user_id_from_token(authorization),report_id=report_id)
    except Exception as error:_automation_error(error)


@app.post('/api/v1/service/alerts')
def service_create_alert(payload:dict,authorization:str|None=Header(default=None)):
    from .automation_service import save_alert
    try:
        report_id=str(payload.get('report_id') or '')
        if report_id:_enforce_report_ui_permission(authorization,report_id,'can_alert')
        return save_alert(payload,_supabase_user_id_from_token(authorization))
    except HTTPException:raise
    except Exception as error:_automation_error(error)


@app.put('/api/v1/service/alerts/{alert_id}')
def service_update_alert(alert_id:str,payload:dict,authorization:str|None=Header(default=None)):
    from .automation_service import save_alert
    try:return save_alert(payload,_supabase_user_id_from_token(authorization),alert_id)
    except Exception as error:_automation_error(error)


@app.delete('/api/v1/service/alerts/{alert_id}')
def service_delete_alert(alert_id:str,authorization:str|None=Header(default=None)):
    from .automation_service import delete_alert
    try:return delete_alert(alert_id,_supabase_user_id_from_token(authorization))
    except Exception as error:_automation_error(error)


@app.post('/api/v1/service/alerts/{alert_id}/status')
def service_alert_status(alert_id:str,payload:dict,authorization:str|None=Header(default=None)):
    from .automation_service import set_alert_status
    try:return set_alert_status(alert_id,str(payload.get('status') or ''),_supabase_user_id_from_token(authorization))
    except Exception as error:_automation_error(error)


@app.post('/api/v1/service/alerts/{alert_id}/test')
def service_test_alert(alert_id:str,authorization:str|None=Header(default=None)):
    from .automation_service import _managed_row,evaluate_alert
    from .supabase_store import _admin_client
    try:
        user_id=_supabase_user_id_from_token(authorization);rule=_managed_row(_admin_client(),'alert_rules',alert_id,user_id)
        return evaluate_alert(rule,'test')
    except Exception as error:_automation_error(error)


@app.get('/api/v1/service/alerts/{alert_id}/history')
def service_alert_history(alert_id:str,authorization:str|None=Header(default=None)):
    from .automation_service import alert_history
    try:return alert_history(alert_id,_supabase_user_id_from_token(authorization))
    except Exception as error:_automation_error(error)


@app.get('/api/v1/service/support-config')
def service_get_support_config():
    default_admin = os.environ.get("ADMIN_EMAIL") or "harishkadhi18022001@gmail.com"
    return {
        "admin_email": default_admin,
        "services": [
            "Reporting Services",
            "Data Refresh / Bridge",
            "Unified Data Models",
            "Workspaces & Access",
            "PDF / Export",
            "General"
        ],
        "severities": ["Low", "Medium", "High", "Critical"]
    }


def _map_ticket_to_support_request(row: dict) -> dict:
    return {
        'id': str(row.get('id') or ''),
        'request_number': f"#{row.get('ticket_number')}" if row.get('ticket_number') is not None else str(row.get('id') or ''),
        'issue_title': row.get('title') or '',
        'description': row.get('description') or '',
        'service': row.get('source') or row.get('category') or 'Reporting Services',
        'severity': str(row.get('severity') or 'medium').capitalize(),
        'status': row.get('status') or 'NEW',
        'owner_email': row.get('reporter_email') or '',
        'owner_id': row.get('reporter_user_id'),
        'workspace_id': row.get('workspace_id'),
        'workspace_name': row.get('workspace_id') or 'Workspace',
        'created_at': row.get('created_at') or '',
        'updated_at': row.get('updated_at') or '',
    }


def _sb_tickets_client():
    if not (os.environ.get('VITE_SUPABASE_URL') and os.environ.get('SUPABASE_SERVICE_ROLE_KEY')):
        return None
    from .supabase_store import _admin_client
    return _admin_client()


def _sb_create_ticket(req_data: dict) -> dict | None:
    sb = _sb_tickets_client()
    if not sb:
        return None
    try:
        max_row = sb.table('tickets').select('ticket_number').order('ticket_number', desc=True).limit(1).execute().data or []
        next_num = (int(max_row[0]['ticket_number']) + 1) if max_row and max_row[0].get('ticket_number') else 1001
        if next_num <= 1000:
            next_num = 1001
        sev = str(req_data.get('severity') or 'medium').strip().lower()
        if sev not in ('low', 'medium', 'high', 'critical'):
            sev = 'medium'
        now_iso = datetime.now(timezone.utc).isoformat()
        row = {
            'id': str(uuid.uuid4()),
            'ticket_number': next_num,
            'title': str(req_data.get('issue_title') or '').strip()[:255],
            'description': str(req_data.get('description') or '').strip(),
            'category': 'bug',
            'severity': sev,
            'status': 'NEW',
            'source': 'services',
            'app_version': PRODUCT_VERSION,
            'os_info': {},
            'workspace_id': req_data.get('workspace_id') or req_data.get('workspace_name'),
            'reporter_user_id': str(req_data.get('owner_id') or req_data.get('owner_email') or 'services-user@vtab.local'),
            'reporter_email': str(req_data.get('owner_email') or 'services-user@vtab.local').strip().lower(),
            'created_at': now_iso,
            'updated_at': now_iso,
        }
        inserted = sb.table('tickets').insert(row).execute().data or [row]
        created_row = inserted[0]
        try:
            sb.table('ticket_timeline').insert({
                'id': str(uuid.uuid4()),
                'ticket_id': created_row['id'],
                'actor_id': row['reporter_user_id'],
                'actor_role': 'user',
                'event_type': 'created',
                'old_status': None,
                'new_status': 'NEW',
                'notes': 'Ticket submitted from Reporting Services',
                'created_at': now_iso,
            }).execute()
        except Exception:
            pass
        return _map_ticket_to_support_request(created_row)
    except Exception:
        return None


def _sb_list_tickets(owner_email: str | None = None, status_filter: str | None = None) -> list[dict] | None:
    sb = _sb_tickets_client()
    if not sb:
        return None
    try:
        query = sb.table('tickets').select('*').order('updated_at', desc=True)
        if owner_email:
            query = query.ilike('reporter_email', owner_email.strip())
        rows = query.execute().data or []
        mapped = [_map_ticket_to_support_request(r) for r in rows]
        if status_filter:
            sf = status_filter.strip().lower()
            if sf == 'open':
                mapped = [r for r in mapped if str(r.get('status') or '').lower() not in ('closed', 'resolved')]
            elif sf == 'closed':
                mapped = [r for r in mapped if str(r.get('status') or '').lower() in ('closed', 'resolved')]
            else:
                mapped = [r for r in mapped if str(r.get('status') or '').lower() == sf]
        return mapped
    except Exception:
        return None


@app.post('/api/v1/service/support-requests')
def service_create_support_request(payload: dict, authorization: str | None = Header(default=None)):
    title = str(payload.get('issue_title') or '').strip()
    desc = str(payload.get('description') or '').strip()
    if not title:
        raise HTTPException(400, "Issue title / brief description is required.")
    if not desc:
        raise HTTPException(400, "Problem description is required.")

    user_email = ""
    user_id = None
    try:
        user_id = _supabase_user_id_from_token(authorization)
    except Exception:
        pass
    if user_id:
        try:
            from .supabase_store import _admin_client
            sb = _admin_client()
            u_row = sb.table("vtab_users").select("email").eq("id", user_id).limit(1).execute().data or []
            if u_row:
                user_email = u_row[0].get("email") or ""
        except Exception:
            pass
    if not user_email:
        user_email = str(payload.get('owner_email') or '').strip() or "user@vtab.local"

    default_admin = os.environ.get("ADMIN_EMAIL") or "harishkadhi18022001@gmail.com"
    admin_recipient = str(payload.get('admin_email') or default_admin).strip()

    req_data = {
        'issue_title': title,
        'description': desc,
        'service': payload.get('service') or 'Reporting Services',
        'severity': payload.get('severity') or 'Medium',
        'status': 'Open',
        'owner_email': user_email,
        'owner_id': user_id,
        'workspace_id': payload.get('workspace_id'),
        'workspace_name': payload.get('workspace_name'),
        'report_id': payload.get('report_id'),
        'report_name': payload.get('report_name'),
        'admin_email': admin_recipient,
    }

    created = _sb_create_ticket(req_data) or store.create_support_request(req_data)

    try:
        from .notification_service import enqueue_email
        subject = f"[Support Request {created['request_number']}] {created['issue_title']}"
        body_text = f"""New Support Request Submitted:
Request ID: {created['request_number']}
Title: {created['issue_title']}
Service: {created['service']}
Severity: {created['severity']}
Submitted By: {created['owner_email']}
Workspace: {created.get('workspace_name') or 'N/A'}

Description:
{created['description']}
"""
        body_html = f"""<div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 600px; color: #1e293b;">
<h2 style="color: #0f6cbd; margin-top: 0;">New Support Request: {created['issue_title']}</h2>
<table style="width: 100%; border-collapse: collapse; margin-bottom: 20px;">
  <tr><td style="padding: 6px 0; color: #64748b; width: 140px;"><b>Request ID:</b></td><td><b>{created['request_number']}</b></td></tr>
  <tr><td style="padding: 6px 0; color: #64748b;"><b>Submitted By:</b></td><td>{created['owner_email']}</td></tr>
  <tr><td style="padding: 6px 0; color: #64748b;"><b>Service:</b></td><td>{created['service']}</td></tr>
  <tr><td style="padding: 6px 0; color: #64748b;"><b>Severity:</b></td><td><span style="display:inline-block; padding: 2px 8px; border-radius: 4px; background: #fef3c7; color: #92400e; font-weight: 600;">{created['severity']}</span></td></tr>
  <tr><td style="padding: 6px 0; color: #64748b;"><b>Workspace:</b></td><td>{created.get('workspace_name') or 'N/A'}</td></tr>
  <tr><td style="padding: 6px 0; color: #64748b;"><b>Status:</b></td><td><span style="color: #16a34a; font-weight: 600;">Open</span></td></tr>
</table>
<div style="background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 14px; margin-top: 14px;">
  <h4 style="margin-top: 0; color: #334155;">Problem Description</h4>
  <p style="white-space: pre-wrap; margin-bottom: 0; line-height: 1.5;">{created['description']}</p>
</div>
<p style="color: #94a3b8; font-size: 12px; margin-top: 24px;">Sent automatically by VTAB Reporting Studio Help & Support System.</p>
</div>"""
        enqueue_email(
            user_id=user_id,
            recipient_email=admin_recipient,
            subject=subject,
            text_body=body_text,
            html_body=body_html,
            idempotency_key=f"support_request:{created['id']}",
            category="support",
            workspace_id=created.get('workspace_id')
        )
    except Exception as e:
        print(f"Warning: Failed to enqueue support email: {e}")

    try:
        store.log('support.create', {'request_number': created['request_number'], 'title': created['issue_title'], 'owner': user_email})
    except Exception:
        pass

    return {'ok': True, 'request': created}


@app.get('/api/v1/service/support-requests')
def service_list_support_requests(tab: str = 'my', status: str | None = None, user_email: str | None = None, authorization: str | None = Header(default=None)):
    email = user_email
    if not email:
        try:
            user_id = _supabase_user_id_from_token(authorization)
            from .supabase_store import _admin_client
            sb = _admin_client()
            u_row = sb.table("vtab_users").select("email").eq("id", user_id).limit(1).execute().data or []
            if u_row:
                email = u_row[0].get("email")
        except Exception:
            pass

    owner_filter = email if (tab == 'my' and email) else None
    status_filter = status or ('open' if tab == 'open' else ('closed' if tab == 'closed' else None))

    sb_requests = _sb_list_tickets(owner_email=owner_filter, status_filter=status_filter)
    requests = sb_requests if sb_requests is not None else store.list_support_requests(owner_email=owner_filter, status=status_filter)
    return {'requests': requests, 'total': len(requests)}


@app.get('/api/v1/service/support-requests/{request_id}')
def service_get_support_request(request_id: str):
    sb = _sb_tickets_client()
    if sb:
        try:
            rows = sb.table('tickets').select('*').eq('id', request_id).limit(1).execute().data or []
            if rows:
                return {'request': _map_ticket_to_support_request(rows[0])}
        except Exception:
            pass
    item = store.get_support_request(request_id)
    if not item:
        raise HTTPException(404, "Support request not found.")
    return {'request': item}


@app.patch('/api/v1/service/support-requests/{request_id}')
@app.put('/api/v1/service/support-requests/{request_id}')
def service_update_support_request(request_id: str, payload: dict):
    status = str(payload.get('status') or '').strip()
    if not status:
        raise HTTPException(400, "Status is required.")
    notes = str(payload.get('admin_notes') or payload.get('notes') or '').strip()
    updated = store.update_support_request_status(request_id, status, notes)
    if not updated:
        raise HTTPException(404, "Support request not found.")
    store.log('support.request.status_updated', {
        'id': updated['id'],
        'request_number': updated['request_number'],
        'new_status': updated['status'],
        'notes': notes
    })
    return {'ok': True, 'request': updated}



@app.get('/api/v1/admin/users')
def admin_users(): return store.list_users()

@app.post('/api/v1/admin/users')
def admin_save_user(payload:dict):
    try:
        item=store.save_user(payload);store.log('admin.user.save',{'id':item['id'],'email':item['email'],'role':item.get('role')});return item
    except Exception as e: raise HTTPException(400,str(e))

@app.delete('/api/v1/admin/users/{user_id}')
def admin_delete_user(user_id:str):
    store.delete_user(user_id);store.log('admin.user.delete',{'id':user_id});return {'ok':True}

@app.get('/api/v1/admin/connections')
def admin_connections(): return store.list_connections()

@app.post('/api/v1/admin/connections')
def admin_save_connection(payload:dict):
    try:
        item=store.save_connection(payload);store.log('admin.connection.save',{'id':item['id'],'name':item['name'],'type':item['type']})
        return {**item,'config':mask_sensitive_config(item.get('config') or {})}
    except Exception as e: raise HTTPException(400,str(e))

@app.delete('/api/v1/admin/connections/{connection_id}')
def admin_delete_connection(connection_id:str):
    store.delete_connection(connection_id);store.log('admin.connection.delete',{'id':connection_id});return {'ok':True}

@app.post('/api/v1/admin/connections/{connection_id}/test')
def admin_test_connection(connection_id:str):
    item=store.get_connection(connection_id)
    if not item: raise HTTPException(404,'Connection not found')
    try:return test_connection({'type':item['type'],'config':item.get('config',{})})
    except Exception as e:raise HTTPException(400,str(e))

@app.get('/api/v1/admin/settings')
def admin_settings():
    cfg=store.get_setting('workspace_email',{}) or {};cfg=dict(cfg)
    if cfg.get('smtpPassword'):cfg['smtpPassword']='********'
    return cfg

@app.post('/api/v1/admin/settings')
def admin_save_settings(payload:dict):
    current=store.get_setting('workspace_email',{}) or {};payload=dict(payload)
    if payload.get('smtpPassword')=='********':payload['smtpPassword']=current.get('smtpPassword','')
    store.set_setting('workspace_email',payload);store.log('admin.settings.save',{'workspaceBaseUrl':payload.get('workspaceBaseUrl'),'smtpHost':payload.get('smtpHost')});return {'ok':True}

@app.get('/api/v1/published/{report_id}/export/{fmt}')
def export_published(report_id:str,fmt:str,authorization:str|None=Header(default=None)):
    _enforce_report_ui_permission(authorization, report_id, 'can_pdf' if fmt.lower()=='pdf' else 'can_ppt')
    _enforce_viewer_block(authorization, report_id)
    item=store.get_published(report_id)
    project=(item or {}).get('project') or _get_cloud_project(report_id)
    if not project:raise HTTPException(404,'Published report not found')
    report_name=(item or {}).get('name') or (project.get('report') or {}).get('name') or project.get('name') or 'VTAB Report'
    safe=''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in report_name).strip('_') or 'VTAB_Report'
    stamp=datetime.now().astimezone().strftime('%Y-%m-%d_%H-%M-%S')
    if fmt.lower()=='pdf':
        data=report_pdf(project);return Response(data,media_type='application/pdf',headers={'Content-Disposition':f'attachment; filename="{safe}_{stamp}.pdf"'})
    if fmt.lower() in ('ppt','pptx'):
        data=report_pptx(project);return Response(data,media_type='application/vnd.openxmlformats-officedocument.presentationml.presentation',headers={'Content-Disposition':f'attachment; filename="{safe}_{stamp}.pptx"'})
    raise HTTPException(400,'Supported export formats are PDF and PPTX.')


@app.post('/api/v1/published/{report_id}/export-rendered/{fmt}')
def export_published_rendered(report_id:str,fmt:str,payload:dict,authorization:str|None=Header(default=None)):
    """Export the browser-rendered dashboard so every report page and chart is retained."""
    if not (isinstance(payload, dict) and payload.get("isPaginated")):
        _enforce_report_ui_permission(authorization, report_id, 'can_pdf' if fmt.lower()=='pdf' else 'can_ppt')
        _enforce_viewer_block(authorization, report_id)
    item=store.get_published(report_id)
    project=(item or {}).get('project') or _get_cloud_project(report_id) or (payload.get('project') if isinstance(payload,dict) else None)
    if not isinstance(project,dict) or not project:
        report_name=(item or {}).get('name') or ((payload.get('project') or {}).get('name') if isinstance(payload,dict) else None) or 'VTAB Report'
        project={'name':report_name,'report':{'name':report_name}}
    pages=payload.get('pages') if isinstance(payload,dict) else None
    if not isinstance(pages,list) or not pages:raise HTTPException(400,'At least one rendered report page is required.')
    if len(pages)>50:raise HTTPException(400,'A maximum of 50 report pages can be exported at once.')
    total_size=0
    for page in pages:
        if not isinstance(page,dict):raise HTTPException(400,'Invalid rendered report page.')
        image=page.get('image')
        if not isinstance(image,str) or not image.startswith(('data:image/png;base64,','data:image/jpeg;base64,','data:image/jpg;base64,','data:image/webp;base64,')):
            raise HTTPException(400,'Rendered report pages must use valid base64 images (PNG, JPEG, WebP).')
        total_size+=len(image)
    if total_size>100*1024*1024:raise HTTPException(413,'The rendered report export is larger than 100 MB.')
    requested_filename=payload.get('filename') if isinstance(payload,dict) and payload.get('filename') else None
    report_name=(item or {}).get('name') or (project.get('report') or {}).get('name') or project.get('name') or 'VTAB Report'
    safe=''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in report_name).strip('_') or 'VTAB_Report'
    stamp=datetime.now().astimezone().strftime('%Y-%m-%d_%H-%M-%S')
    ext='pdf' if fmt.lower()=='pdf' else 'pptx'
    out_filename=requested_filename or f"{safe}_{stamp}.{ext}"
    try:
        if fmt.lower()=='pdf':
            data=report_pdf(project,pages);return Response(data,media_type='application/pdf',headers={'Content-Disposition':f'attachment; filename="{out_filename}"'})
        if fmt.lower() in ('ppt','pptx'):
            data=report_pptx(project,pages);return Response(data,media_type='application/vnd.openxmlformats-officedocument.presentationml.presentation',headers={'Content-Disposition':f'attachment; filename="{out_filename}"'})
    except ValueError as error:raise HTTPException(400,str(error))
    except RuntimeError as error:raise HTTPException(503,str(error))
    raise HTTPException(400,'Supported export formats are PDF and PPTX.')


@app.post('/api/v1/published/{report_id}/paginated/pdf')
def export_published_paginated(report_id:str,payload:PaginatedPdfReq,authorization:str|None=Header(default=None)):
    _enforce_report_ui_permission(authorization, report_id, 'can_pdf')
    _enforce_viewer_block(authorization, report_id)
    from .rls_runtime import resolve_published_rls
    item=store.get_published(report_id)
    p = item['project'] if item else _get_cloud_project(report_id)
    if not p:raise HTTPException(404,'Published report not found')
    try:
        token=_service_access_token(authorization)
        resolved=resolve_published_rls(report_id,p,token)
        p = hydrate_snapshot_sources(p, token, skip_auth_check=True)
        data,filename,_count=render_paginated_pdf(p,payload.definitionId,filter_context=payload.filters,parameters=payload.parameters,rls_rules=resolved['rules'],requested_filename=payload.filename)
        return Response(data,media_type='application/pdf',headers={'Content-Disposition':f'attachment; filename="{filename}"'})
    except PaginatedReportError as error:raise HTTPException(400,str(error))


@app.post('/api/v1/published/paginated/pdf-snapshot')
def export_published_paginated_snapshot(payload:PaginatedPdfReq,authorization:str|None=Header(default=None)):
    from .rls_runtime import resolve_published_rls
    token=_service_access_token(authorization)
    if not payload.project:raise HTTPException(400,'Published project snapshot is required.')
    try:
        report_id=str((payload.project.get('report') or {}).get('id') or payload.project.get('id') or '')
        resolved=resolve_published_rls(report_id,payload.project,token)
        hydrated=hydrate_snapshot_sources(payload.project,token,skip_auth_check=True)
        data,filename,_count=render_paginated_pdf(hydrated,payload.definitionId,filter_context=payload.filters,parameters=payload.parameters,rls_rules=resolved['rules'],requested_filename=payload.filename)
        return Response(data,media_type='application/pdf',headers={'Content-Disposition':f'attachment; filename="{filename}"'})
    except PermissionError as error:raise HTTPException(403,str(error))
    except (PaginatedReportError,ServiceValidationError) as error:raise HTTPException(400,str(error))
    except Exception as error:raise HTTPException(502,str(error))

@app.post('/api/v1/published/{report_id}/share-email')
def share_published_email(report_id:str,payload:dict,authorization:str|None=Header(default=None)):
    _enforce_report_ui_permission(authorization, report_id, 'can_share')
    _workspace_user(authorization);item=store.get_published(report_id)
    p = item['project'] if item else _get_cloud_project(report_id)
    if not p:raise HTTPException(404,'Published report not found')
    p = hydrate_snapshot_sources(p, _service_access_token(authorization), skip_auth_check=True)
    report_name = item['name'] if item else p.get('report', {}).get('name', 'VTAB Report')
    recipients=payload.get('to') or []
    if isinstance(recipients,str):recipients=[x.strip() for x in recipients.split(',') if x.strip()]
    if not recipients:raise HTTPException(400,'At least one recipient email is required.')
    cfg=store.get_setting('workspace_email',{}) or {};base=(cfg.get('workspaceBaseUrl') or '').rstrip('/')
    report_url=(base+f'/?viewer={report_id}') if base else payload.get('reportUrl')
    attachment=None;attachment_name=None;attachment_type=None;fmt=(payload.get('attach') or '').lower()
    if fmt=='pdf':
        _enforce_report_ui_permission(authorization, report_id, 'can_pdf')
        attachment=report_pdf(p);attachment_name=(report_name+'.pdf');attachment_type='pdf'
    elif fmt in ('ppt','pptx'):
        _enforce_report_ui_permission(authorization, report_id, 'can_ppt')
        attachment=report_pptx(p);attachment_name=(report_name+'.pptx');attachment_type='pptx'
    smtp={'host':cfg.get('smtpHost'),'port':cfg.get('smtpPort'),'username':cfg.get('smtpUsername'),'password':cfg.get('smtpPassword'),'fromEmail':cfg.get('smtpFrom'),'ssl':cfg.get('smtpSsl',False),'startTls':cfg.get('smtpStartTls',True)}
    try:
        result=send_report_email(smtp_cfg=smtp,to=recipients,subject=payload.get('subject') or ('VTAB Report: '+report_name),body=payload.get('message') or 'A VTAB Workspace report has been shared with you.',report_url=report_url,attachment_name=attachment_name,attachment=attachment,attachment_type=attachment_type)
        store.log('report.share.email',{'id':report_id,'to':recipients,'attach':fmt});return result
    except Exception as e:raise HTTPException(400,str(e))

@app.get('/api/v1/published/{report_id}/download-vtrx')
def download_published_vtrx(report_id:str,authorization:str|None=Header(default=None)):
    """Download an editable, checksum-validated native VTAB project."""
    _enforce_report_ui_permission(authorization, report_id, 'can_download')
    _enforce_viewer_block(authorization, report_id)
    token=_service_access_token(authorization)
    item=store.get_published(report_id)
    project_snapshot=(item or {}).get('project') or _get_cloud_project(report_id)
    if not project_snapshot:raise HTTPException(404,'Published report not found')
    try:
        hydrated=hydrate_snapshot_sources(project_snapshot,token,skip_auth_check=True)
        portable=copy.deepcopy(project_snapshot)
        files=[];payloads=[]
        project_bytes=json.dumps(portable,ensure_ascii=False,indent=2).encode('utf-8')
        files.append({'path':'application/project.json','sha256':hashlib.sha256(project_bytes).hexdigest(),'bytes':len(project_bytes)})
        payloads.append(('application/project.json',project_bytes))
        tables=[]
        for semantic_name,table in ((hydrated.get('model') or {}).get('tables') or {}).items():
            if not isinstance(table,dict):continue
            physical=str(table.get('physical') or semantic_name)
            source_path=Path(str(table.get('sourceUrl') or ''))
            if not source_path.is_file():continue
            arc=f'data/{physical}.parquet';raw=source_path.read_bytes()
            payloads.append((arc,raw));files.append({'path':arc,'sha256':hashlib.sha256(raw).hexdigest(),'bytes':len(raw)})
            tables.append({'name':physical,'kind':'managed','rows':table.get('rows'),'bytes':len(raw),'file':arc})
        manifest={'schema':'vtab-portable-package','packageVersion':'1.0','productVersion':PRODUCT_VERSION,'format':'.vtrx','kind':'native-project','createdAtEpoch':int(time.time()),'project':{'id':portable.get('id'),'name':portable.get('name'),'reportName':(portable.get('report') or {}).get('name')},'tables':tables,'files':files,'security':{'credentialsIncluded':False,'checksums':'SHA-256','pathTraversalProtection':True}}
        stream=io.BytesIO()
        with zipfile.ZipFile(stream,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=6) as archive:
            archive.writestr('manifest.json',json.dumps(manifest,ensure_ascii=False,indent=2).encode('utf-8'))
            for name,raw in payloads:archive.writestr(name,raw)
        report_name=(portable.get('report') or {}).get('name') or portable.get('name') or 'VTAB_Report'
        safe=''.join(char if char.isalnum() or char in '-_' else '_' for char in report_name) or 'VTAB_Report'
        return Response(stream.getvalue(),media_type='application/vnd.vtab.vtrx',headers={'Content-Disposition':f'attachment; filename="{safe}.vtrx"'})
    except HTTPException:raise
    except Exception as error:raise HTTPException(502,f'Could not create the VTRX download: {error}')

@app.get('/api/v1/packages/formats')
def package_formats():
    return [
        {'extension':'.vtabapp','name':'Application Definition','contains':'UI + Model + ETL','data':False,'description':'Portable report/application definition without business data.'},
        {'extension':'.vtabpkg','name':'Complete Application','contains':'UI + Model + ETL + Data','data':True,'description':'Complete portable application including processed data.'},
        {'extension':'.vtabdata','name':'Data Package','contains':'Data only','data':True,'description':'Portable data tables without report UI/application definition.'},
    ]

@app.get('/api/v1/packages/export/{package_type}')
def package_export(package_type:str):
    ext={'app':'.vtabapp','complete':'.vtabpkg','data':'.vtabdata'}.get(package_type,package_type if package_type.startswith('.') else '')
    if ext not in FORMATS: raise HTTPException(400,'Choose app, complete, or data.')
    try:
        path,filename=export_package(project(),ext)
        return FileResponse(path,media_type='application/octet-stream',filename=filename)
    except Exception as e: raise HTTPException(400,str(e))

@app.post('/api/v1/packages/inspect')
async def package_inspect(file:UploadFile=File(...)):
    filename=Path(file.filename or '').name; ext=Path(filename).suffix.lower()
    if ext not in FORMATS: raise HTTPException(400,'Use .vtabapp, .vtabpkg or .vtabdata.')
    tmp=None
    try:
        with tempfile.NamedTemporaryFile(delete=False,suffix=ext) as f:
            tmp=Path(f.name)
            while chunk:=await file.read(8*1024*1024): f.write(chunk)
        return inspect_package(tmp,ext)
    except Exception as e: raise HTTPException(400,str(e))
    finally:
        if tmp and tmp.exists():
            try: tmp.unlink()
            except Exception: pass

@app.post('/api/v1/packages/import')
async def package_import(file:UploadFile=File(...)):
    filename=Path(file.filename or '').name; ext=Path(filename).suffix.lower()
    if ext not in FORMATS: raise HTTPException(400,'Use .vtabapp, .vtabpkg or .vtabdata.')
    max_bytes=int(os.environ.get('VTAB_MAX_PACKAGE_MB','10240'))*1024*1024; total=0; tmp=None
    try:
        with tempfile.NamedTemporaryFile(delete=False,suffix=ext) as f:
            tmp=Path(f.name)
            while True:
                chunk=await file.read(8*1024*1024)
                if not chunk: break
                total+=len(chunk)
                if total>max_bytes: raise HTTPException(413,'VTAB package exceeds VTAB_MAX_PACKAGE_MB.')
                f.write(chunk)
        result=import_package(tmp,store); clear_cache(); return result
    except HTTPException: raise
    except Exception as e: raise HTTPException(400,str(e))
    finally:
        if tmp and tmp.exists():
            try: tmp.unlink()
            except Exception: pass

@app.get('/api/v1/connectors')
def connectors():return SOURCE_CATALOG

def _safe_source_config(config:dict|None)->dict:
    return strip_sensitive_config(config)

def _record_project_source(table:str,source_type:str,name:str,config:dict|None=None,query:str|None=None)->dict:
    """Keep non-secret source lineage beside the imported managed snapshot."""
    p=project();sources=p.setdefault('dataSources',[])
    source_id='source-'+str(uuid.uuid5(uuid.NAMESPACE_URL,f'{source_type}:{table}'))
    entry={'id':source_id,'name':name or table,'type':source_type,'physicalTable':table,'configuration':_safe_source_config(config)}
    if query:entry['query']=query
    sources[:]=[item for item in sources if item.get('physicalTable')!=table]
    sources.append(entry);store.save_project(p);return entry

@app.post('/api/v1/connections/test')
def conn_test(payload:dict):
    try:return test_connection(payload)
    except Exception as e:raise HTTPException(400,str(e))
@app.post('/api/v1/files/import')
async def upload_data(file:UploadFile=File(...),sheet:str|None=Form(default=None),name:str|None=Form(default=None)):
    filename=Path(name or file.filename or 'upload.csv').name
    suffix=Path(file.filename or 'upload.csv').suffix.lower() or '.csv'
    allowed={'.csv','.tsv','.txt','.xlsx','.xls','.json','.jsonl','.parquet','.xml'}
    if suffix not in allowed:raise HTTPException(400,'Unsupported file type.')
    max_bytes=int(os.environ.get('VTAB_MAX_UPLOAD_MB','2048'))*1024*1024
    tmp_path=None;total=0
    try:
        with tempfile.NamedTemporaryFile(delete=False,suffix=suffix) as tmp:
            tmp_path=Path(tmp.name)
            while True:
                chunk=await file.read(8*1024*1024)
                if not chunk:break
                total+=len(chunk)
                if total>max_bytes:raise HTTPException(413,f'Upload exceeds VTAB_MAX_UPLOAD_MB ({max_bytes//1024//1024} MB).')
                tmp.write(chunk)
        result=import_file_path(filename,tmp_path,sheet,total)
        _record_project_source(result['table'],'managed_file',filename,{'fileName':filename,'sheet':sheet})
        store.log('file.import',{'filename':filename,'table':result['table'],'rows':result['rows'],'sourceBytes':total,'storage':result.get('storage'),'sourceType':result.get('sourceType','file')})
        clear_cache()
        return result
    except Exception as e:
        raise HTTPException(400,str(e))
    finally:
        if tmp_path and tmp_path.exists():
            try:tmp_path.unlink()
            except Exception:pass

@app.post('/api/v1/files/excel/sheets')
async def excel_sheets(file:UploadFile=File(...)):
    filename=Path(file.filename or 'workbook.xlsx').name;suffix=Path(filename).suffix.lower()
    if suffix not in ('.xlsx','.xls'):raise HTTPException(400,'Choose an XLSX or XLS workbook.')
    tmp_path=None
    try:
        with tempfile.NamedTemporaryFile(delete=False,suffix=suffix) as tmp:
            tmp_path=Path(tmp.name)
            while True:
                chunk=await file.read(4*1024*1024)
                if not chunk:break
                tmp.write(chunk)
        return {'filename':filename,'sheets':workbook_sheets(tmp_path)}
    except Exception as e:raise HTTPException(400,str(e))
    finally:
        if tmp_path and tmp_path.exists():
            try:tmp_path.unlink()
            except Exception:pass


@app.post('/api/v1/files/append-tables')
def append_imported_tables(req:AppendTablesReq):
    """Append already-imported local tables into one managed table.

    Folder import uses this endpoint after streaming each file through the normal
    columnar importer. `strict` requires identical column order/names. `by_name`
    uses DuckDB UNION ALL BY NAME so compatible folder drops can tolerate
    reordered columns or missing optional columns (missing values become NULL).
    """
    try:
        tables=[t for t in req.tables if t]
        if len(tables)<1:
            raise ValueError('Select at least one imported file/table to build the combined table.')
        metas={m['name']:m for m in demo_metadata()}
        missing=[t for t in tables if t not in metas]
        if missing: raise ValueError('Imported table(s) not found: '+', '.join(missing))
        schemas={t:table_columns(t) for t in tables}
        types={t:table_types(t) for t in tables}
        base_cols=schemas[tables[0]]
        incompat=[]
        if req.schemaMode=='strict':
            incompat=[t for t in tables[1:] if schemas[t]!=base_cols]
            if incompat:
                raise ValueError('Strict append requires identical columns and order. Incompatible: '+', '.join(incompat))
        target=safe_table_name(req.name or 'Folder_Append')
        # Never overwrite one of the staging/source tables.
        if target in tables: target=safe_table_name((req.name or 'Folder_Append')+'_Combined')
        def q(n:str): return '"'+n.replace('"','""')+'"'
        union_cols=[]
        for t in tables:
            for c in schemas[t]:
                if c not in union_cols: union_cols.append(c)
        append_cols=base_cols if req.schemaMode=='strict' else union_cols
        cast_text_cols=set()
        for c in append_cols:
            seen={str(types[t].get(c,'')).upper() for t in tables if c in types[t]}
            seen={x for x in seen if x}
            if len(seen)>1:cast_text_cols.add(c)
        selects=[]
        for t in tables:
            present=set(schemas[t]);parts=[]
            for c in append_cols:
                qc=q(c)
                if c in present:
                    parts.append(f'CAST({qc} AS VARCHAR) AS {qc}' if c in cast_text_cols else qc)
                else:
                    parts.append(f'CAST(NULL AS VARCHAR) AS {qc}' if c in cast_text_cols else f'NULL AS {qc}')
            selects.append('SELECT '+', '.join(parts)+' FROM '+q(t))
        sql=' UNION ALL '.join(selects)
        rows,_=materialize_query(sql,[],target)
        warnings=[]
        if any(schemas[t]!=base_cols for t in tables[1:]):
            warnings.append('Schemas were aligned by column name; missing columns were filled with NULL.')
        if cast_text_cols:
            warnings.append('Columns with mixed inferred types were preserved as text: '+', '.join(sorted(cast_text_cols)))
        removed=[]
        if req.removeSources:
            for t in tables:
                try:
                    delete_managed_table(t);removed.append(t)
                except Exception as exc:
                    warnings.append(f'Could not remove staging table {t}: {exc}')
        store.log('file.folder.append',{'tables':tables,'target':target,'rows':rows,'schemaMode':req.schemaMode,'removedSources':removed})
        clear_cache()
        meta=next((m for m in demo_metadata() if m['name']==target),None)
        _record_project_source(target,'managed_file',req.name or 'Folder Append',{'sourceFiles':tables})
        return {'ok':True,'table':target,'rows':rows,'columns':append_cols,'sourceTables':tables,'removedSources':removed,'warnings':warnings,'metadata':meta}
    except Exception as e:
        raise HTTPException(400,str(e))

@app.post('/api/v1/cloud/sheets-list')
def cloud_sheets_list(req:SheetsListReq):
    try:
        sheets=list_google_sheets(req.url,req.accessToken)
        return {'ok':True,'sheets':sheets}
    except Exception as e:raise HTTPException(400,str(e))

@app.post('/api/v1/cloud/import')
def cloud_import(req:CloudImportReq):
    try:
        result=import_cloud(req.sourceType,req.url,req.name,req.accessToken,req.sheetRange,target_table=req.targetTable,options=req.options);_record_project_source(result['table'],req.sourceType,req.name or result['table'],{**(req.options or {}),'url':req.url,'sheetRange':req.sheetRange});store.log('cloud.import',{'sourceType':req.sourceType,'table':result['table'],'rows':result['rows'],'dataSourceType':result.get('sourceType','cloud')});return result
    except Exception as e:raise HTTPException(400,str(e))
@app.post('/api/v1/database/tables-list')
def database_tables_list(req:DatabaseTablesListReq):
    try:
        tables = list_database_tables(req.sourceType, req.config)
        return {'tables': tables}
    except Exception as e:raise HTTPException(400,str(e))

@app.post('/api/v1/database/import')
def database_import(req:DatabaseImportReq):
    try:
        result=import_database(req.sourceType,req.config,req.query,req.name,target_table=req.targetTable);_record_project_source(result['table'],req.sourceType,req.name or result['table'],req.config,req.query);store.log('database.import',{'sourceType':req.sourceType,'table':result['table'],'rows':result['rows']});clear_cache();return result
    except Exception as e:raise HTTPException(400,str(e))
def _authoring_data_user(authorization:str|None)->dict:
    """Guard for routes that use saved credentials or replace authoring data.

    The authoring middleware accepts any well-formed Supabase token, so hosted
    Services verifies the token and requires an administrator here.
    """
    user=_workspace_user(authorization)
    if user.get('id')!='supabase-cloud-user' or os.environ.get('VTAB_DESKTOP_MODE')=='1':return user
    from .supabase_store import is_admin_user
    try:verified=service_authenticate((authorization or '').replace('Bearer ','',1).strip())
    except Exception as exc:raise HTTPException(401,'Sign in to VTAB Services again.') from exc
    if not is_admin_user(str(verified.get('id') or '')):raise HTTPException(403,'Administrator role required.')
    return verified

_CLOUD_REFRESH_TYPES=WEB_SOURCE_TYPES|FILE_SOURCE_TYPES|{'google_sheets','rest','odata','graphql'}

def _data_source_entries(p:dict)->list[dict]:
    """Every imported physical table with the source that produced it."""
    entries={str(x.get('physicalTable')):dict(x) for x in p.get('dataSources') or [] if x.get('physicalTable')}
    for q in p.get('transform',{}).get('queries',[]) or []:
        table=str(q.get('source') or '')
        if table and table not in entries:
            entries[table]={'id':q.get('sourceId'),'name':q.get('sourceName') or table,'type':q.get('sourceType') or 'unknown','physicalTable':table,'configuration':q.get('sourceConfig') or {},'query':q.get('sourceQuery') or ''}
    return list(entries.values())

def _refresh_blocker(entry:dict)->str|None:
    kind=str(entry.get('type') or '').lower()
    if kind in ('managed_file','file','unknown',''):return 'Choose the file again to update this table.'
    if not entry.get('connectionId'):
        # A link-shared Google Sheet needs no stored credential.
        if kind=='google_sheets' and (entry.get('configuration') or {}).get('url'):return None
        return 'Reconnect this source and save its credentials.'
    if not store.get_connection(entry['connectionId']):return 'The saved connection was deleted. Reconnect this source.'
    if kind not in _CLOUD_REFRESH_TYPES and not entry.get('query'):return 'The source query was not recorded. Import this table again.'
    return None

def _data_status(tables:list[str]|None=None)->dict:
    p=project();catalog={m['name']:m for m in demo_metadata()};items=[]
    for entry in _data_source_entries(p):
        table=entry['physicalTable']
        if tables and table not in tables:continue
        meta=catalog.get(table) or {};blocker=_refresh_blocker(entry)
        items.append({'physicalTable':table,'name':entry.get('name') or table,'type':entry.get('type'),'connectionId':entry.get('connectionId'),
                      'semanticTables':[n for n,t in p.get('model',{}).get('tables',{}).items() if (t or {}).get('physical')==table],
                      'available':bool(meta),'rows':meta.get('rowCount'),'updatedAt':(meta.get('storage') or {}).get('updatedAt'),
                      'refreshable':blocker is None,'message':blocker})
    return {'ok':True,'sources':items,'refreshable':sum(x['refreshable'] for x in items),'total':len(items)}

def _required_columns(p:dict,table:str)->dict:
    """Source columns used directly by the model; ETL output is checked when it is rebuilt."""
    columns={}
    for definition in p.get('model',{}).get('tables',{}).values():
        if (definition or {}).get('physical')==table and isinstance(definition.get('columns'),dict):columns.update(definition['columns'])
    return {'columns':columns}

def _activate_staged(staged:list[tuple[str,str]],p:dict)->list[str]:
    """Validate every staged table, then swap them in and rebuild dependent ETL tables."""
    from .refresh_worker import validate_refresh_frame
    import pandas as pd
    for stage,target in staged:
        validate_refresh_frame(pd.DataFrame(columns=table_columns(stage)),target,_required_columns(p,target))
    for stage,target in staged:promote_staged_table(stage,target)
    warnings=[];changed={target for _,target in staged};physical={(t or {}).get('physical') for t in p.get('model',{}).get('tables',{}).values()}
    for q in p.get('transform',{}).get('queries',[]) or []:
        expected=re.sub(r'[^A-Za-z0-9_]+','_',str(q.get('name') or '')).strip('_')
        output=next((x for x in physical if x and x in ('ETL_'+expected[:70],'ETL_T_'+expected[:68])),None)
        if q.get('source') in changed and output:
            try:materialize(q['source'],q.get('steps') or [],q['name'])
            except Exception as exc:warnings.append(f"{q.get('name')}: the transformed table keeps its previous data. {exc}")
    clear_cache()
    return warnings

def _discard_staged(staged:list[tuple[str,str]]):
    for stage,_ in staged:
        try:delete_managed_table(stage)
        except Exception:pass

def _refresh_tables(tables:list[str]|None)->dict:
    p=project();entries=[e for e in _data_source_entries(p) if not tables or e['physicalTable'] in tables]
    missing=sorted(set(tables or [])-{e['physicalTable'] for e in entries})
    if missing:raise ValueError('No recorded source for: '+', '.join(missing))
    skipped=[{'physicalTable':e['physicalTable'],'message':_refresh_blocker(e)} for e in entries if _refresh_blocker(e)]
    if tables and skipped:raise ValueError('; '.join(f"{x['physicalTable']}: {x['message']}" for x in skipped))
    ready=[e for e in entries if not _refresh_blocker(e)]
    if not ready:raise ValueError('No imported table can be refreshed yet. Reconnect its source first.')
    version=uuid.uuid4().hex[:8];staged=[];results=[]
    try:
        for entry in ready:
            target=entry['physicalTable'];kind=str(entry.get('type') or '').lower();recorded=entry.get('configuration') or {}
            saved=(store.get_connection(entry['connectionId']) or {}).get('config') or {} if entry.get('connectionId') else {}
            staged.append((stage_table_name(refresh_table_name(target,target),version),target))
            if kind in _CLOUD_REFRESH_TYPES:
                config={**recorded,**saved}
                token=next((config[k] for k in ('accessToken','access_token','bearerToken','token') if config.get(k)),None)
                result=import_cloud(kind,resolve_source_url(recorded.get('url'),saved.get('url')),None,token,recorded.get('sheetRange'),stage_version=version,target_table=target,options=config)
            else:result=import_database(kind,{**recorded,**saved},entry['query'],None,stage_version=version,target_table=target)
            results.append({'physicalTable':target,'rows':result['rows']})
        warnings=_activate_staged(staged,p)
    except Exception:
        _discard_staged(staged);raise
    store.log('data.refresh',{'tables':[x['physicalTable'] for x in results],'rows':sum(x['rows'] for x in results)})
    return {'ok':True,'tables':results,'skipped':skipped,'warnings':warnings}

@app.get('/api/v1/data/status')
def data_status(authorization:str|None=Header(default=None)):
    _authoring_data_user(authorization)
    try:return _data_status()
    except Exception as e:raise HTTPException(400,str(e))

@app.post('/api/v1/data/status')
def data_status_for_tables(req:DataTablesReq,authorization:str|None=Header(default=None)):
    _authoring_data_user(authorization)
    try:return _data_status(req.tables)
    except Exception as e:raise HTTPException(400,str(e))

@app.post('/api/v1/data/refresh')
def data_refresh(req:DataTablesReq,authorization:str|None=Header(default=None)):
    """Reload imported tables; the current data stays active unless all succeed."""
    _authoring_data_user(authorization)
    try:return _refresh_tables(req.tables)
    except Exception as e:raise HTTPException(400,str(e))

@app.get('/api/v1/database/connections')
def database_connections(authorization:str|None=Header(default=None)):
    """Saved connections with every credential masked."""
    _authoring_data_user(authorization)
    return store.list_connections()

def _reconnect(req:ReconnectReq,cloud:bool)->dict:
    p=project();entries={e['physicalTable']:e for e in _data_source_entries(p)}
    missing=[t for t in req.tables if t not in entries]
    if not req.tables or missing:raise ValueError('Choose the imported tables to reconnect.' if not req.tables else 'Imported table not found: '+', '.join(missing))
    previous=store.get_connection(req.connectionId) if req.connectionId else None
    if req.connectionId and not previous:raise ValueError('The saved connection was not found.')
    kind=str(req.sourceType or (previous or {}).get('type') or '').lower()
    if (kind in _CLOUD_REFRESH_TYPES)!=cloud:raise ValueError('This source type must be reconnected from the '+('database' if cloud else 'cloud')+' connection form.')
    config=restore_masked_config({**((previous or {}).get('config') or {}),**(req.config or {})},(previous or {}).get('config') or {})
    result=test_connection({'type':kind,'config':config})
    if not result.get('ok'):raise ValueError(result.get('message') or 'Connection test failed.')
    saved=store.save_connection({'id':req.connectionId,'name':req.name or (previous or {}).get('name') or kind,'type':kind,'config':config})
    safe=strip_sensitive_config(config)
    for table in req.tables:
        # Only the source changes: table names, relationships and measures stay as they are.
        entry={**entries[table],'type':kind,'connectionId':saved['id'],'configuration':{**(entries[table].get('configuration') or {}),**safe}}
        entry['id']=entry.get('id') or 'source-'+str(uuid.uuid5(uuid.NAMESPACE_URL,f'{kind}:{table}'))
        p['dataSources']=[x for x in p.get('dataSources') or [] if x.get('physicalTable')!=table]+[entry]
        for q in p.get('transform',{}).get('queries',[]) or []:
            if q.get('source')==table:q.update({'sourceId':entry['id'],'sourceType':kind,'sourceConfig':entry['configuration']})
    store.save_project(p);store.log('connection.reconnect',{'id':saved['id'],'type':kind,'tables':req.tables})
    return {'ok':True,'connectionId':saved['id'],'message':result.get('message'),'refresh':_refresh_tables(req.tables) if req.refresh else None}

@app.post('/api/v1/database/connections/reconnect')
def reconnect_database(req:ReconnectReq,authorization:str|None=Header(default=None)):
    _authoring_data_user(authorization)
    try:return _reconnect(req,False)
    except Exception as e:raise HTTPException(400,str(e))

@app.post('/api/v1/cloud/connections/reconnect')
def reconnect_cloud(req:ReconnectReq,authorization:str|None=Header(default=None)):
    _authoring_data_user(authorization)
    try:return _reconnect(req,True)
    except Exception as e:raise HTTPException(400,str(e))

@app.post('/api/v1/files/rebind')
async def rebind_file(file:UploadFile=File(...),physicalTable:str=Form(...),sheet:str|None=Form(default=None),authorization:str|None=Header(default=None)):
    """Replace a file-based table with a new file while keeping its model and visuals."""
    _authoring_data_user(authorization)
    filename=Path(file.filename or 'upload.csv').name;suffix=Path(filename).suffix.lower()
    if suffix not in {'.csv','.tsv','.txt','.xlsx','.xls','.json','.jsonl','.parquet','.xml'}:raise HTTPException(400,'Unsupported file type.')
    max_bytes=int(os.environ.get('VTAB_MAX_UPLOAD_MB','2048'))*1024*1024
    tmp_path=None;total=0;staged=[]
    try:
        p=project();entry=next((e for e in _data_source_entries(p) if e['physicalTable']==physicalTable),None)
        if not entry:raise ValueError('Imported table not found.')
        with tempfile.NamedTemporaryFile(delete=False,suffix=suffix) as tmp:
            tmp_path=Path(tmp.name)
            while True:
                chunk=await file.read(8*1024*1024)
                if not chunk:break
                total+=len(chunk)
                if total>max_bytes:raise HTTPException(413,f'Upload exceeds VTAB_MAX_UPLOAD_MB ({max_bytes//1024//1024} MB).')
                tmp.write(chunk)
        # Re-use the recorded worksheet; never fall back silently to another one.
        sheet=sheet or (entry.get('configuration') or {}).get('sheet')
        if sheet and suffix in ('.xlsx','.xls') and sheet not in [s['name'] for s in workbook_sheets(tmp_path)]:raise ValueError(f'Worksheet "{sheet}" was not found in {filename}.')
        version=uuid.uuid4().hex[:8];staged=[(stage_table_name(refresh_table_name(physicalTable,physicalTable),version),physicalTable)]
        result=import_file_path(filename,tmp_path,sheet,total,version,physicalTable)
        warnings=_activate_staged(staged,p)
        entry.update({'type':'managed_file','name':filename,'configuration':{'fileName':filename,'sheet':sheet}});entry.pop('connectionId',None)
        p['dataSources']=[x for x in p.get('dataSources') or [] if x.get('physicalTable')!=physicalTable]+[entry]
        store.save_project(p);store.log('file.rebind',{'filename':filename,'table':physicalTable,'rows':result['rows']})
        return {'ok':True,'table':physicalTable,'rows':result['rows'],'warnings':warnings}
    except HTTPException:
        _discard_staged(staged);raise
    except Exception as e:
        _discard_staged(staged);raise HTTPException(400,str(e))
    finally:
        if tmp_path and tmp_path.exists():
            try:tmp_path.unlink()
            except Exception:pass

def _rename_table_in_dax(formula:str,old:str,new:str)->str:
    """Rename a table in DAX, leaving text literals and [column] names alone."""
    name,equals,body=formula.partition('=')
    quoted="'"+new.replace("'","''")+"'"
    replacement=new if re.fullmatch(r'[A-Za-z_]\w*',new) else quoted
    token=re.compile(r'"(?:[^"]|"")*"|\[[^\]]*\]|\'(?:[^\']|\'\')*\'|[A-Za-z_]\w*(?!\w|\s*\()')
    def swap(match):
        text=match.group(0)
        if text.startswith("'"):return quoted if text[1:-1].replace("''","'").casefold()==old.casefold() else text
        return replacement if text.casefold()==old.casefold() else text
    return name+equals+token.sub(swap,body) if equals else token.sub(swap,formula)

def _rename_semantic_table(p:dict,old:str,new:str)->None:
    """Rename a model table everywhere it is referenced: fields, DAX and metadata."""
    model=p.setdefault('model',{});tables=model.setdefault('tables',{})
    if old==new:return
    if old not in tables:raise ValueError(f"Table '{old}' was not found.")
    if any(name.casefold()==new.casefold() for name in tables if name!=old):raise ValueError(f"A table named '{new}' already exists.")
    model['tables']={new if name==old else name:value for name,value in tables.items()}
    prefix=old+'.'
    def field(value):return new+value[len(old):] if isinstance(value,str) and value.startswith(prefix) else value
    def walk(value):
        if isinstance(value,dict):return {field(k):walk(v) for k,v in value.items()}
        if isinstance(value,list):return [walk(v) for v in value]
        return field(value)
    for key in ('columnTypes','columnFormats'):
        if isinstance(model.get(key),dict):model[key]={field(k):v for k,v in model[key].items()}
    _retarget_relationship_table(model,old,new)
    if p.get('report'):p['report']=walk(p['report'])
    for key in ('paginatedReports','security'):
        if p.get(key):p[key]=walk(p[key])
    for role in (p.get('security') or {}).get('roles') or []:
        for rule in [role,*(role.get('rules') or []),*(role.get('filters') or [])]:
            if isinstance(rule,dict) and rule.get('table')==old:rule['table']=new
    model['measures']={name:_rename_table_in_dax(expr,old,new) if isinstance(expr,str) else expr for name,expr in (model.get('measures') or {}).items()}
    catalog=model.get('semanticCatalog') or {}
    if old in (catalog.get('tables') or {}):
        catalog['tables'][new]=catalog['tables'].pop(old)  # keeps the stable table id
    catalog=ensure_semantic_catalog(model)
    for name,definition in (model.get('measureDefinitions') or {}).items():
        if name not in model['measures'] or not isinstance(definition,dict):continue
        formula=model['measures'][name];analysis=analyze_dax_v2(formula,model)
        definition.update({'formula':formula,'formulaHash':hashlib.sha256((analysis.canonical_source or formula).encode('utf-8')).hexdigest()})
        if analysis.valid:definition['dependencies']=analysis.payload()['dependencies']
        catalog['measures'].setdefault(name,{})['formulaRevision']=definition['formulaHash']

@app.put('/api/v1/transform/queries/{query_id}/name')
def rename_transform_query(query_id:str,payload:dict):
    """Rename a query and its loaded model table without breaking measures or visuals."""
    name=str(payload.get('name') or '').strip()[:80]
    if not name or re.search(r'[\[\].]',name):raise HTTPException(400,'Enter a query name without dots or square brackets.')
    p=project();queries=p.get('transform',{}).get('queries',[]) or []
    query=next((q for q in queries if q.get('id')==query_id),None)
    if not query:raise HTTPException(404,'Query not found')
    if any(q is not query and str(q.get('name') or '').casefold()==name.casefold() for q in queries):raise HTTPException(400,f"A query named '{name}' already exists.")
    old=query.get('name');tables=p.get('model',{}).get('tables',{})
    # The refresh rebuilds ETL output by query name, so move the output with it.
    try:
        if old in tables:
            physical=str(tables[old].get('physical') or '')
            if physical.startswith('ETL_') and old!=name:
                _rename_semantic_table(p,old,name)
                p['model']['tables'][name]['physical'],_,_=materialize(query['source'],query.get('steps') or [],name)
            else:_rename_semantic_table(p,old,name)
        query['name']=name
    except Exception as e:raise HTTPException(400,str(e))
    store.save_project(p);clear_cache();store.log('transform.query.rename',{'id':query_id,'from':old,'to':name})
    return {'ok':True,'queryId':query_id,'name':name,'project':p}

@app.post('/api/v1/measures/delete')
def delete_measure(req:DeleteMeasureReq):
    """Delete a measure that no other measure depends on."""
    p=req.project if req.project is not None else project();model=p.setdefault('model',{});measures=model.setdefault('measures',{})
    if req.name not in measures:raise HTTPException(404,'Measure not found')
    reference=re.compile(r"(?<![\w'])\["+re.escape(req.name)+r'\]',re.I)
    users=[name for name,expr in measures.items() if name!=req.name and isinstance(expr,str) and reference.search(re.sub(r'"(?:[^"]|"")*"','""',expr.partition('=')[2]))]
    if users:raise HTTPException(409,f"'{req.name}' is used by: {', '.join(users)}. Update those measures first.")
    measures.pop(req.name)
    for holder in (model.get('measureDefinitions'),(model.get('semanticCatalog') or {}).get('measures')):
        if isinstance(holder,dict):holder.pop(req.name,None)
    store.save_project(p);clear_cache();store.log('measure.delete',{'name':req.name})
    return {'ok':True,'name':req.name,'measureCount':len(measures),'project':p}

@app.post('/api/v1/transform/add-source')
def add_transform_source(req:AddTransformSourceReq):
    p=project();meta=next((x for x in demo_metadata() if x['name']==req.physicalTable),None)
    if not meta:raise HTTPException(404,'Table not found')
    queries=p.setdefault('transform',{}).setdefault('queries',[])
    origin=next((item for item in p.get('dataSources',[]) if item.get('physicalTable')==req.physicalTable),{})
    base=friendly_table_name(req.queryName or req.physicalTable)
    # A physical source may have only one primary Transform query. Re-import/refresh
    # updates that query instead of creating another query that points at the first table.
    existing=next((q for q in queries if q.get('source')==req.physicalTable),None)
    if existing:
        if existing.get('name')!=base and not any(q is not existing and q.get('name')==base for q in queries):
            existing['name']=base
        source_step=next((st for st in existing.get('steps',[]) if st.get('type')=='source'),None)
        if source_step:source_step['label']='Source: '+req.physicalTable
        if origin:
            existing.update({'sourceId':origin.get('id'),'sourceType':origin.get('type'),'sourceName':origin.get('name'),'sourceConfig':origin.get('configuration') or {},'sourceQuery':origin.get('query') or ''})
        store.save_project(p)
        return {'ok':True,'queryId':existing['id'],'queryName':existing['name'],'existing':True,'project':p}
    name=base;idx=2
    while any(q.get('name')==name for q in queries):name=f'{base} {idx}';idx+=1
    qid='q-'+str(uuid.uuid4());queries.append({'id':qid,'name':name,'source':req.physicalTable,'sourceId':origin.get('id'),'sourceType':origin.get('type'),'sourceName':origin.get('name'),'sourceConfig':origin.get('configuration') or {},'sourceQuery':origin.get('query') or '','steps':[{'id':'src-'+qid,'type':'source','label':'Source: '+req.physicalTable,'enabled':True}]});store.save_project(p);store.log('transform.source.add',{'physicalTable':req.physicalTable,'query':name});return {'ok':True,'queryId':qid,'queryName':name,'existing':False,'project':p}

@app.post('/api/v1/model/add-table')
def add_model_table(req:AddModelTableReq):
    p=project();meta=next((x for x in demo_metadata() if x['name']==req.physicalTable),None)
    if not meta:raise HTTPException(404,'Table not found')
    model=p.setdefault('model',{});tables=model.setdefault('tables',{});model.setdefault('relationships',[])
    requested=friendly_table_name(req.semanticName or req.physicalTable)
    physical_matches=[n for n,x in tables.items() if x.get('physical')==req.physicalTable]
    # Prefer the requested concise semantic name. If an older build registered the same
    # physical table under duplicate aliases, migrate links and collapse them now.
    if requested in tables and tables[requested].get('physical')!=req.physicalTable:
        base=requested;idx=2;name=f'{base} {idx}'
        while name in tables:idx+=1;name=f'{base} {idx}'
    else:
        name=requested
    source_current={}
    if physical_matches:
        source_current=tables.get(physical_matches[0],{})
        if name not in tables:
            tables[name]=source_current
        for old in list(physical_matches):
            if old==name:continue
            _retarget_relationship_table(model,old,name)
            tables.pop(old,None)
    cols={c['name']:c['name'] for c in meta['columns']}
    current=tables.get(name,source_current)
    table_entry={'physical':req.physicalTable,'x':current.get('x',120+80*(len(tables)%5)),'y':current.get('y',120+65*(len(tables)%6)),'columns':cols}
    src_type=req.sourceType or current.get('sourceType')
    if src_type:table_entry['sourceType']=src_type
    tables[name]=table_entry
    # Remove duplicate relationship records that may remain after alias migration.
    unique=[];seen=set()
    for r in model.get('relationships',[]):
        key=(r.get('fromTable'),r.get('fromColumn'),r.get('toTable'),r.get('toColumn'))
        rev=(key[2],key[3],key[0],key[1])
        if key in seen or rev in seen:continue
        seen.add(key);unique.append(r)
    model['relationships']=unique
    _ensure_model_hierarchies(p)
    auto_added=_auto_detect_model_relationships(p)
    store.save_project(p);clear_cache();return {'ok':True,'semanticName':name,'updated':bool(physical_matches),'relationshipsAdded':auto_added,'project':p}
@app.post('/api/v1/transform/preview')
def transform(req:TransformReq):
    try:
        rows,sql,cols,folding=preview(req.source,req.steps,req.limit);return {'rows':rows,'sql':sql,'columns':cols,'pushdown':True,'folding':folding}
    except Exception as e:raise HTTPException(400,str(e))
@app.post('/api/v1/transform/join-profile')
def transform_join_profile(req:JoinProfileReq):
    try:return join_profile(req.source,req.steps,req.otherTable,req.keys)
    except Exception as e:raise HTTPException(400,str(e))

@app.post('/api/v1/transform/ai-suggestions')
def transform_ai(req:TransformReq):
    try:return {'suggestions':ai_suggestions(req.source,req.steps)}
    except Exception as e:raise HTTPException(400,str(e))

@app.post('/api/v1/transform/calculated-column/validate')
def validate_calculated_column(req:CalculatedColumnReq):
    try:
        temp={'id':'validate-calc','type':'calculated_column','label':'Validate calculated column','name':req.name,'expression':req.expression,'enabled':True}
        rows,sql,cols,folding=preview(req.source,[*req.steps,temp],10)
        return {'valid':True,'rows':rows,'sql':sql,'columns':cols,'folding':folding[-1] if folding else None}
    except Exception as e:
        return {'valid':False,'error':str(e)}

@app.post('/api/v1/transform/calculated-column/ai-generate')
def ai_calculated_column(req:CalculatedColumnPromptReq):
    try:
        # Compile current steps first so AI is grounded to the exact current ETL column set.
        rows,_,cols,_=preview(req.source,req.steps,5)
        if not cols and rows: cols=list(rows[0].keys())
        result=suggest_calculated_column(req.prompt,cols)
        temp={'id':'ai-calc','type':'calculated_column','label':'AI calculated column','name':result['name'],'expression':result['expression'],'enabled':True}
        test_rows,sql,_,_=preview(req.source,[*req.steps,temp],8)
        result.update({'valid':True,'preview':test_rows,'compiledSql':sql})
        return result
    except Exception as e:
        raise HTTPException(400,str(e))

def _transform_type_hints(steps:list[dict]):
    hints={}
    for step in steps:
        if step.get('enabled',True) is False:continue
        typ=step.get('type')
        if typ=='change_type' and step.get('field'):
            hints[step['field']]={'type':step.get('dataType','text'),'currency':step.get('currency','USD')}
        elif typ=='bulk_change_type':
            for mapping in step.get('mappings',[]):
                if mapping.get('field'):hints[mapping['field']]={'type':mapping.get('dataType','text'),'currency':mapping.get('currency','USD')}
        elif typ=='rename':
            old,new=step.get('field'),step.get('newName')
            if old in hints and new:hints[new]=hints.pop(old)
        elif typ=='remove_columns':
            for field in step.get('columns',[]):hints.pop(field,None)
    return hints

@app.post('/api/v1/transform/apply')
def apply_transform(req:ApplyTransformReq):
    try:
        source_query=next((item for item in project().get('transform',{}).get('queries',[]) if item.get('source')==req.source),{})
        table,count,cols=materialize(req.source,req.steps,req.name)
        # Reuse model registration so the applied result is immediately reportable.
        result=add_model_table(AddModelTableReq(physicalTable=table,semanticName=req.name,sourceType=source_query.get('sourceType')))
        lineage_project=project();lineage_table=lineage_project.setdefault('model',{}).setdefault('tables',{}).get(result['semanticName'],{})
        if source_query:
            lineage_table.update({'sourceId':source_query.get('sourceId'),'sourceName':source_query.get('sourceName'),'sourceConfig':source_query.get('sourceConfig') or {},'sourceQuery':source_query.get('sourceQuery') or ''})
            lineage_project['model']['tables'][result['semanticName']]=lineage_table;store.save_project(lineage_project)
        hints=_transform_type_hints(req.steps)
        if hints:
            p=project();model=p.setdefault('model',{});model.setdefault('columnTypes',{});model.setdefault('columnFormats',{})
            semantic_name=result['semanticName'];semantic_columns=model.get('tables',{}).get(semantic_name,{}).get('columns',{})
            for field,hint in hints.items():
                if field not in semantic_columns:continue
                semantic_field=f'{semantic_name}.{field}';model['columnTypes'][semantic_field]=hint['type']
                if hint['type']=='currency':
                    model['columnFormats'][semantic_field]={'style':'currency','currency':hint.get('currency') or 'USD','decimals':2,'displayUnits':'none','thousandsSeparator':True}
                else:model['columnFormats'].pop(semantic_field,None)
            store.save_project(p)
        store.log('transform.apply',{'name':req.name,'table':table,'rows':count})
        return {'ok':True,'table':table,'rows':count,'columns':cols,'semanticName':result['semanticName'],'relationshipsAdded':result.get('relationshipsAdded',[])}
    except Exception as e:raise HTTPException(400,str(e))

@app.post('/api/v1/measures/catalog')
def measure_catalog(req:MeasureCatalogReq):
    try:
        p=project()
        return generate_measure_catalog(p['model'],max(1,min(int(req.limit or 360),360)))
    except Exception as e:raise HTTPException(400,str(e))

@app.post('/api/v1/measures/bulk-save')
def bulk_save_measures(req:BulkMeasureReq):
    p=project();model=p.setdefault('model',{});current=dict(model.setdefault('measures',{}));working=dict(current)
    saved=[];errors=[]
    for item in req.measures[:360]:
        definition=parse_measure_definition(item.expression)
        name=definition[0] if definition else ''
        if not definition:
            errors.append({'name':(item.name or '').strip() or '(blank)','error':'Start the formula with a measure name followed by =.'});continue
        try:
            candidate,_=merge_measure_registry(working,name,item.expression,item.originalName)
            test_model={**model,'measures':candidate}
            compiled=measure(name,test_model,context_filters=[])
            working=candidate;saved.append({'name':name,'compiled':compiled})
        except Exception as exc:
            errors.append({'name':name,'error':str(exc)})
    model['measures']=working
    store.save_project(p);clear_cache();store.log('measure.bulk-save',{'saved':len(saved),'errors':len(errors),'totalMeasures':len(working)})
    return {'ok':len(errors)==0,'saved':saved,'errors':errors,'measureCount':len(working),'project':p}

def _measure_system_health():
    language=dax_v2_health();storage=dax_engine_health();planner=semantic_query_health()
    failures=list(language.get('failures') or [])+list(storage.get('failures') or [])+list(planner.get('failures') or [])
    return {**storage,'engine':'VTAB Semantic Measure Engine','engineVersion':language.get('engineVersion'),
            'compatibilityLevel':language.get('compatibilityLevel'),
            'healthy':bool(language.get('healthy')) and bool(storage.get('healthy')) and bool(planner.get('healthy')),
            'checks':int(language.get('checks') or 0)+int(storage.get('checks') or 0)+int(planner.get('checks') or 0),
            'failures':failures,'languageFrontend':language,'storageAdapter':storage,'visualPlanner':planner}

def _preflight_measure_visual(name:str,model:dict)->dict:
    sql,params=compile_query(model,{'dimensions':[],'measures':[name],'filters':[],'limit':1})
    try:
        connect().execute('EXPLAIN '+sql,params).fetchall()
        return {'visualReady':True,'visualSql':sql}
    except Exception as exc:
        message=str(exc);lowered=message.lower()
        if any(token in lowered for token in ('does not exist','not found','catalog error','table with name','no files found')):
            return {'visualReady':None,'visualSql':sql,
                    'visualWarning':'Visual binding will be verified after the model data is loaded: '+message}
        raise ValueError('Measure compiled but failed the visual-query preflight: '+message) from exc

def _validate_dax_measure(name:str,expression:str,model:dict,offer_recovery:bool=True)->dict:
    health=_measure_system_health()
    if not health['healthy']:
        return {'valid':False,'error':'The DAX engine self-test failed. Saving is disabled to protect the report.',
                'engine':'VTAB DAX','health':health}
    semantic=analyze_dax_v2(expression,model)
    if not semantic.valid:
        first=next((item for item in semantic.diagnostics if item.severity.value=='error'),None)
        if not offer_recovery:
            return {'valid':False,'error':first.message if first else 'The measure is not valid.',
                    'engine':'VTAB Semantic Measure Engine','analysis':semantic.payload(),
                    'diagnostics':[item.payload() for item in semantic.diagnostics]}
        correction=correct_measure(expression,model);correction_payload=correction.payload();recovery_source=expression
        if correction.available:
            corrected=_validate_dax_measure('',correction.expression,model,False)
            correction_payload.update({'validated':bool(corrected.get('valid')),
                                       'diagnostics':corrected.get('diagnostics') or [],
                                       'expression':corrected.get('expression') or correction.expression,
                                       'compiled':corrected.get('compiled')})
            if not corrected.get('valid'):
                correction_payload['validationError']=corrected.get('error') or 'The corrected formula did not pass full execution validation.'
            recovery_source=correction_payload['expression']
        reconstruction=reconstruct_measure(recovery_source);reconstruction_payload=reconstruction.payload()
        if reconstruction.available:
            reconstructed=analyze_dax_v2(reconstruction.expression,model)
            candidate_expression=reconstructed.canonical_source if reconstructed.valid else reconstruction.expression
            candidate=_validate_dax_measure('',candidate_expression,model,False)
            reconstruction_payload.update({'validated':bool(candidate.get('valid')),
                                           'diagnostics':candidate.get('diagnostics') or [item.payload() for item in reconstructed.diagnostics],
                                           'expression':candidate.get('expression') or candidate_expression,
                                           'compiled':candidate.get('compiled')})
            if not candidate.get('valid'):
                reconstruction_payload['validationError']=candidate.get('error') or 'The reconstructed formula did not pass full execution validation.'
        return {'valid':False,'error':first.message if first else 'The measure is not valid.',
                'engine':'VTAB Semantic Measure Engine','analysis':semantic.payload(),
                'diagnostics':[item.payload() for item in semantic.diagnostics],
                'correction':correction_payload,'reconstruction':reconstruction_payload}
    expression=semantic.canonical_source
    diagnostic=diagnose_dax_definition(expression)
    expression=diagnostic['expression']
    if diagnostic['issues']:
        suggestion=''
        if diagnostic['suggestions']:
            suggestion=' Suggestions: '+', '.join(f"{function_name} → {' / '.join(items)}" for function_name,items in diagnostic['suggestions'].items())+'.'
        return {'valid':False,'error':' '.join(diagnostic['issues'])+suggestion,'engine':'VTAB DAX',
                'expression':expression,'autoRepaired':diagnostic['changed'],'repairs':diagnostic['repairs'],'diagnostics':diagnostic}
    definition=parse_measure_definition(expression)
    if not definition:
        return {'valid':False,'error':'Start the formula with a measure name followed by =, for example: Total Sales = SUM ( Sales[Amount] ).','engine':'VTAB DAX'}
    name=definition[0]
    old=model['measures'].get(name);model['measures'][name]=expression
    try:
        compiled=measure(name,model,context_filters=[])
        visual_preflight=_preflight_measure_visual(name,model)
        return {'valid':True,'compiled':compiled,'engine':'VTAB Semantic Measure Engine','name':name,
                'expression':expression,'autoRepaired':diagnostic['changed'],'repairs':diagnostic['repairs'],
                'analysis':semantic.payload(),'compatibilityRewrites':semantic.rewrites,**visual_preflight}
    except Exception as e:
        err_msg = str(e)
        err_lower=err_msg.lower()
        if 'not found' in err_lower or 'does not exist' in err_lower:
            return {'valid':True, 'message': 'Syntax appears valid, but could not be fully compiled: ' + err_msg, 'engine':'VTAB DAX',
                    'expression':expression,'autoRepaired':diagnostic['changed'],'repairs':diagnostic['repairs'],'fullyCompiled':False}
        return {'valid':False,'error':err_msg,'engine':'VTAB DAX',
                'expression':expression,'autoRepaired':diagnostic['changed'],'repairs':diagnostic['repairs']}
    finally:
        if old is None:model['measures'].pop(name,None)
        else:model['measures'][name]=old

@app.post('/api/v1/measures/validate')
def validate_measure(req:MeasureReq):
    p=req.project if req.project is not None else project()
    return _validate_dax_measure(req.name,req.expression,p['model'])

@app.get('/api/v1/measures/health')
def measure_engine_health():
    return _measure_system_health()

@app.post('/api/v1/assist/chat')
def assist_chat(req:AssistReq):
    try:
        answer=generate(
            f'User prompt: {req.prompt}\n\nProject context: {json.dumps(req.context)}',
            'You are VTAB Assist for VTAB Reporting Studio. Answer concisely using the supplied project context. Do not invent fields or data values. Use plain text where practical.'
        )
        return {'answer':answer}
    except Exception as e:
        raise HTTPException(400,str(e))

@app.post('/api/v1/measures/save')
def save_measure(req:SaveMeasureReq):
    p=req.project if req.project is not None else project();original=(req.originalName or '').strip() or None
    health=dax_engine_health()
    if not health['healthy']:raise HTTPException(503,'The DAX engine self-test failed. Saving is disabled to protect the report.')
    raw_expr=(req.expression or '').strip()
    if not parse_measure_definition(raw_expr) and (req.name or '').strip():
        raw_expr=f"{(req.name or '').strip()} = {raw_expr}"
    repair=diagnose_dax_definition(raw_expr);expression=repair['expression']
    if repair['issues']:
        raise HTTPException(400,' '.join(repair['issues']))
    definition=parse_measure_definition(expression)
    if not definition:
        raise HTTPException(400,'Start the formula with a measure name followed by =, for example: Total Sales = SUM ( Sales[Amount] ).')
    name=definition[0]
    measures=p['model'].setdefault('measures',{})
    try:
        working,renamed=merge_measure_registry(measures,name,expression,original)
    except ValueError as e:
        raise HTTPException(400,str(e))

    old_measures=p['model']['measures']
    p['model']['measures']=working
    try:
        compiled=measure(name,p['model'],context_filters=[])
        # Validate every measure after dependency-reference rewrites.
        for m in list(working):
            measure(m,p['model'],context_filters=[])
    except Exception as e:
        p['model']['measures']=old_measures
        raise HTTPException(400,str(e))

    # Keep visuals connected after a measure rename.
    if original and original!=name:
        for page in p.get('report',{}).get('pages',[]):
            for visual in page.get('visuals',[]):
                bindings=visual.get('bindings',{}) or {}
                for key in ('axis','values','target','tooltips','legend','x','size','min','max','location','latitude','longitude','geometry','detail','color','label','path','country','region','postalCode'):
                    if isinstance(bindings.get(key),list):
                        bindings[key]=[name if x==original else x for x in bindings[key]]
                for current_filter in visual.get('filters',[]):
                    if current_filter.get('field')==original:current_filter['field']=name
                for current_sort in visual.get('sort',[]):
                    if current_sort.get('field')==original:current_sort['field']=name
                fmt=visual.get('format',{})
                for collection in ('fieldFormats','cardStyles','conditionalFormatting','dataColors','fieldDisplayNames'):
                    if collection in fmt and original in fmt[collection]:fmt[collection][name]=fmt[collection].pop(original)

    store.save_project(p)
    action='measure.update' if original else 'measure.create'
    store.log(action,{'name':name,'originalName':original,'engine':'VTAB DAX'});clear_cache()
    return {'ok':True,'name':name,'originalName':original,'renamed':renamed,'measureCount':len(working),'measureNames':list(working),'compiled':compiled,'project':p}
@app.post('/api/v1/query')
def query(req:QueryReq):
    p=project();rules=[]
    if req.roleId:
        role=next((r for r in p.get('security',{}).get('roles',[]) if r.get('id')==req.roleId),None);rules=role.get('rules',[]) if role else []
    try:
        rows,sql=execute(p['model'],req.model_dump(),rules);store.log('query.execute',{'dimensions':req.dimensions,'measures':req.measures,'rows':len(rows)});return {'rows':rows,'sql':sql}
    except Exception as e:raise HTTPException(400,str(e))

@app.post('/api/v1/query-snapshot')
def query_snapshot(req:AuthoringSnapshotQueryReq):
    p=req.project or {};rules=[]
    if not p.get('model'):raise HTTPException(400,'Authoring project snapshot is missing a Unified Data Model.')
    if req.roleId:
        role=next((r for r in p.get('security',{}).get('roles',[]) if r.get('id')==req.roleId),None);rules=role.get('rules',[]) if role else []
    try:
        payload=req.model_dump();payload.pop('project',None)
        rows,sql=execute(p['model'],payload,rules);store.log('query.snapshot.execute',{'reportId':p.get('report',{}).get('id'),'dimensions':req.dimensions,'measures':req.measures,'rows':len(rows)});return {'rows':rows,'sql':sql}
    except Exception as e:raise HTTPException(400,str(e))

_cloud_project_cache = {}
_cloud_project_cache_lock = threading.Lock()
_cloud_project_load_locks: dict[str, threading.Lock] = {}

def _invalidate_server_cache(report_id: str):
    if not report_id:
        return
    with _cloud_project_cache_lock:
        _cloud_project_cache.pop(report_id, None)

register_cache_invalidator(_invalidate_server_cache)

def _get_cloud_project(report_id: str, bypass_cache: bool = False):
    import time, json
    now = time.time()
    if not bypass_cache:
        with _cloud_project_cache_lock:
            item = _cloud_project_cache.get(report_id)
            if item and now - item['time'] < 1.5:
                return item['project']
    load_lock = _cloud_project_load_locks.setdefault(report_id, threading.Lock())
    # A report page starts all visuals together. Collapse those concurrent
    # first loads so the full definition crosses the network only once.
    with load_lock:
        now = time.time()
        cached_item = None
        if not bypass_cache:
            with _cloud_project_cache_lock:
                item = _cloud_project_cache.get(report_id)
                if item and now - item['time'] < 1.5:
                    return item['project']
                if item and now - item['time'] < 300:
                    cached_item = item
        from .supabase_store import _admin_client
        sb = _admin_client()
        try:
            if cached_item is not None:
                stamp_res = sb.table("published_reports").select("updated_at").eq("id", report_id).limit(1).execute()
                if stamp_res.data:
                    latest_updated = stamp_res.data[0].get('updated_at')
                    if latest_updated == cached_item.get('updated_at'):
                        with _cloud_project_cache_lock:
                            if report_id in _cloud_project_cache:
                                _cloud_project_cache[report_id]['time'] = now
                        return cached_item['project']
                invalidate_report_cache(report_id)

            res = sb.table("published_reports").select("project_json, updated_at, published_at, name").eq("id", report_id).limit(1).execute()
            if not res.data:
                return None
            row = res.data[0]
            p_json = row.get('project_json')
            p = json.loads(p_json) if isinstance(p_json, str) else p_json
            if isinstance(p, dict):
                p_report = p.setdefault('report', {})
                if row.get('updated_at'):
                    p_report['updated_at'] = row.get('updated_at')
                    p['updated_at'] = row.get('updated_at')
                if row.get('published_at'):
                    p_report.setdefault('published_at', row.get('published_at'))
                    p['published_at'] = row.get('published_at')
                if row.get('name') and not p_report.get('name'):
                    p_report['name'] = row.get('name')
            with _cloud_project_cache_lock:
                _cloud_project_cache[report_id] = {'time': now, 'updated_at': row.get('updated_at'), 'project': p}
            return p
        except Exception as err:
            print(f"VTAB _get_cloud_project error: {err}", flush=True)
            return cached_item['project'] if cached_item is not None else None


def _published_visual_definition(project:dict,visual_id:str):
    return next((visual for page in ((project.get('report') or {}).get('pages') or []) for visual in (page.get('visuals') or []) if str(visual.get('id') or '') == visual_id), None)

def _published_conditional_measures(visual:dict|None)->list[str]:
    if not visual:return []
    formatting=visual.get('format') or {}
    values=[]
    for rule in formatting.get('conditionalFormatRules') or []:
        if isinstance(rule,dict) and rule.get('enabled',True) is not False and rule.get('measure'):
            values.append(str(rule['measure']))
    table_rules=formatting.get('tableConditionalRules') or {}
    if isinstance(table_rules,dict):
        for rule in table_rules.values():
            if isinstance(rule,dict) and rule.get('enabled',True) is not False and rule.get('formatBy')=='fieldValue' and rule.get('colorMeasure'):
                values.append(str(rule['colorMeasure']))
    return list(dict.fromkeys(value for value in values if value))

def _published_visual_payload(project: dict, request: QueryReq) -> dict:
    """Build a query from the stored visual definition, not browser bindings."""
    payload = request.model_dump()
    visual_id = str(request.visualId or '').strip()
    if not visual_id:
        payload.pop('visualId', None)
        return payload
    visual = _published_visual_definition(project,visual_id)
    if not visual:
        raise ValueError('Published visual was not found in this report definition.')
    bindings = visual.get('bindings') or {}
    axis_fields = [f for f in (bindings.get('axis') or []) if f]
    drill_level = visual.get('drillLevel') or 0
    if visual.get('type') == 'table':
        active_axis = axis_fields
    elif axis_fields:
        active_axis = [axis_fields[drill_level]] if drill_level < len(axis_fields) else [axis_fields[0]]
    else:
        active_axis = []

    known_measures = set(((project.get('model') or {}).get('measures') or {}).keys())
    is_measure_field = lambda f: '::' in str(f) or str(f) in known_measures or (str(f).split('.', 1)[1] if '.' in str(f) else str(f)) in known_measures or str(f).startswith('measure:')

    axis_dims = [f for f in active_axis if not is_measure_field(f)]
    axis_meas = [f for f in active_axis if is_measure_field(f)]

    dimensions = list(dict.fromkeys([*axis_dims, *(bindings.get('legend') or [])]))
    measures = [] if visual.get('type') == 'slicer' else list(dict.fromkeys([
        *(bindings.get('values') or []),
        *(bindings.get('target') or []),
        *(bindings.get('variance') or []),
        *(bindings.get('indicator') or []),
        *(bindings.get('color') or []),
        *(bindings.get('tooltips') or []),
        *(bindings.get('min') or []),
        *(bindings.get('max') or []),
        *(bindings.get('x') or []),
        *(bindings.get('size') or []),
        *axis_meas
    ]))
    if visual.get('type') == 'map':
        map_fields = list(dict.fromkeys([
            *(bindings.get('location') or []), *(bindings.get('latitude') or []),
            *(bindings.get('longitude') or []), *(bindings.get('geometry') or []),
            *(bindings.get('detail') or []), *(bindings.get('color') or []),
            *(bindings.get('label') or []), *(bindings.get('path') or []),
            *(bindings.get('country') or []), *(bindings.get('region') or []),
            *(bindings.get('postalCode') or [])
        ]))
        known_measures = set(((project.get('model') or {}).get('measures') or {}).keys())
        for field in map_fields:
            clean_field = str(field).removeprefix('measure:')
            short_field = clean_field.split('.', 1)[1] if '.' in clean_field else clean_field
            is_meas = (
                clean_field in known_measures
                or short_field in known_measures
                or str(field).startswith('measure:')
                or '::' in clean_field
            )
            target = measures if is_meas else dimensions
            if field not in target:target.append(field)

    configured_filters = [*(visual.get('filters') or []), *(request.filters or [])]
    filters = []
    for f in configured_filters:
        if not isinstance(f, dict):
            continue
        if f.get('_visualId') and str(f.get('_visualId')) == visual_id:
            continue
        op = f.get('operator')
        val = f.get('value')
        if op == 'top_n' and val and f.get('rankingField'):
            filters.append(f)
        elif op == 'in' and val:
            filters.append(f)
        elif op in ('is_blank', 'is_not_blank'):
            filters.append(f)
        elif op not in ('is_blank', 'is_not_blank', 'top_n', 'in') and val not in ('', None):
            if op == 'equals' and isinstance(val, (list, tuple)):
                if len(val) == 1:
                    filters.append({**f, 'value': val[0]})
                elif len(val) > 1:
                    filters.append({**f, 'operator': 'in'})
            else:
                filters.append(f)
    if visual.get('type') == 'slicer':
        axis_fields = set(bindings.get('axis') or [])
        filters = [
            item for item in filters
            if item.get('field') not in axis_fields
            and not any(
                str(item.get('field') or '').endswith('.' + str(axis_field))
                or str(axis_field).endswith('.' + str(item.get('field') or ''))
                for axis_field in axis_fields
            )
        ]
    sort_config = visual.get('sort') or []
    default_limit = 5000 if visual.get('type') in ('map', 'table', 'matrix') else (2000 if visual.get('type') == 'histogram' else 500)
    limit = default_limit

    return {
        'dimensions': dimensions,
        'measures': measures,
        'filters': filters,
        'sort': sort_config,
        'limit': limit,
        'roleId': None,
        'distinct': visual.get('type') == 'slicer',
    }

def _published_query_context(report_id:str,authorization:str|None,bypass_cache:bool=False):
    """Resolve report, viewer security and snapshots once per page request."""
    from .rls_runtime import resolve_published_rls
    item=store.get_published(report_id)
    p = item['project'] if (not bypass_cache and item and item.get('project')) else _get_cloud_project(report_id, bypass_cache=bypass_cache)
    if not p:raise HTTPException(404,'Published report not found')
    try:
        token = ""
        if authorization and authorization.startswith('Bearer '):
            token = authorization.split(' ', 1)[1].strip()
        if not token:
            p = hydrate_snapshot_sources(p, access_token="", skip_auth_check=True)
            return p, {'context': {'userId': 'public-viewer', 'email': 'vtabdemouser@gmail.com', 'applicationRole': 'Viewer'}, 'rules': []}
        try:
            resolved=resolve_published_rls(report_id,p,token)
            p = hydrate_snapshot_sources(p, token, skip_auth_check=True)
            return p,resolved
        except (PermissionError, Exception):
            p = hydrate_snapshot_sources(p, access_token="", skip_auth_check=True)
            return p, {'context': {'userId': 'public-viewer', 'email': 'vtabdemouser@gmail.com', 'applicationRole': 'Viewer'}, 'rules': []}
    except PermissionError as e:raise HTTPException(403,str(e))
    except ServiceValidationError as e:raise HTTPException(400,str(e))
    except HTTPException:raise
    except Exception as e:raise HTTPException(502,str(e))

@app.post('/api/v1/published/{report_id}/query')
def published_query(report_id:str,req:QueryReq,request:Request=None,authorization:str|None=Header(default=None)):
    bypass = bool(request and (request.query_params.get('_t') or request.query_params.get('bypass_cache')))
    if bypass:
        invalidate_report_cache(report_id)
    p,resolved=_published_query_context(report_id,authorization,bypass_cache=bypass)
    try:
        payload=_published_visual_payload(p,req)
        rows,sql=execute(p['model'],payload,resolved['rules'])
        conditional_values={};conditional_error=None
        conditional_measures=_published_conditional_measures(_published_visual_definition(p,str(req.visualId or '').strip()))
        if conditional_measures:
            try:
                conditional_rows,_=execute(p['model'],{'dimensions':[],'measures':conditional_measures,'filters':payload['filters'],'sort':[],'limit':1},resolved['rules'])
                conditional_values=conditional_rows[0] if conditional_rows else {}
            except Exception as error:
                conditional_error=str(error)
        store.log('published.query.execute',{'reportId':report_id,'visualId':req.visualId,'dimensions':payload['dimensions'],'measures':payload['measures'],'rows':len(rows),'security':resolved['context']})
        return {'rows':rows,'sql':sql,'conditionalValues':conditional_values,'conditionalError':conditional_error,'security':resolved['context']}
    except Exception as e:raise HTTPException(400,str(e))

@app.post('/api/v1/published/{report_id}/query-batch')
def published_query_batch(report_id:str,req:PublishedBatchQueryReq,request:Request=None,authorization:str|None=Header(default=None)):
    """Load every data visual on one report page with a single HTTP request.

    Authentication, RLS resolution, project loading and snapshot hydration are
    deliberately performed once. Individual query failures are returned beside
    successful visuals so one broken visual does not blank the entire page.
    """
    bypass = bool(request and (request.query_params.get('_t') or request.query_params.get('bypass_cache')))
    if bypass:
        invalidate_report_cache(report_id)
    visual_ids=list(dict.fromkeys(str(value or '').strip() for value in req.visualIds if str(value or '').strip()))
    if len(visual_ids)>64:raise HTTPException(400,'A report page can request at most 64 data visuals at once.')
    if not visual_ids:return {'results':{},'durationMs':0,'security':{}}
    started=time.perf_counter()
    p,resolved=_published_query_context(report_id,authorization,bypass_cache=bypass)

    def run_visual(visual_id:str):
        payload=_published_visual_payload(p,QueryReq(visualId=visual_id,filters=req.filters))
        rows,sql=execute(p['model'],payload,resolved['rules'])
        result={'rows':rows,'sql':sql,'conditionalValues':{}}
        conditional_measures=_published_conditional_measures(_published_visual_definition(p,visual_id))
        if conditional_measures:
            try:
                conditional_rows,_=execute(p['model'],{'dimensions':[],'measures':conditional_measures,'filters':payload['filters'],'sort':[],'limit':1},resolved['rules'])
                result['conditionalValues']=conditional_rows[0] if conditional_rows else {}
            except Exception as error:
                result['conditionalError']=str(error)
        return visual_id,result

    configured=max(1,min(8,int(os.environ.get('VTAB_QUERY_BATCH_WORKERS','4') or 4)))
    workers=min(configured,len(visual_ids))
    results={}
    with ThreadPoolExecutor(max_workers=workers,thread_name_prefix='published-query') as pool:
        futures={pool.submit(run_visual,visual_id):visual_id for visual_id in visual_ids}
        for future in as_completed(futures):
            visual_id=futures[future]
            try:
                result_id,result=future.result();results[result_id]=result
            except Exception as error:
                results[visual_id]={'rows':[],'error':str(error)}
    duration_ms=round((time.perf_counter()-started)*1000,1)
    store.log('published.query.batch',{'reportId':report_id,'visuals':len(visual_ids),'durationMs':duration_ms,'errors':sum(1 for value in results.values() if value.get('error')),'security':resolved['context']})
    return {'results':results,'durationMs':duration_ms,'security':resolved['context']}

@app.post('/api/v1/published/query-snapshot')
def published_snapshot_query(req:PublishedSnapshotQueryReq,authorization:str|None=Header(default=None)):
    from .rls_runtime import resolve_published_rls
    token=_service_access_token(authorization)
    raw_project=req.project or {}
    report_id=str((raw_project.get('report') or {}).get('id') or raw_project.get('id') or '')
    try:
        resolved=resolve_published_rls(report_id,raw_project,token)
        p=hydrate_snapshot_sources(raw_project,token, skip_auth_check=True)
    except PermissionError as e:raise HTTPException(403,str(e))
    except ServiceValidationError as e:raise HTTPException(400,str(e))
    except Exception as e:raise HTTPException(502,str(e))
    try:
        payload=req.model_dump();payload.pop('project',None)
        rows,sql=execute(p['model'],payload,resolved['rules']);store.log('published.snapshot.query.execute',{'reportId':report_id,'dimensions':req.dimensions,'measures':req.measures,'rows':len(rows),'security':resolved['context']});return {'rows':rows,'sql':sql,'security':resolved['context']}
    except Exception as e:
        print(f"FAILED QUERY PAYLOAD: {req.model_dump()}")
        print(f"EXCEPTION: {e}")
        raise HTTPException(400,str(e))

@app.get('/api/v1/storage/stats')
def get_storage_stats():
    return {**storage_stats(),'queryCache':cache_stats()}

@app.post('/api/v1/storage/optimize')
def optimize_local_storage():
    result=optimize_storage();clear_cache()
    store.log('storage.optimize',{'rewritten':result.get('rewritten',0)})
    return {**result,'queryCache':cache_stats()}

@app.post('/api/v1/performance/cache/clear')
def clear_query_cache():
    clear_cache();return {'ok':True,**cache_stats()}

@app.get('/api/v1/audit')
def audit():return store.audits()


class SetupPasswordReq(BaseModel):
    email: str
    otp: str
    password: str

@app.post("/api/v1/admin-app/auth/first-login-setup")
def first_login_setup(req: SetupPasswordReq):
    import hashlib
    import secrets
    import time
    
    email = req.email.lower().strip()
    user = _supabase_user_by_email(email)
    if not user:
        raise HTTPException(404, "User not found")
        
    meta = user.get('user_metadata', {})
    
    expires = meta.get('first_login_otp_expires', 0)
    if time.time() > expires:
        raise HTTPException(401, "OTP expired or invalid.")
        
    otp_hash = meta.get('first_login_otp_hash', '')
    calc = hashlib.sha256(req.otp.encode()).hexdigest()
    if not secrets.compare_digest(calc, otp_hash):
        raise HTTPException(401, "Invalid OTP.")
        
    # Clear OTP
    meta.pop('first_login_otp_hash', None)
    meta.pop('first_login_otp_expires', None)
    
    # Update password and clear OTP
    _supabase_admin('PUT', '/admin/users/' + user['id'], {
        'password': req.password,
        'user_metadata': meta
    })
    
    return {"ok": True}



@app.get('/api/v1/public/reports/{report_id}')
def public_get_report(report_id: str):
    item = store.get_published(report_id)
    if item and item.get('project'):
        report_meta = (item.get('project') or {}).get('report') or {}
        return {
            'id': report_id,
            'name': item.get('name') or report_meta.get('name') or 'VTAB Report',
            'project': item.get('project'),
            'published_at': item.get('published_at') or ''
        }
    p = _get_cloud_project(report_id)
    if not p:
        raise HTTPException(404, 'Published report not found')
    report_meta = p.get('report') or {}
    return {
        'id': report_id,
        'name': report_meta.get('name') or 'VTAB Report',
        'project': p,
        'published_at': p.get('published_at') or ''
    }

@app.post('/api/v1/public/reports/{report_id}/query-batch')
def public_query_batch(report_id: str, req: PublishedBatchQueryReq, request: Request = None):
    return published_query_batch(report_id, req, request=request, authorization=None)

@app.post('/api/v1/public/reports/{report_id}/query')
def public_query(report_id: str, req: QueryReq, request: Request = None):
    return published_query(report_id, req, request=request, authorization=None)


# Mount static React SPA frontend for cloud deployments
from fastapi.staticfiles import StaticFiles

_DIST_WEB = Path(__file__).resolve().parent.parent.parent / "dist-web"
if (_DIST_WEB / "index.html").is_file():
    if (_DIST_WEB / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=str(_DIST_WEB / "assets")), name="spa_assets")

    @app.get("/{full_path:path}")
    async def serve_spa_frontend(full_path: str):
        target = (_DIST_WEB / full_path).resolve()
        if full_path and target.is_file() and str(target).startswith(str(_DIST_WEB.resolve())):
            return FileResponse(target)
        index_file = _DIST_WEB / "index.html"
        html = index_file.read_text(encoding="utf-8")
        supabase_url = os.environ.get("VITE_SUPABASE_URL") or os.environ.get("SUPABASE_URL") or "https://fyqxffpioyguhtfrbgbb.supabase.co"
        supabase_anon_key = os.environ.get("VITE_SUPABASE_ANON_KEY") or os.environ.get("SUPABASE_ANON_KEY") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("VITE_SUPABASE_SERVICE_ROLE_KEY") or "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6ImZ5cXhmZnBpb3lndWh0ZnJiZ2JiIiwicm9sZSI6ImFub24iLCJpYXQiOjE3OTgwOTM2OTUsImV4cCI6MjExMzY2OTY5NX0.X6SbXy17MBiNFJw7emqpgl0LV7cLP6du-Rcs85pe6tI"
        if supabase_url and supabase_anon_key:
            injection = f'<script>window.__VTAB_CONFIG__={{"supabaseUrl":{json.dumps(supabase_url)},"supabaseAnonKey":{json.dumps(supabase_anon_key)}}};</script>'
            html = f"{injection}\n{html}"
        return Response(content=html, media_type="text/html")
