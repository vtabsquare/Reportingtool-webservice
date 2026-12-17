from __future__ import annotations
import sqlite3, json, uuid, time, hashlib, secrets, base64, os, urllib.parse
from pathlib import Path

# Keep a source checkout self-contained. ``storage.py`` lives in api/app, so
# parents[2] is the Services project root. The previous parents[3] value wrote
# runtime state into the directory above the project and could reuse stale
# catalogs containing absolute paths from a different machine. Packaged
# Desktop builds still set VTAB_DATA_ROOT explicitly to their AppData folder.
ROOT = Path(os.environ.get('VTAB_DATA_ROOT') or Path(__file__).resolve().parents[2])
DATA = ROOT / 'data'
META = DATA / 'studio_meta.db'
DEMO = DATA / 'demo_sales.db'

def uid(): return str(uuid.uuid4())

MASK = '********'
_SECRET_PARTS = ('password','passwd','secret','token','apikey','accesskey','accountkey','sharedkey','privatekey','subscriptionkey','credential','connectionstring','serviceaccount','authorization')
_SECRET_EXACT = {'pwd','uri','mongouri','mongodburi','dsn','headers','customheaders','requestheaders','extraheaders','webheaders','cookie'}
# Names that describe a credential without containing one.
_NOT_SECRET = {'apikeyname','apikeyparam','apikeyparameter','apikeyqueryparam','apikeylocation','tokentype'}
_QUERY_CONTAINERS = {'query','queryparameters','queryparams','params','parameters'}
_QUERY_SECRET_EXACT = {'key','sig','signature','auth','appid','appkey','authkey','code'}
# Signed object-storage links are bearer credentials in URL form.
_SIGNED_URL_PARAMS = {'sig','xamzsignature','xamzcredential','xamzsecuritytoken','xgoogsignature','xgoogcredential','awsaccesskeyid','signature'}
_CONFIG_CONTAINERS = {'configuration','config','sourceconfig','connection','connectionconfig','connectionoptions'}

def _norm_key(k)->str:
    return ''.join(ch for ch in str(k or '').lower() if ch.isalnum())

def _is_secret_key(k:str,parent:str='')->bool:
    k=_norm_key(k)
    if not k or k in _NOT_SECRET or k.endswith('required'): return False
    if k in _SECRET_EXACT or any(x in k for x in _SECRET_PARTS): return True
    return _norm_key(parent) in _QUERY_CONTAINERS and k in _QUERY_SECRET_EXACT

def _clean_url(value:str,replacement:str|None=None)->str:
    """Remove (or mask) user-info and storage signatures embedded in a URL."""
    if '://' not in value or any(ch.isspace() for ch in value.strip()): return value
    try:
        parts=urllib.parse.urlsplit(value.strip())
        pairs=urllib.parse.parse_qsl(parts.query,keep_blank_values=True)
    except ValueError: return value
    netloc=parts.netloc
    if '@' in netloc:
        netloc=(replacement+'@' if replacement else '')+netloc.rsplit('@',1)[1]
    signed=any(_norm_key(k) in _SIGNED_URL_PARAMS for k,_ in pairs)
    if not signed and netloc==parts.netloc: return value
    query=parts.query
    if signed:
        query=urllib.parse.urlencode([(k,replacement) for k,_ in pairs],safe='*') if replacement else ''
    return urllib.parse.urlunsplit((parts.scheme,netloc,parts.path,query,parts.fragment))

def _walk_config(value,on_secret,on_text=lambda text:text,parent:str=''):
    """Copy a nested config, passing every credential to on_secret(key, value).

    on_secret returns (keep, replacement). Lists of {name|key, value} pairs, as
    used for Web headers and query parameters, are treated like dictionaries.
    """
    if isinstance(value,list):
        return [_walk_config(v,on_secret,on_text,parent) for v in value]
    if isinstance(value,dict):
        pair=next((n for n in ('name','key') if n in value and 'value' in value),None)
        out={}
        for k,v in value.items():
            secret=_is_secret_key(k,parent) or (pair and k=='value' and _is_secret_key(value.get(pair),parent))
            if pair and k==pair: secret=False
            if secret and v not in (None,'',{},[]) and not isinstance(v,bool):
                keep,new=on_secret(k,v)
                if keep: out[k]=new
            elif secret: out[k]=v
            else: out[k]=_walk_config(v,on_secret,on_text,k)
        return out
    return on_text(value) if isinstance(value,str) else value

def strip_sensitive_config(cfg):
    """Return a copy with every nested credential removed."""
    return _walk_config(cfg or {},lambda k,v:(False,None),_clean_url)

def mask_sensitive_config(cfg):
    """Return a copy that is safe to send to the browser."""
    return _walk_config(cfg or {},lambda k,v:(True,MASK),lambda text:_clean_url(text,MASK))

def restore_masked_config(new,old):
    """Put stored values back wherever the browser returned a mask unchanged."""
    if isinstance(new,dict):
        prior=old if isinstance(old,dict) else {}
        return {k:restore_masked_config(v,prior.get(k)) for k,v in new.items()}
    if isinstance(new,list):
        prior=old if isinstance(old,list) else []
        return [restore_masked_config(v,prior[i] if i<len(prior) else None) for i,v in enumerate(new)]
    return old if isinstance(new,str) and MASK in new else new

def strip_project_secrets(project,marker=None):
    """Strip connection secrets from a project without touching visual formatting.

    Generic words such as ``headers`` are only credentials inside a connection
    configuration, so the strict rules apply to those containers alone.
    """
    def walk(value):
        if isinstance(value,list): return [walk(v) for v in value]
        if not isinstance(value,dict): return value
        out={}
        for k,v in value.items():
            if _norm_key(k) in _CONFIG_CONTAINERS and isinstance(v,dict):
                out[k]=_walk_config(v,marker or (lambda key,item:(False,None)),_clean_url)
            elif k in ('report','paginatedReports'): out[k]=v  # layout/formatting only
            else: out[k]=walk(v)
        return out
    return walk(project)

def _dpapi_protect(text:str)->str:
    if not text or os.name!='nt': return text
    try:
        import ctypes
        from ctypes import wintypes
        class DATA_BLOB(ctypes.Structure):
            _fields_=[('cbData',wintypes.DWORD),('pbData',ctypes.POINTER(ctypes.c_byte))]
        raw=text.encode('utf-8'); buf=ctypes.create_string_buffer(raw)
        inp=DATA_BLOB(len(raw),ctypes.cast(buf,ctypes.POINTER(ctypes.c_byte))); out=DATA_BLOB()
        if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(inp),'VTAB',None,None,None,0,ctypes.byref(out)):
            raise ctypes.WinError()
        data=ctypes.string_at(out.pbData,out.cbData); ctypes.windll.kernel32.LocalFree(out.pbData)
        return 'dpapi:'+base64.b64encode(data).decode('ascii')
    except Exception:
        return text

def _dpapi_unprotect(text:str)->str:
    if not isinstance(text,str) or not text.startswith('dpapi:') or os.name!='nt': return text
    try:
        import ctypes
        from ctypes import wintypes
        class DATA_BLOB(ctypes.Structure):
            _fields_=[('cbData',wintypes.DWORD),('pbData',ctypes.POINTER(ctypes.c_byte))]
        raw=base64.b64decode(text[6:]); buf=ctypes.create_string_buffer(raw)
        inp=DATA_BLOB(len(raw),ctypes.cast(buf,ctypes.POINTER(ctypes.c_byte))); out=DATA_BLOB()
        if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(inp),None,None,None,None,0,ctypes.byref(out)):
            raise ctypes.WinError()
        data=ctypes.string_at(out.pbData,out.cbData); ctypes.windll.kernel32.LocalFree(out.pbData)
        return data.decode('utf-8')
    except Exception:
        return text

def _protect_text(text:str)->str:
    """DPAPI on Windows; the Services encryption key elsewhere when configured."""
    if not text: return text
    if os.name=='nt': return _dpapi_protect(text)
    try:
        from .credential_vault import encrypt_credentials
        return 'vault:'+encrypt_credentials({'value':text})
    except Exception:
        return text

def _unprotect_text(text:str)->str:
    if not isinstance(text,str): return text
    if text.startswith('vault:'):
        try:
            from .credential_vault import decrypt_credentials
            return decrypt_credentials(text[6:])['value']
        except Exception:
            return text
    return _dpapi_unprotect(text)

def _protect_config(cfg:dict)->dict:
    def protect(_key,value):
        if isinstance(value,(dict,list)):
            return True,{'__protectedJson':_protect_text(json.dumps(value))}
        return True,_protect_text(str(value))
    return _walk_config(cfg or {},protect)

def _unprotect_config(cfg):
    if isinstance(cfg,list): return [_unprotect_config(v) for v in cfg]
    if not isinstance(cfg,dict): return _unprotect_text(cfg)
    if set(cfg)=={'__protectedJson'}:
        try: return json.loads(_unprotect_text(cfg['__protectedJson']))
        except Exception: return {}
    return {k:_unprotect_config(v) for k,v in cfg.items()}


class Store:
    def __init__(self):
        DATA.mkdir(parents=True, exist_ok=True); self.init()
    def conn(self):
        # Never delete/replace the metadata DB as a recovery mechanism. On Windows,
        # SQLite/AV/indexing processes may briefly retain a file handle. Use SQLite's
        # locking protocol with a generous busy timeout instead.
        c=sqlite3.connect(META, timeout=30.0)
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA busy_timeout=30000")
        c.execute("PRAGMA foreign_keys=ON")
        try:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.OperationalError:
            # Another connection may be switching journal mode during startup.
            # busy_timeout still protects subsequent reads/writes.
            pass
        return c
    def init(self):
        last=None
        for attempt in range(6):
            try:
                with self.conn() as c:
                    c.executescript("""
                    CREATE TABLE IF NOT EXISTS projects(
                        id TEXT PRIMARY KEY,name TEXT,app_theme TEXT DEFAULT 'vtab',app_accent TEXT DEFAULT '#2563eb',ui_density TEXT DEFAULT 'comfortable',app_preferences_json TEXT DEFAULT '{}',model_json TEXT,report_json TEXT,transform_json TEXT,security_json TEXT
                    );
                    CREATE TABLE IF NOT EXISTS saved_reports(
                        id TEXT PRIMARY KEY,name TEXT NOT NULL,report_json TEXT NOT NULL,project_json TEXT,
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP,updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE IF NOT EXISTS published_reports(
                        id TEXT PRIMARY KEY,name TEXT NOT NULL,project_json TEXT NOT NULL,
                        published_at TEXT DEFAULT CURRENT_TIMESTAMP,updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE IF NOT EXISTS connections(id TEXT PRIMARY KEY,name TEXT,type TEXT,config_json TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
                    CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,email TEXT UNIQUE NOT NULL,display_name TEXT NOT NULL,status TEXT DEFAULT 'active',password_hash TEXT,password_salt TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
                    CREATE TABLE IF NOT EXISTS workspaces(id TEXT PRIMARY KEY,name TEXT UNIQUE NOT NULL,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
                    CREATE TABLE IF NOT EXISTS workspace_memberships(workspace_id TEXT NOT NULL,user_id TEXT NOT NULL,role TEXT NOT NULL,PRIMARY KEY(workspace_id,user_id));
                    CREATE TABLE IF NOT EXISTS app_settings(key TEXT PRIMARY KEY,value_json TEXT);
                    CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY,user_id TEXT NOT NULL,expires_at INTEGER NOT NULL,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
                    CREATE TABLE IF NOT EXISTS audit(id TEXT PRIMARY KEY,action TEXT,details_json TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
                    CREATE TABLE IF NOT EXISTS support_requests(
                        id TEXT PRIMARY KEY,request_number TEXT NOT NULL UNIQUE,issue_title TEXT NOT NULL,description TEXT NOT NULL,
                        service TEXT DEFAULT 'Reporting Services',severity TEXT DEFAULT 'Medium',status TEXT DEFAULT 'Open',
                        owner_email TEXT NOT NULL,owner_id TEXT,workspace_id TEXT,workspace_name TEXT,report_id TEXT,report_name TEXT,
                        admin_email TEXT NOT NULL,created_at TEXT DEFAULT CURRENT_TIMESTAMP,updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE IF NOT EXISTS map_geocode_cache(
                        query_key TEXT PRIMARY KEY,query_text TEXT NOT NULL,status TEXT NOT NULL,
                        latitude REAL,longitude REAL,display_name TEXT,candidates_json TEXT DEFAULT '[]',
                        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE IF NOT EXISTS update_history(
                        id TEXT PRIMARY KEY,
                        event_type TEXT NOT NULL,
                        deployment_id TEXT,
                        version TEXT NOT NULL,
                        status TEXT NOT NULL,
                        details_json TEXT DEFAULT '{}',
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE IF NOT EXISTS update_state(
                        key TEXT PRIMARY KEY,
                        value_json TEXT,
                        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                    );
                    """)
                    cols=[r[1] for r in c.execute("PRAGMA table_info(saved_reports)").fetchall()]
                    if 'project_json' not in cols: c.execute("ALTER TABLE saved_reports ADD COLUMN project_json TEXT")
                    pcols=[r[1] for r in c.execute("PRAGMA table_info(projects)").fetchall()]
                    if 'app_theme' not in pcols: c.execute("ALTER TABLE projects ADD COLUMN app_theme TEXT DEFAULT 'vtab'")
                    if 'app_accent' not in pcols: c.execute("ALTER TABLE projects ADD COLUMN app_accent TEXT DEFAULT '#2563eb'")
                    if 'security_json' not in pcols: c.execute("ALTER TABLE projects ADD COLUMN security_json TEXT DEFAULT '{\"roles\":[],\"activeRoleId\":null}'")
                    if 'ui_density' not in pcols: c.execute("ALTER TABLE projects ADD COLUMN ui_density TEXT DEFAULT 'comfortable'")
                    if 'data_sources_json' not in pcols: c.execute("ALTER TABLE projects ADD COLUMN data_sources_json TEXT DEFAULT '[]'")
                    if 'app_preferences_json' not in pcols: c.execute("ALTER TABLE projects ADD COLUMN app_preferences_json TEXT DEFAULT '{}'")
                    ucols=[r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()]
                    if 'password_hash' not in ucols: c.execute("ALTER TABLE users ADD COLUMN password_hash TEXT")
                    if 'password_salt' not in ucols: c.execute("ALTER TABLE users ADD COLUMN password_salt TEXT")
                    # Secure first-run bootstrap. A generic administrator is created only
                    # when the installation has no users. The password is PBKDF2-hashed,
                    # never stored in clear text. Administrators should change it after first login.
                    c.execute("INSERT INTO workspaces(id,name) VALUES('default','Default Workspace') ON CONFLICT(id) DO NOTHING")
                    user_count=c.execute('SELECT COUNT(*) FROM users').fetchone()[0]
                    if int(user_count or 0)==0:
                        admin_id='bootstrap-admin'
                        admin_email='admin@vtab.local'
                        admin_password='VTAB@Admin123!'
                        salt=base64.b64encode(secrets.token_bytes(16)).decode()
                        ph=hashlib.pbkdf2_hmac('sha256',admin_password.encode(),base64.b64decode(salt),200000).hex()
                        c.execute("INSERT INTO users(id,email,display_name,status,password_hash,password_salt) VALUES(?,?,?,?,?,?)",(admin_id,admin_email,'VTAB Administrator','active',ph,salt))
                        c.execute("INSERT INTO workspace_memberships(workspace_id,user_id,role) VALUES('default',?,'Admin')",(admin_id,))
                    # Login is enabled by default for both authoring and Workspace. Preserve
                    # any explicit administrator settings on upgrades.
                    existing_setting=c.execute("SELECT value_json FROM app_settings WHERE key='workspace_email'").fetchone()
                    if not existing_setting:
                        c.execute("INSERT INTO app_settings(key,value_json) VALUES('workspace_email',?)",(json.dumps({'requireWorkspaceLogin':True,'requireAuthoringLogin':True,'workspaceBaseUrl':'http://127.0.0.1:5228/?workspace=1'}),))
                    else:
                        cfg=json.loads(existing_setting['value_json'] or '{}')
                        changed=False
                        if 'requireWorkspaceLogin' not in cfg: cfg['requireWorkspaceLogin']=True;changed=True
                        if 'requireAuthoringLogin' not in cfg: cfg['requireAuthoringLogin']=True;changed=True
                        if changed:c.execute("UPDATE app_settings SET value_json=? WHERE key='workspace_email'",(json.dumps(cfg),))
                try: self.migrate_legacy_data()
                except Exception: pass
                return
            except sqlite3.OperationalError as exc:
                last=exc
                msg=str(exc).lower()
                if 'locked' not in msg and 'busy' not in msg:
                    raise
                time.sleep(0.25*(attempt+1))
        raise RuntimeError(f"Metadata database remained busy after retries: {last}")

    def backup_metadata(self):
        try:
            import shutil
            if not META.is_file() or META.stat().st_size == 0:
                return
            backup_dirs = []
            appdata = os.environ.get('APPDATA')
            localappdata = os.environ.get('LOCALAPPDATA')
            if appdata:
                backup_dirs.append(Path(appdata) / 'VTAB_Data_Backup')
            if localappdata:
                backup_dirs.append(Path(localappdata) / 'VTAB Reporting Studio' / 'backup')
            for bdir in backup_dirs:
                try:
                    bdir.mkdir(parents=True, exist_ok=True)
                    dest = bdir / 'studio_meta.db'
                    tmp = bdir / 'studio_meta.db.tmp'
                    shutil.copy2(META, tmp)
                    tmp.replace(dest)
                except Exception:
                    pass
        except Exception:
            pass

    def migrate_legacy_data(self):
        try:
            target_db = META.resolve()
        except Exception:
            target_db = META

        candidates = []
        appdata = os.environ.get('APPDATA')
        localappdata = os.environ.get('LOCALAPPDATA')
        userprofile = os.environ.get('USERPROFILE')

        if appdata:
            candidates.extend([
                Path(appdata) / 'VTAB_Data_Backup' / 'studio_meta.db',
                Path(appdata) / 'vtab-reporting-studio-web' / 'data' / 'data' / 'studio_meta.db',
                Path(appdata) / 'vtab-reporting-studio-web' / 'data' / 'studio_meta.db',
                Path(appdata) / 'com.vtabsquare.reportingstudio' / 'data' / 'studio_meta.db',
                Path(appdata) / 'com.vtabsquare.reportingstudio' / 'data' / 'data' / 'studio_meta.db',
                Path(appdata) / 'VTAB Reporting Studio' / 'data' / 'studio_meta.db',
                Path(appdata) / 'VTAB Reporting Studio' / 'data' / 'data' / 'studio_meta.db',
            ])
        if localappdata:
            candidates.extend([
                Path(localappdata) / 'VTAB Reporting Studio' / 'backup' / 'studio_meta.db',
                Path(localappdata) / 'VTAB Reporting Studio' / 'data' / 'studio_meta.db',
                Path(localappdata) / 'com.vtabsquare.reportingstudio' / 'data' / 'studio_meta.db',
            ])
        if userprofile:
            candidates.extend([
                Path(userprofile) / '.vtab' / 'studio_meta.db',
                Path(userprofile) / 'Documents' / 'VTAB Reporting Studio' / 'studio_meta.db',
            ])

        try:
            candidates.append(DATA.parent / 'studio_meta.db')
            candidates.append(DATA.parent.parent / 'data' / 'studio_meta.db')
            candidates.append(Path(__file__).resolve().parents[3] / 'data' / 'studio_meta.db')
            candidates.append(Path(__file__).resolve().parents[2] / 'data' / 'studio_meta.db')
        except Exception:
            pass

        seen_paths = set()
        for cand in candidates:
            try:
                cand_res = cand.resolve()
            except Exception:
                continue
            if cand_res in seen_paths or cand_res == target_db or not cand.is_file():
                continue
            seen_paths.add(cand_res)

            try:
                with sqlite3.connect(cand, timeout=5.0) as src_conn:
                    src_conn.row_factory = sqlite3.Row
                    has_reports = src_conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='saved_reports'").fetchone()
                    if has_reports:
                        src_cols = [col[1] for col in src_conn.execute("PRAGMA table_info(saved_reports)").fetchall()]
                        has_project_json = 'project_json' in src_cols
                        query = "SELECT id, name, report_json, " + ("project_json, " if has_project_json else "NULL as project_json, ") + "created_at, updated_at FROM saved_reports"
                        src_reports = src_conn.execute(query).fetchall()
                        with self.conn() as dest_conn:
                            for r in src_reports:
                                dest_conn.execute("""
                                    INSERT INTO saved_reports(id, name, report_json, project_json, created_at, updated_at)
                                    VALUES(?, ?, ?, ?, ?, ?)
                                    ON CONFLICT(id) DO UPDATE SET
                                        name = excluded.name,
                                        report_json = excluded.report_json,
                                        project_json = COALESCE(excluded.project_json, saved_reports.project_json),
                                        updated_at = MAX(saved_reports.updated_at, excluded.updated_at)
                                """, (r['id'], r['name'], r['report_json'], r['project_json'], r['created_at'], r['updated_at']))

                    has_projects = src_conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='projects'").fetchone()
                    if has_projects:
                        src_projects = src_conn.execute("SELECT * FROM projects WHERE id != 'current'").fetchall()
                        with self.conn() as dest_conn:
                            for p in src_projects:
                                dest_conn.execute("""
                                    INSERT INTO projects(id, name, app_theme, app_accent, ui_density, app_preferences_json, model_json, report_json, transform_json, security_json, data_sources_json, paginated_reports_json)
                                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    ON CONFLICT(id) DO NOTHING
                                """, (p['id'], p['name'], p['app_theme'], p['app_accent'], p['ui_density'], p['app_preferences_json'], p['model_json'], p['report_json'], p['transform_json'], p['security_json'], p['data_sources_json'], p['paginated_reports_json']))

                    has_conns = src_conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='connections'").fetchone()
                    if has_conns:
                        src_conns = src_conn.execute("SELECT * FROM connections").fetchall()
                        with self.conn() as dest_conn:
                            for c in src_conns:
                                dest_conn.execute("""
                                    INSERT INTO connections(id, name, type, config_json, created_at, updated_at)
                                    VALUES(?, ?, ?, ?, ?, ?)
                                    ON CONFLICT(id) DO NOTHING
                                """, (c['id'], c['name'], c['type'], c['config_json'], c['created_at'], c['updated_at']))

                src_columnar = cand.parent / 'columnar'
                dest_columnar = DATA / 'columnar'
                if src_columnar.is_dir():
                    dest_columnar.mkdir(parents=True, exist_ok=True)
                    import shutil
                    for pf in src_columnar.glob('*.parquet'):
                        target_pf = dest_columnar / pf.name
                        if not target_pf.exists() and pf.stat().st_size > 0:
                            try:
                                shutil.copy2(pf, target_pf)
                            except Exception:
                                pass
            except Exception:
                continue

        self.backup_metadata()

    def get_project(self,pid='current'):
        with self.conn() as c:
            r=c.execute('SELECT * FROM projects WHERE id=?',(pid,)).fetchone()
            if not r:return None
            d=dict(r)
            for k in ['model_json','report_json','transform_json']:d[k[:-5]]=json.loads(d[k] or '{}')
            d['security']=json.loads(d.get('security_json') or '{"roles":[],"activeRoleId":null}')
            d['appTheme']=d.pop('app_theme',None) or 'vtab'
            d['appAccent']=d.pop('app_accent',None) or '#2563eb'
            d['uiDensity']=d.pop('ui_density',None) or 'comfortable'
            d['appPreferences']=json.loads(d.pop('app_preferences_json',None) or '{}')
            d['dataSources']=json.loads(d.pop('data_sources_json',None) or '[]')
            return d
    def save_project(self,p):
        p=strip_project_secrets(p)
        with self.conn() as c:
            c.execute("""INSERT INTO projects(id,name,app_theme,app_accent,ui_density,app_preferences_json,model_json,report_json,transform_json,security_json,data_sources_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name,app_theme=excluded.app_theme,app_accent=excluded.app_accent,ui_density=excluded.ui_density,app_preferences_json=excluded.app_preferences_json,model_json=excluded.model_json,report_json=excluded.report_json,transform_json=excluded.transform_json,security_json=excluded.security_json,data_sources_json=excluded.data_sources_json""",
            (p['id'],p['name'],p.get('appTheme','vtab'),p.get('appAccent','#2563eb'),p.get('uiDensity','comfortable'),json.dumps(p.get('appPreferences',{})),json.dumps(p.get('model',{})),json.dumps(p.get('report',{})),json.dumps(p.get('transform',{})),json.dumps(p.get('security',{'roles':[],'activeRoleId':None})),json.dumps(p.get('dataSources') or [])))
    def list_reports(self):
        with self.conn() as c:
            rows=c.execute('SELECT id,name,report_json,project_json,created_at,updated_at FROM saved_reports ORDER BY datetime(updated_at) DESC,name').fetchall();out=[]
            for r in rows:
                d=dict(r); report=json.loads(d.pop('report_json')); raw=d.pop('project_json',None); project=json.loads(raw) if raw else None; pages=report.get('pages',[])
                d.update(pages=len(pages),visuals=sum(len(p.get('visuals',[])) for p in pages),tables=len((project or {}).get('model',{}).get('tables',{})),queries=len((project or {}).get('transform',{}).get('queries',[])),report=report);out.append(d)
            return out
    def get_report(self,report_id):
        with self.conn() as c:
            r=c.execute('SELECT * FROM saved_reports WHERE id=?',(report_id,)).fetchone()
            if not r:return None
            d=dict(r);d['report']=json.loads(d.pop('report_json'));raw=d.pop('project_json',None);d['project']=json.loads(raw) if raw else None;return d
    def save_report(self,report,project=None):
        report_id=report.get('id') or uid();report['id']=report_id;name=(report.get('name') or 'Untitled Report').strip() or 'Untitled Report';report['name']=name;project_json=None
        if project is not None:
            snapshot=strip_project_secrets(json.loads(json.dumps(project)));snapshot['id']='current';snapshot['name']=name;snapshot['report']=report;project_json=json.dumps(snapshot)
        with self.conn() as c:
            c.execute("""INSERT INTO saved_reports(id,name,report_json,project_json,created_at,updated_at) VALUES(?,?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name,report_json=excluded.report_json,project_json=COALESCE(excluded.project_json,saved_reports.project_json),updated_at=CURRENT_TIMESTAMP""",
            (report_id,name,json.dumps(report),project_json))
        self.backup_metadata(); return self.get_report(report_id)
    def delete_report(self,report_id):
        with self.conn() as c:c.execute('DELETE FROM saved_reports WHERE id=?',(report_id,))
    def duplicate_report(self,report_id):
        source=self.get_report(report_id)
        if not source:return None
        report=json.loads(json.dumps(source['report']));report['id']=uid();report['name']=(report.get('name') or 'Report')+' Copy';project=json.loads(json.dumps(source.get('project'))) if source.get('project') else None
        if project:
            project['id']='current';project['name']=report['name'];project['report']=report
            if project.get('model'):project['model']['id']=uid();project['model']['name']=report['name']+' Unified Data Model'
        return self.save_report(report,project)
    def rename_report(self,report_id,name):
        item=self.get_report(report_id)
        if not item:return None
        report=item['report'];report['name']=name;project=item.get('project')
        if project:project['name']=name;project['report']=report
        return self.save_report(report,project)
    def ensure_report_snapshot(self,report,project=None):
        if report and report.get('id') and not self.get_report(report['id']):self.save_report(report,project)
    def publish_project(self,project):
        snapshot=strip_project_secrets(json.loads(json.dumps(project))); report=snapshot.get('report') or {}; rid=report.get('id') or uid(); report['id']=rid
        name=(report.get('name') or snapshot.get('name') or 'Untitled Report').strip() or 'Untitled Report'; report['name']=name; snapshot['report']=report; snapshot['name']=name
        with self.conn() as c:
            c.execute("""INSERT INTO published_reports(id,name,project_json,published_at,updated_at) VALUES(?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name,project_json=excluded.project_json,updated_at=CURRENT_TIMESTAMP""",(rid,name,json.dumps(snapshot)))
        return self.get_published(rid)
    def list_published(self):
        with self.conn() as c:
            rows=c.execute('SELECT id,name,project_json,published_at,updated_at FROM published_reports ORDER BY datetime(updated_at) DESC,name').fetchall();out=[]
            for r in rows:
                d=dict(r);p=json.loads(d.pop('project_json'));pages=p.get('report',{}).get('pages',[]);d.update(pages=len(pages),visuals=sum(len(x.get('visuals',[])) for x in pages),project=p);out.append(d)
            return out
    def get_published(self,report_id):
        with self.conn() as c:
            r=c.execute('SELECT * FROM published_reports WHERE id=?',(report_id,)).fetchone()
            if not r:return None
            d=dict(r);d['project']=json.loads(d.pop('project_json'));return d
    def unpublish(self,report_id):
        with self.conn() as c:c.execute('DELETE FROM published_reports WHERE id=?',(report_id,))
    def log(self,action,details):
        with self.conn() as c:c.execute('INSERT INTO audit(id,action,details_json) VALUES(?,?,?)',(uid(),action,json.dumps(details)))
    def audits(self):
        with self.conn() as c:return [dict(r) for r in c.execute('SELECT * FROM audit ORDER BY created_at DESC LIMIT 100')]

    def get_map_geocode(self,query_key):
        with self.conn() as c:
            row=c.execute('SELECT * FROM map_geocode_cache WHERE query_key=?',(query_key,)).fetchone()
            if not row:return None
            item=dict(row);item['candidates']=json.loads(item.pop('candidates_json',None) or '[]');return item

    def save_map_geocode(self,item):
        with self.conn() as c:
            c.execute("""INSERT INTO map_geocode_cache(query_key,query_text,status,latitude,longitude,display_name,candidates_json,updated_at)
            VALUES(?,?,?,?,?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(query_key) DO UPDATE SET query_text=excluded.query_text,status=excluded.status,latitude=excluded.latitude,longitude=excluded.longitude,display_name=excluded.display_name,candidates_json=excluded.candidates_json,updated_at=CURRENT_TIMESTAMP""",
            (item['query_key'],item['query_text'],item['status'],item.get('latitude'),item.get('longitude'),item.get('display_name'),json.dumps(item.get('candidates',[]))))

    def list_users(self):
        with self.conn() as c:
            rows=c.execute("SELECT u.*,m.workspace_id,m.role,w.name workspace_name FROM users u LEFT JOIN workspace_memberships m ON m.user_id=u.id LEFT JOIN workspaces w ON w.id=m.workspace_id ORDER BY u.display_name,u.email").fetchall()
            return [dict(r) for r in rows]
    def save_user(self,user):
        user_id=user.get('id') or uid(); email=(user.get('email') or '').strip().lower(); name=(user.get('displayName') or user.get('display_name') or '').strip() or email; status=user.get('status','active'); role=user.get('role','Viewer'); workspace_id=user.get('workspaceId') or 'default'; password=user.get('password') or ''
        if not email: raise ValueError('Email is required.')
        with self.conn() as c:
            c.execute("INSERT INTO workspaces(id,name) VALUES('default','Default Workspace') ON CONFLICT(id) DO NOTHING")
            
            existing=c.execute('SELECT password_hash,password_salt FROM users WHERE id=?',(user_id,)).fetchone()
            ph=existing['password_hash'] if existing else None; ps=existing['password_salt'] if existing else None
            if password:
                ps=base64.b64encode(secrets.token_bytes(16)).decode();ph=hashlib.pbkdf2_hmac('sha256',password.encode(),base64.b64decode(ps),200000).hex()
            c.execute("INSERT INTO users(id,email,display_name,status,password_hash,password_salt,created_at,updated_at) VALUES(?,?,?,?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP) ON CONFLICT(id) DO UPDATE SET email=excluded.email,display_name=excluded.display_name,status=excluded.status,password_hash=COALESCE(excluded.password_hash,users.password_hash),password_salt=COALESCE(excluded.password_salt,users.password_salt),updated_at=CURRENT_TIMESTAMP",(user_id,email,name,status,ph,ps))
            c.execute("INSERT INTO workspace_memberships(workspace_id,user_id,role) VALUES(?,?,?) ON CONFLICT(workspace_id,user_id) DO UPDATE SET role=excluded.role",(workspace_id,user_id,role))
        return next((x for x in self.list_users() if x['id']==user_id),None)
    def delete_user(self,user_id):
        with self.conn() as c:
            c.execute('DELETE FROM workspace_memberships WHERE user_id=?',(user_id,));c.execute('DELETE FROM users WHERE id=?',(user_id,))
    def list_connections(self):
        with self.conn() as c:
            out=[]
            for r in c.execute('SELECT * FROM connections ORDER BY name').fetchall():
                d=dict(r); d['config']=mask_sensitive_config(_unprotect_config(json.loads(d.pop('config_json') or '{}')));out.append(d)
            return out
    def get_connection(self,connection_id):
        with self.conn() as c:
            r=c.execute('SELECT * FROM connections WHERE id=?',(connection_id,)).fetchone()
            if not r:return None
            d=dict(r);d['config']=_unprotect_config(json.loads(d.pop('config_json') or '{}'));return d
    def save_connection(self,item):
        cid=item.get('id') or uid(); name=(item.get('name') or 'Connection').strip(); typ=item.get('type') or 'demo'; cfg=dict(item.get('config') or {})
        existing=self.get_connection(cid)
        if existing:
            cfg=restore_masked_config(cfg,existing.get('config',{}))
        with self.conn() as c:
            c.execute("INSERT INTO connections(id,name,type,config_json,created_at,updated_at) VALUES(?,?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP) ON CONFLICT(id) DO UPDATE SET name=excluded.name,type=excluded.type,config_json=excluded.config_json,updated_at=CURRENT_TIMESTAMP",(cid,name,typ,json.dumps(_protect_config(cfg))))
        return self.get_connection(cid)
    def delete_connection(self,cid):
        with self.conn() as c:c.execute('DELETE FROM connections WHERE id=?',(cid,))
    def get_setting(self,key,default=None):
        with self.conn() as c:
            r=c.execute('SELECT value_json FROM app_settings WHERE key=?',(key,)).fetchone()
            return json.loads(r['value_json']) if r else default
    def set_setting(self,key,value):
        with self.conn() as c:c.execute('INSERT INTO app_settings(key,value_json) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json',(key,json.dumps(value)))

    def authenticate(self,email,password):
        with self.conn() as c:
            r=c.execute("SELECT * FROM users WHERE lower(email)=lower(?) AND status='active'",((email or '').strip(),)).fetchone()
            if not r or not r['password_hash'] or not r['password_salt']: return None
            calc=hashlib.pbkdf2_hmac('sha256',(password or '').encode(),base64.b64decode(r['password_salt']),200000).hex()
            if not secrets.compare_digest(calc,r['password_hash']):return None
            memberships=c.execute('SELECT m.workspace_id,m.role,w.name workspace_name FROM workspace_memberships m LEFT JOIN workspaces w ON w.id=m.workspace_id WHERE m.user_id=?',(r['id'],)).fetchall()
            return {'id':r['id'],'email':r['email'],'displayName':r['display_name'],'memberships':[dict(x) for x in memberships]}
    def create_session(self,user_id,hours=12):
        token=secrets.token_urlsafe(32);expires=int(time.time()+hours*3600)
        with self.conn() as c:c.execute('INSERT INTO sessions(token,user_id,expires_at) VALUES(?,?,?)',(token,user_id,expires))
        return token
    def session_user(self,token):
        if not token:return None
        with self.conn() as c:
            r=c.execute("SELECT s.token,s.expires_at,u.id,u.email,u.display_name,u.status FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=?",(token,)).fetchone()
            if not r or r['expires_at']<int(time.time()) or r['status']!='active':return None
            memberships=c.execute('SELECT m.workspace_id,m.role,w.name workspace_name FROM workspace_memberships m LEFT JOIN workspaces w ON w.id=m.workspace_id WHERE m.user_id=?',(r['id'],)).fetchall()
            return {'id':r['id'],'email':r['email'],'displayName':r['display_name'],'memberships':[dict(x) for x in memberships]}

    def create_support_request(self, data: dict) -> dict:
        req_id = data.get('id') or str(uuid.uuid4())
        from datetime import datetime, timezone
        prefix = datetime.now(timezone.utc).strftime("SR-%Y%m%d")
        req_num = data.get('request_number')
        with self.conn() as c:
            if not req_num:
                count = c.execute("SELECT COUNT(*) FROM support_requests WHERE request_number LIKE ?", (f"{prefix}%",)).fetchone()[0]
                req_num = f"{prefix}-{count + 1:04d}"
            c.execute("""
                INSERT INTO support_requests(
                    id, request_number, issue_title, description, service, severity, status,
                    owner_email, owner_id, workspace_id, workspace_name, report_id, report_name,
                    admin_email, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """, (
                req_id, req_num,
                str(data.get('issue_title') or '').strip()[:300],
                str(data.get('description') or '').strip(),
                str(data.get('service') or 'Reporting Services'),
                str(data.get('severity') or 'Medium'),
                str(data.get('status') or 'Open'),
                str(data.get('owner_email') or '').strip().lower(),
                data.get('owner_id'),
                data.get('workspace_id'),
                data.get('workspace_name'),
                data.get('report_id'),
                data.get('report_name'),
                str(data.get('admin_email') or '').strip().lower()
            ))
        return self.get_support_request(req_id)

    def get_support_request(self, req_id: str) -> dict | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM support_requests WHERE id = ? OR request_number = ?", (req_id, req_id)).fetchone()
            return dict(r) if r else None

    def list_support_requests(self, owner_email: str | None = None, status: str | None = None) -> list[dict]:
        query = "SELECT * FROM support_requests WHERE 1=1"
        params = []
        if owner_email:
            query += " AND lower(owner_email) = lower(?)"
            params.append(owner_email.strip())
        if status:
            if status.lower() == 'open':
                query += " AND lower(status) in ('open', 'in progress', 'pending')"
            elif status.lower() == 'closed':
                query += " AND lower(status) in ('closed', 'resolved')"
            else:
                query += " AND lower(status) = lower(?)"
                params.append(status.strip())
        query += " ORDER BY created_at DESC"
        with self.conn() as c:
            return [dict(r) for r in c.execute(query, params).fetchall()]

    def update_support_request_status(self, req_id: str, status: str, admin_notes: str | None = None) -> dict | None:
        with self.conn() as c:
            existing = c.execute("SELECT id FROM support_requests WHERE id = ? OR request_number = ?", (req_id, req_id)).fetchone()
            if not existing:
                return None
            actual_id = existing[0]
            c.execute(
                "UPDATE support_requests SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (status.strip(), actual_id)
            )
        return self.get_support_request(actual_id)

    def record_update_event(self, event_type: str, deployment_id: str | None, version: str, status: str, details: dict | None = None) -> dict:
        import uuid
        event_id = str(uuid.uuid4())
        details_json = json.dumps(details or {})
        with self.conn() as c:
            c.execute(
                "INSERT INTO update_history(id, event_type, deployment_id, version, status, details_json) VALUES(?,?,?,?,?,?)",
                (event_id, event_type, deployment_id, version, status, details_json)
            )
        return {"id": event_id, "event_type": event_type, "deployment_id": deployment_id, "version": version, "status": status, "details": details or {}}

    def list_update_history(self, limit: int = 50) -> list[dict]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM update_history ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            result = []
            for r in rows:
                item = dict(r)
                try:
                    item["details"] = json.loads(item.get("details_json") or "{}")
                except Exception:
                    item["details"] = {}
                result.append(item)
            return result

    def set_update_state(self, key: str, value: any) -> None:
        with self.conn() as c:
            c.execute(
                "INSERT INTO update_state(key, value_json, updated_at) VALUES(?,?,CURRENT_TIMESTAMP) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=CURRENT_TIMESTAMP",
                (key, json.dumps(value))
            )

    def get_update_state(self, key: str, default: any = None) -> any:
        with self.conn() as c:
            row = c.execute("SELECT value_json FROM update_state WHERE key=?", (key,)).fetchone()
            if not row or row[0] is None:
                return default
            try:
                return json.loads(row[0])
            except Exception:
                return default

