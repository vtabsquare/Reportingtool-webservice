from __future__ import annotations
import base64, importlib, io, json, os, re, tempfile, urllib.error, urllib.parse, urllib.request, ipaddress, socket
import xml.etree.ElementTree as ET
from pathlib import Path
import pandas as pd
from .local_engine import metadata as local_metadata, write_dataframe, import_path, parquet_path
from .storage import _clean_url, _is_secret_key

def safe_table_name(name:str)->str:
    stem=Path(name).stem
    stem=re.sub(r'[^A-Za-z0-9_]+','_',stem).strip('_') or 'ImportedData'
    if stem[0].isdigit():stem='T_'+stem
    return 'Imported_'+stem[:70]

def refresh_table_name(target_table:str|None,fallback:str)->str:
    """Keep the existing physical table on refresh; otherwise use the import name."""
    target=re.sub(r'[^A-Za-z0-9_]+','_',str(target_table or '')).strip('_')
    if not target:return fallback
    return ('T_'+target if target[0].isdigit() else target)[:80]

def stage_table_name(table:str,stage_version:str|None)->str:
    """Name of the side-by-side copy a refresh loads before it is activated."""
    version=re.sub(r'[^A-Za-z0-9]+','',str(stage_version or ''))[:12]
    return f'{table}__stage_{version}' if version else table

def stage_file_path(target_table:str,stage_version:str|None=None)->Path:
    return parquet_path(stage_table_name(refresh_table_name(target_table,'ImportedData'),stage_version))

def _physical_table(fallback:str,target_table:str|None,stage_version:str|None)->str:
    return stage_table_name(refresh_table_name(target_table,fallback),stage_version)

def _store_frame(df:pd.DataFrame,table:str,source_type:str,display:str|None=None):
    rows=write_dataframe(df,table,None,'managed')
    meta=next(x for x in local_metadata() if x['name']==table)
    return {'ok':True,'table':table,'rows':rows,'columns':[str(c) for c in df.columns],'metadata':meta,'storage':meta.get('storage'),'sourceType':source_type,'displayName':friendly_table_name(display or table)}

def friendly_table_name(name:str)->str:
    """Return a concise semantic/display name without changing the physical table id.

    File imports keep a stable physical name such as ``Imported_SalesData_1000``.
    Authoring panes should show the business-facing name instead.  Large trailing
    record-count suffixes are removed only when they look like generated test/file
    counts (three or more digits), while normal business digits such as FY24 remain.
    """
    raw=Path(str(name or 'Table')).stem
    raw=re.sub(r'^(Imported_|ETL_)+','',raw,flags=re.I)
    raw=re.sub(r'[^A-Za-z0-9_ ]+','_',raw)
    raw=re.sub(r'[_ ]+\d{3,}$','',raw).strip(' _') or 'Table'
    # Keep identifiers compact and predictable for DAX/model display while preserving case.
    raw=re.sub(r'_+','_',raw)
    if raw[0].isdigit():raw='T_'+raw
    return raw[:48]

def demo_metadata():
    return local_metadata()

def workbook_sheets(path:Path):
    """Return workbook sheet info (name and column count) without importing data."""
    ext=path.suffix.lower()
    if ext not in ('.xlsx','.xls'):
        raise ValueError('Sheet discovery is available only for XLSX and XLS files.')
    engine='xlrd' if ext=='.xls' else 'openpyxl'
    out = []
    with pd.ExcelFile(path,engine=engine) as book:
        for x in book.sheet_names:
            try:
                df = pd.read_excel(book, sheet_name=x, nrows=0)
                out.append({'name': str(x), 'cols': len(df.columns), 'fields': [str(c) for c in df.columns]})
            except Exception:
                out.append({'name': str(x), 'cols': 0, 'fields': []})
    return out

def _json_records(payload,record_path:str|None=None):
    for part in [item for item in str(record_path or '').strip().split('.') if item]:
        try:payload=payload[int(part)] if isinstance(payload,list) else payload[part]
        except (KeyError,IndexError,ValueError,TypeError):raise ValueError(f'Record path "{record_path}" was not found in the JSON response.') from None
    if isinstance(payload,list):return payload
    if isinstance(payload,dict):
        list_values=[v for v in payload.values() if isinstance(v,list)]
        return list_values[0] if len(list_values)==1 else [payload]
    return [{'value':payload}]

def _records_frame(records):
    """Flatten nested records; arrays remain readable as JSON text."""
    frame=pd.json_normalize([item if isinstance(item,dict) else {'value':item} for item in records],sep='.')
    for column in frame.columns:
        frame[column]=frame[column].map(lambda value:json.dumps(value,ensure_ascii=False,default=str) if isinstance(value,(dict,list)) else value)
    return frame

def _uniform_columns(frame:pd.DataFrame)->pd.DataFrame:
    """Documents may mix types in one field; Parquet columns cannot."""
    for position,dtype in enumerate(frame.dtypes):
        if dtype!=object:continue
        column=frame.iloc[:,position]
        kinds={type(v) for v in column if v is not None and v==v}
        if len(kinds)>1 and not kinds<={int,float}:
            frame.isetitem(position,column.map(lambda v:None if v is None or v!=v else str(v)))
    return frame

def _json_frame(path:Path,record_path:str|None=None,lines:bool=False):
    """Normalize JSON/JSONL records, including nested objects and arrays."""
    with path.open('r',encoding='utf-8-sig') as handle:
        if lines or path.suffix.lower()=='.jsonl':records=[json.loads(line) for line in handle if line.strip()]
        else:records=_json_records(json.load(handle),record_path)
    return _records_frame(records)

def _xml_frame(path:Path):
    """Flatten common repeated-record XML while retaining attributes."""
    root=ET.parse(path).getroot()
    children=list(root)
    if not children:
        return pd.DataFrame([{'value':(root.text or '').strip(),**{f'@{k}':v for k,v in root.attrib.items()}}])
    counts={}
    for child in children:
        tag=child.tag.split('}')[-1];counts[tag]=counts.get(tag,0)+1
    repeated=max(counts,key=counts.get)
    records=[child for child in children if child.tag.split('}')[-1]==repeated]
    if len(records)==1 and list(records[0]): records=list(records[0])
    def flatten(node,prefix='',out=None):
        out={} if out is None else out
        for key,value in node.attrib.items():out[f'{prefix}@{key}']=value
        grouped={}
        for child in list(node):grouped.setdefault(child.tag.split('}')[-1],[]).append(child)
        for tag,nodes in grouped.items():
            key=f'{prefix}{tag}'
            if len(nodes)>1:
                out[key]=json.dumps([flatten(n,'',{}) if list(n) or n.attrib else (n.text or '').strip() for n in nodes],ensure_ascii=False)
            else:
                child=nodes[0]
                if list(child) or child.attrib:flatten(child,key+'.',out)
                else:out[key]=(child.text or '').strip()
        if not grouped and (node.text or '').strip():out[prefix.rstrip('.') or 'value']=(node.text or '').strip()
        return out
    return pd.DataFrame([flatten(node) for node in records])

def import_file_path(filename:str,path:Path,sheet:str|None=None,source_bytes:int|None=None,stage_version:str|None=None,target_table:str|None=None):
    ext=Path(filename).suffix.lower()
    table=_physical_table(safe_table_name(f"{Path(filename).stem}_{sheet}" if sheet else filename),target_table,stage_version)
    if ext in ('.csv','.tsv','.txt','.parquet'):
        rows=import_path(path,table,source_bytes)
        meta=next(x for x in local_metadata() if x['name']==table)
        return {'ok':True,'table':table,'rows':rows,'columns':[c['name'] for c in meta['columns']],'metadata':meta,'storage':meta.get('storage'),'sourceType':'file','displayName':friendly_table_name(table)}
    if ext in ('.json','.jsonl'):
        df=_json_frame(path)
        rows=write_dataframe(df,table,source_bytes or path.stat().st_size,'managed')
        meta=next(x for x in local_metadata() if x['name']==table)
        return {'ok':True,'table':table,'rows':rows,'columns':[str(c) for c in df.columns],'metadata':meta,'storage':meta.get('storage'),'sourceType':'file','displayName':friendly_table_name(table)}
    if ext in ('.xlsx','.xls'):
        engine='xlrd' if ext=='.xls' else 'openpyxl'
        sheets_info=workbook_sheets(path)
        sheet_names=[s['name'] for s in sheets_info]
        selected=sheet if sheet in sheet_names else sheet_names[0]
        # Each worksheet must have its own durable physical id.  Older packaged
        # backends reused the workbook id and silently overwrote earlier sheets.
        table=_physical_table(safe_table_name(f"{Path(filename).stem}_{selected}"),target_table,stage_version)
        df=pd.read_excel(path,sheet_name=selected,engine=engine)
        rows=write_dataframe(df,table,source_bytes or path.stat().st_size,'managed')
        meta=next(x for x in local_metadata() if x['name']==table)
        return {'ok':True,'table':table,'rows':rows,'columns':[str(c) for c in df.columns],'metadata':meta,'storage':meta.get('storage'),'sourceType':'file','sheet':selected,'sheets':sheet_names,'displayName':friendly_table_name(selected)}
    if ext=='.xml':
        df=_xml_frame(path)
        rows=write_dataframe(df,table,source_bytes or path.stat().st_size,'managed')
        meta=next(x for x in local_metadata() if x['name']==table)
        return {'ok':True,'table':table,'rows':rows,'columns':[str(c) for c in df.columns],'metadata':meta,'storage':meta.get('storage'),'sourceType':'file','displayName':friendly_table_name(table)}
    raise ValueError('Supported file types are CSV, TSV/TXT, XLSX/XLS, JSON/JSONL, Parquet and XML.')

def import_file(filename:str,raw:bytes,sheet:str|None=None):
    suffix=Path(filename).suffix or '.csv'
    with tempfile.NamedTemporaryFile(delete=False,suffix=suffix) as f:
        f.write(raw);tmp=Path(f.name)
    try:return import_file_path(filename,tmp,sheet,len(raw))
    finally:
        try:tmp.unlink()
        except Exception:pass

def _google_sheet_csv(url:str):
    """Convert a normal Google Sheets URL to a public CSV export URL.

    Keep the worksheet gid only when the shared link actually contains one.
    Older code forced gid=0, but Google worksheet ids are not guaranteed to be 0.
    Links copied from Google can also place gid in the URL fragment (#gid=...).
    """
    if '/spreadsheets/d/' in url:
        m=re.search(r'/spreadsheets/d/([^/]+)',url)
        sid=m.group(1) if m else None
        parsed=urllib.parse.urlparse(url)
        query=urllib.parse.parse_qs(parsed.query)
        fragment=urllib.parse.parse_qs(parsed.fragment)
        gid=(query.get('gid') or fragment.get('gid') or [None])[0]
        if sid:
            export=f'https://docs.google.com/spreadsheets/d/{sid}/export?format=csv'
            if gid is not None and str(gid).strip():
                export+=f'&gid={urllib.parse.quote(str(gid).strip(),safe="")}'
            return export
    return url

def _validate_remote_url(url:str):
    """Block local/private-network SSRF by default for cloud/API imports."""
    parsed=urllib.parse.urlparse(url)
    if parsed.scheme not in ('https','http') or not parsed.hostname:
        raise ValueError('Only HTTP/HTTPS URLs are allowed.')
    if parsed.scheme!='https' and __import__('os').environ.get('VTAB_ALLOW_INSECURE_HTTP','0')!='1':
        raise ValueError('HTTPS is required for remote data sources. Set VTAB_ALLOW_INSECURE_HTTP=1 only for trusted development endpoints.')
    if __import__('os').environ.get('VTAB_ALLOW_PRIVATE_REMOTE','0')=='1':
        return
    try:
        infos=socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme=='https' else 80), type=socket.SOCK_STREAM)
        for info in infos:
            ip=ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                raise ValueError('Private, loopback, link-local and reserved network destinations are blocked for remote imports.')
    except socket.gaierror as exc:
        raise ValueError(f'Could not resolve remote host: {exc}')

_BLOCKED_HEADERS={'host','content-length','connection','transfer-encoding','expect','upgrade','proxy-authorization'}

def _parse_headers(value)->dict[str,str]:
    """Accept {name: value}, [{name, value}], JSON text or one "Name: value" per line."""
    if not value:return {}
    if isinstance(value,str):
        text=value.strip()
        if text[:1] in ('{','['):
            try:value=json.loads(text)
            except ValueError:raise ValueError('Custom headers must be valid JSON or one "Name: value" per line.') from None
        else:
            lines=[line.split(':',1) for line in text.splitlines() if line.strip()]
            if any(len(line)!=2 for line in lines):raise ValueError('Custom headers must use one "Name: value" per line.')
            value=dict(lines)
    if isinstance(value,list):value={(x.get('name') or x.get('key')):x.get('value') for x in value if isinstance(x,dict)}
    out={}
    for key,item in value.items():
        key=str(key or '').strip();item=str('' if item is None else item).strip()
        if not key:continue
        if not re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+",key) or '\r' in item or '\n' in item:raise ValueError(f'Custom header "{key[:40]}" is not valid.')
        if key.lower() in _BLOCKED_HEADERS:raise ValueError(f'Custom header "{key}" is controlled by VTAB and cannot be overridden.')
        out[key]=item
    return out

def _remote_request(url:str,access_token:str|None=None,extra_headers:dict|None=None):
    headers={'User-Agent':'VTAB-Reporting-Studio/4.2','Accept':'*/*'}
    for key,value in _parse_headers(extra_headers).items():
        existing=next((k for k in headers if k.lower()==key.lower()),key)
        headers[existing]=value
    if access_token and str(access_token).strip():
        headers={k:v for k,v in headers.items() if k.lower()!='authorization'}
        headers['Authorization']='Bearer '+str(access_token).strip()
    return urllib.request.Request(url,headers=headers)

class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Re-check every redirect and never forward credentials to another host."""
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        _validate_remote_url(newurl)
        new=super().redirect_request(req,fp,code,msg,headers,newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc.lower()!=urllib.parse.urlsplit(req.full_url).netloc.lower():
            new.headers={k:v for k,v in new.headers.items() if k.lower() in ('user-agent','accept')}
        return new

def _open_remote(request,timeout:int=60):
    """Open a validated remote request; error text never repeats the URL or headers."""
    _validate_remote_url(request.full_url)
    try:return urllib.request.build_opener(_SafeRedirect()).open(request,timeout=timeout)
    except urllib.error.HTTPError as exc:
        hint=' Check the credentials and their permissions.' if exc.code in (401,403) else ''
        raise ValueError(f'The remote source returned HTTP {exc.code} {exc.reason}.{hint}') from None
    except urllib.error.URLError as exc:
        raise ValueError(f'Unable to open the remote source: {exc.reason}') from None

def _first(options:dict,*keys):
    return next((options[k] for k in keys if options.get(k) not in (None,'',{},[])),None)

def _query_pairs(value)->list[tuple[str,str]]:
    if not value:return []
    if isinstance(value,str):
        text=value.strip()
        if text[:1] in ('{','['):
            try:value=json.loads(text)
            except ValueError:raise ValueError('Query parameters must be valid JSON or one "name=value" per line.') from None
        else:
            items=text.splitlines() if '\n' in text else text.lstrip('?').split('&')
            return [(k.strip(),v.strip()) for k,_,v in (item.partition('=') for item in items) if k.strip()]
    if isinstance(value,dict):return [(str(k),'' if v is None else str(v)) for k,v in value.items()]
    return [(str(x.get('name') or x.get('key')),'' if x.get('value') is None else str(x.get('value'))) for x in value if isinstance(x,dict) and (x.get('name') or x.get('key'))]

_WEB_FORMATS={'auto':'','json':'.json','csv':'.csv','xml':'.xml','excel':'.xlsx','xlsx':'.xlsx','parquet':'.parquet'}

def _web_request_settings(url:str,options:dict|None=None)->dict:
    """Resolve Web API options into one request description.

    Returns url, token, headers, suffix (forced format or ''), record_path,
    sheet and timeout.
    """
    nested=(options or {}).get('options')
    options={**(options or {}),**(nested if isinstance(nested,dict) else {})}
    base=str(url or _first(options,'baseUrl','base_url','url') or '').strip()
    if not base:raise ValueError('A Web API base URL is required.')
    parts=urllib.parse.urlsplit(base)
    path=str(_first(options,'relativePath','relative_path') or '').strip()
    if '://' in path or path.startswith(('//','\\')):
        raise ValueError('The relative path must not contain a host name. Put the full address in the base URL.')
    path,_,path_query=path.partition('?')
    pairs=urllib.parse.parse_qsl(parts.query,keep_blank_values=True)+urllib.parse.parse_qsl(path_query,keep_blank_values=True)
    extra=_query_pairs(_first(options,'queryParameters','query_parameters','queryParams','params'))
    key_name=str(_first(options,'apiKeyName','apiKeyParam','apiKeyParameter','apiKeyQueryParam') or '').strip()
    key_value=_first(options,'apiKeyValue','apiKey','api_key')
    if key_value:
        if not key_name:raise ValueError('Enter the API-key query parameter name (for example, api_key).')
        extra.append((key_name,str(key_value)))
    names={k for k,_ in extra}
    pairs=[(k,v) for k,v in pairs if k not in names]+extra
    full_path=parts.path
    if path:full_path=parts.path.rstrip('/')+'/'+urllib.parse.quote(path.lstrip('/'),safe="/%:@!$&'()*+,;=~-._")
    final=urllib.parse.urlunsplit((parts.scheme,parts.netloc,full_path,urllib.parse.urlencode(pairs),''))
    fmt=str(_first(options,'responseFormat','response_format','format') or 'auto').strip().lower()
    if fmt not in _WEB_FORMATS:raise ValueError('Response format must be Auto, JSON, CSV, XML, Excel or Parquet.')
    try:timeout=max(1,min(int(options.get('timeout') or 60),120))
    except (TypeError,ValueError):timeout=60
    return {'url':final,'token':_first(options,'bearerToken','accessToken','access_token','token'),
            'headers':_parse_headers(_first(options,'headers','customHeaders','requestHeaders')),
            'suffix':_WEB_FORMATS[fmt],'record_path':_first(options,'recordPath','record_path'),
            'sheet':_first(options,'sheet','sheetName'),'timeout':timeout}

_HTML_START=re.compile(rb'\s*(<!doctype html|<html)',re.I)

def _sniff_suffix(path:Path,ctype:str,name:str)->str:
    with path.open('rb') as handle:head=handle.read(2048)
    text=head.decode('utf-8','ignore').lstrip('﻿ \t\r\n')
    if head.startswith(b'PAR1'):return '.parquet'
    if head.startswith(b'PK\x03\x04'):return '.xlsx'
    if head.startswith(b'\xd0\xcf\x11\xe0'):return '.xls'
    if _HTML_START.match(text.encode()):
        raise ValueError('The source returned a web page instead of data. It may require sign-in, or the link may not be a direct download link.')
    known=Path(name).suffix.lower()
    if known in ('.csv','.tsv','.txt','.json','.jsonl','.xml'):return known
    if 'json' in ctype or text[:1] in ('{','['):return '.json'
    if 'xml' in ctype or text.startswith('<'):return '.xml'
    return '.csv'

def _frame_from_path(path:Path,suffix:str,sheet:str|None=None,record_path:str|None=None)->pd.DataFrame:
    if suffix in ('.json','.jsonl'):return _json_frame(path,record_path,suffix=='.jsonl')
    if suffix=='.xml':return _xml_frame(path)
    if suffix in ('.xlsx','.xls'):return pd.read_excel(path,sheet_name=sheet or 0,engine='xlrd' if suffix=='.xls' else 'openpyxl')
    if suffix=='.parquet':
        import duckdb
        con=duckdb.connect()
        try:return con.execute('SELECT * FROM read_parquet(?)',[path.as_posix()]).df()
        finally:con.close()
    if suffix=='.txt':return pd.read_csv(path,sep=None,engine='python',encoding='utf-8-sig')
    return pd.read_csv(path,sep='\t' if suffix=='.tsv' else ',',encoding='utf-8-sig')

STORAGE_SOURCE_TYPES=frozenset({'azure_blob','adls_gen2','s3','aws_s3','gcs'})
WEB_SOURCE_TYPES=frozenset({'web_api','web'})
FILE_SOURCE_TYPES=STORAGE_SOURCE_TYPES|{'sharepoint','onedrive','google_drive'}

def _cloud_request_settings(source_type:str,url:str,access_token:str|None,options:dict|None)->dict:
    if source_type in WEB_SOURCE_TYPES:
        settings=_web_request_settings(url,options)
        settings['token']=access_token or settings['token']
        return settings
    options=options or {}
    url=str(url or _first(options,'url','endpoint') or '').strip()
    if not url:raise ValueError('An HTTPS object or file URL is required.')
    token=access_token or _first(options,'bearerToken','accessToken','access_token','token')
    if source_type in ('sharepoint','onedrive'):url=_microsoft_download_url(source_type,url,token)
    headers=_parse_headers(options.get('headers'))
    if token and source_type in ('azure_blob','adls_gen2'):headers.setdefault('x-ms-version','2021-08-06')
    return {'url':url,'token':token,'headers':headers,'suffix':'','record_path':_first(options,'recordPath','record_path'),'sheet':_first(options,'sheet','sheetName'),'timeout':60}

def read_cloud_frame(source_type:str,url:str,access_token:str|None=None,options:dict|None=None)->pd.DataFrame:
    """Download a Web API response or cloud file into memory.

    Nothing is written to the local catalog, so concurrent report refreshes
    cannot overwrite each other's tables.
    """
    settings=_cloud_request_settings((source_type or '').lower(),url,access_token,options)
    max_bytes=int(os.environ.get('VTAB_MAX_REMOTE_MB','2048'))*1024*1024
    tmp=None;total=0
    try:
        with _open_remote(_remote_request(settings['url'],settings['token'],settings['headers']),settings['timeout']) as resp:
            ctype=(resp.headers.get('Content-Type') or '').lower()
            found=re.search(r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';]+)',resp.headers.get('Content-Disposition') or '',re.I)
            name=urllib.parse.unquote(found.group(1) if found else urllib.parse.urlsplit(settings['url']).path)
            with tempfile.NamedTemporaryFile(delete=False,suffix='.download') as handle:
                tmp=Path(handle.name)
                while True:
                    chunk=resp.read(8*1024*1024)
                    if not chunk:break
                    total+=len(chunk)
                    if total>max_bytes:raise ValueError(f'Remote source exceeds VTAB_MAX_REMOTE_MB ({max_bytes//1024//1024} MB).')
                    handle.write(chunk)
        if not total:raise ValueError('The remote source returned an empty response.')
        sniffed=_sniff_suffix(tmp,ctype,name)
        suffix='.xls' if settings['suffix']=='.xlsx' and sniffed=='.xls' else settings['suffix'] or sniffed
        try:frame=_frame_from_path(tmp,suffix,settings['sheet'],settings['record_path'])
        except Exception as exc:
            if str(exc).startswith('Record path'):raise
            raise ValueError(f'The response could not be read as {suffix.lstrip(".").upper()}: {exc}') from exc
        if not len(frame.columns):raise ValueError('The source returned no records.')
        return _uniform_columns(frame)
    finally:
        if tmp:
            try:tmp.unlink()
            except OSError:pass

def _microsoft_download_url(source_type:str,url:str,access_token:str|None):
    if 'graph.microsoft.com/' in url:return url
    if access_token and ('sharepoint.com/' in url or '1drv.ms/' in url or 'onedrive.live.com/' in url):
        encoded=base64.urlsafe_b64encode(url.encode()).decode().rstrip('=')
        return f'https://graph.microsoft.com/v1.0/shares/u!{encoded}/driveItem/content'
    return url

def list_google_sheets(url:str,access_token:str|None=None):
    """Return worksheet tab names from a Google Spreadsheet.
    With a token: calls the Sheets API for full metadata.
    Without a token: downloads the XLSX export and reads sheet names from the workbook."""
    match=re.search(r'/spreadsheets/d/([^/]+)',url)
    if not match:raise ValueError('Could not read the Google spreadsheet ID from the URL.')
    sid=match.group(1).split('/')[0].split('?')[0]
    if access_token:
        api_url=f'https://sheets.googleapis.com/v4/spreadsheets/{sid}?fields=sheets.properties'
        _validate_remote_url(api_url)
        with urllib.request.urlopen(_remote_request(api_url,access_token),timeout=30) as resp:
            payload=json.load(resp)
        sheets=payload.get('sheets') or []
        return [{'title':s['properties']['title'],'sheetId':s['properties']['sheetId'],'index':s['properties']['index']} for s in sheets]
    # No token: download the public XLSX export and read worksheet names via openpyxl
    export_url=f'https://docs.google.com/spreadsheets/d/{sid}/export?format=xlsx'
    _validate_remote_url(export_url)
    with urllib.request.urlopen(_remote_request(export_url),timeout=60) as resp:
        xlsx_data=resp.read()
    import openpyxl
    wb=openpyxl.load_workbook(io.BytesIO(xlsx_data),read_only=True,data_only=True)
    names=list(wb.sheetnames);wb.close()
    return [{'title':n,'sheetId':i,'index':i} for i,n in enumerate(names)]

def _download_public_xlsx(url:str)->bytes:
    """Download a public Google Sheet as XLSX bytes, respecting the size limit."""
    match=re.search(r'/spreadsheets/d/([^/]+)',url)
    if not match:raise ValueError('Could not read the Google spreadsheet ID from the URL.')
    sid=match.group(1).split('/')[0].split('?')[0]
    export_url=f'https://docs.google.com/spreadsheets/d/{sid}/export?format=xlsx'
    _validate_remote_url(export_url)
    max_bytes=int(os.environ.get('VTAB_MAX_REMOTE_MB','2048'))*1024*1024
    chunks=[];total=0
    with urllib.request.urlopen(_remote_request(export_url),timeout=60) as resp:
        while True:
            chunk=resp.read(8*1024*1024)
            if not chunk:break
            chunks.append(chunk);total+=len(chunk)
            if total>max_bytes:raise ValueError(f'Google Sheets export exceeds VTAB_MAX_REMOTE_MB ({max_bytes//1024//1024} MB).')
    return b''.join(chunks)

def _build_sheet_range(sheet_title:str,col_range:str|None)->str:
    """Prefix column range with sheet title. If col_range already contains '!', return as-is."""
    col_range=(col_range or 'A:ZZ').strip()
    if '!' in col_range:return col_range
    # Escape sheet title for Sheets API (wrap in single quotes if needed)
    safe_title=sheet_title.replace("'","''")
    return f"'{safe_title}'!{col_range}"

def resolve_source_url(mapped:str|None,saved:str|None)->str:
    """Choose the table URL, restoring the private signature kept with the credentials."""
    mapped=str(mapped or '').strip();saved=str(saved or '').strip()
    if not mapped or not saved:return mapped or saved
    if mapped==saved or mapped==_clean_url(saved):return saved
    a,b=urllib.parse.urlsplit(mapped),urllib.parse.urlsplit(saved)
    # An Azure container SAS is valid for every file in that container.
    if not a.query and a.netloc==b.netloc and a.path.split('/')[1:2]==b.path.split('/')[1:2] and 'sig' in dict(urllib.parse.parse_qsl(b.query)):
        return urllib.parse.urlunsplit((a.scheme,a.netloc,a.path,b.query,''))
    return mapped

def import_cloud(source_type:str,url:str,name:str|None=None,access_token:str|None=None,sheet_range:str|None=None,stage_version:str|None=None,target_table:str|None=None,options:dict|None=None):
    source_type=(source_type or '').lower()
    if source_type in WEB_SOURCE_TYPES|STORAGE_SOURCE_TYPES:
        frame=read_cloud_frame(source_type,url,access_token,options)
        fallback=safe_table_name(name or Path(urllib.parse.urlsplit(url or '').path).name or ('WebAPI' if source_type in WEB_SOURCE_TYPES else 'CloudData'))
        return _store_frame(frame,_physical_table(fallback,target_table,stage_version),'cloud',fallback)
    if source_type=='google_sheets' and access_token and '/spreadsheets/d/' in url:
        match=re.search(r'/spreadsheets/d/([^/]+)',url)
        if not match:raise ValueError('Could not read the Google spreadsheet ID from the URL.')
        # Build a well-formed range: if sheet_range already has '!', use as-is;
        # otherwise default to first sheet prefix to avoid the 400 Bad Request.
        raw_range=sheet_range or 'A:ZZ'
        if '!' not in raw_range:
            # Fetch first sheet name to produce a valid prefixed range
            try:
                first=list_google_sheets(url,access_token)
                if first and not first[0].get('fallback'):
                    raw_range=_build_sheet_range(first[0]['title'],raw_range)
            except Exception:
                pass  # If metadata fetch fails, try without prefix (may still 400)
        cell_range=urllib.parse.quote(raw_range,safe='!:$')
        api_url=f'https://sheets.googleapis.com/v4/spreadsheets/{match.group(1)}/values/{cell_range}?majorDimension=ROWS'
        _validate_remote_url(api_url)
        with urllib.request.urlopen(_remote_request(api_url,access_token),timeout=60) as resp:
            payload=json.load(resp)
        values=payload.get('values') or []
        if not values:raise ValueError('Google Sheets returned no cells for the selected range.')
        headers=[str(x) or f'Column_{i+1}' for i,x in enumerate(values[0])]
        rows=[list(row)+[None]*(len(headers)-len(row)) for row in values[1:]]
        df=pd.DataFrame([row[:len(headers)] for row in rows],columns=headers)
        table=_physical_table(safe_table_name(name or 'GoogleSheet'),target_table,stage_version)
        count=write_dataframe(df,table,None,'managed')
        meta=next(x for x in local_metadata() if x['name']==table)
        return {'ok':True,'table':table,'rows':count,'columns':headers,'metadata':meta,'storage':meta.get('storage'),'sourceType':'cloud','displayName':friendly_table_name(table)}
    # Public Google Sheet with a specific named sheet: download XLSX and read that sheet
    if source_type=='google_sheets' and not access_token and '/spreadsheets/d/' in url and sheet_range and '!' in sheet_range:
        sheet_name=sheet_range.split('!')[0].strip("' ")
        xlsx_data=_download_public_xlsx(url)
        df=pd.read_excel(io.BytesIO(xlsx_data),sheet_name=sheet_name,engine='openpyxl')
        table=_physical_table(safe_table_name(name or sheet_name or 'GoogleSheet'),target_table,stage_version)
        count=write_dataframe(df,table,None,'managed')
        meta=next(x for x in local_metadata() if x['name']==table)
        return {'ok':True,'table':table,'rows':count,'columns':list(df.columns),'metadata':meta,'storage':meta.get('storage'),'sourceType':'cloud','displayName':friendly_table_name(table)}
    if source_type=='google_sheets':url=_google_sheet_csv(url)
    if source_type in ('sharepoint','onedrive'):url=_microsoft_download_url(source_type,url,access_token)
    with _open_remote(_remote_request(url,access_token)) as resp:
        ctype=(resp.headers.get('Content-Type') or '').lower()
        disposition=resp.headers.get('Content-Disposition') or ''
        file_match=re.search(r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';]+)',disposition,re.I)
        remote_name=urllib.parse.unquote(file_match.group(1)) if file_match else ''
        suffix=Path(remote_name).suffix.lower()
        if not suffix:suffix='.json' if 'json' in ctype else '.xlsx' if 'spreadsheet' in ctype or 'excel' in ctype else '.parquet' if 'parquet' in ctype else '.xml' if 'xml' in ctype else '.csv'
        filename=name or ('GoogleSheet'+suffix if source_type=='google_sheets' else 'CloudData'+suffix)
        if not Path(filename).suffix:filename+=suffix
        max_bytes=int(os.environ.get('VTAB_MAX_REMOTE_MB','2048'))*1024*1024
        with tempfile.NamedTemporaryFile(delete=False,suffix=suffix) as f:
            total=0
            while True:
                chunk=resp.read(8*1024*1024)
                if not chunk:break
                f.write(chunk);total+=len(chunk)
                if total>max_bytes:raise ValueError(f'Remote source exceeds VTAB_MAX_REMOTE_MB ({max_bytes//1024//1024} MB).')
            tmp=Path(f.name)
    try:
        result=import_file_path(filename,tmp,None,total,stage_version,target_table)
        # Override sourceType to 'cloud' for remote API/cloud imports
        result['sourceType']='cloud'
        return result
    finally:
        try:tmp.unlink()
        except Exception:pass

def _db_config(cfg:dict,typ:str):
    host=cfg.get('host') or cfg.get('server')
    database=cfg.get('database')
    if not host or not database:raise ValueError('Server/host and database are required.')
    return host,database

def _driver_error(label:str,requirement:str,exc:Exception):
    raise ValueError(f'{label} connector driver is unavailable. Install/package {requirement}. Details: {exc}') from exc

def _optional_import(module:str,package_hint:str):
    try:return importlib.import_module(module)
    except Exception as exc:_driver_error(module,package_hint,exc)

def _clean_db_error(exc:Exception,config:dict|None=None)->str:
    """Readable driver error with credentials removed (it is shown to users)."""
    text=str(exc).strip() or exc.__class__.__name__
    def secrets(value,hidden=False):
        if isinstance(value,dict):
            for k,v in value.items():yield from secrets(v,hidden or _is_secret_key(k))
        elif isinstance(value,list):
            for v in value:yield from secrets(v,hidden)
        elif hidden and isinstance(value,str) and len(value)>=4:yield value
    for value in sorted(set(secrets(config or {})),key=len,reverse=True):text=text.replace(value,'********')
    text=re.sub(r'(://[^:/@\s]+:)[^@\s]+@',r'\1********@',text)
    text=re.sub(r'(?i)\b(password|pwd|passwd|access[_ ]?token|token|api[_-]?key|secret)(\s*[=:]\s*)[^\s;,&]+',r'\1\2********',text)
    text=re.sub(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+','Bearer ********',text)
    text=re.sub(r'\s+',' ',text)
    return text if len(text)<=600 else text[:600]+'…'

def _is_loopback_host(host:str)->bool:
    value=str(host or '').strip().lower().strip('[]')
    if value=='localhost':
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _postgres_connect(cfg:dict):
    try:import psycopg
    except Exception as exc:_driver_error('PostgreSQL/Redshift','psycopg[binary]',exc)
    connection_string=str(cfg.get('connectionString') or '').strip()
    if connection_string:return psycopg.connect(connection_string,connect_timeout=15)
    host,database=_db_config(cfg,'postgresql')
    sslmode=str(cfg.get('sslmode') or 'prefer').strip().lower()
    # Local PostgreSQL installations commonly run without TLS.  Keep cloud/private
    # hosts strict when the user requires SSL, but allow libpq/psycopg to try SSL
    # and safely fall back to a non-SSL loopback connection for localhost only.
    if sslmode=='require' and _is_loopback_host(host):
        sslmode='prefer'
    return psycopg.connect(host=host,port=int(cfg.get('port') or 5432),dbname=database,user=cfg.get('user') or cfg.get('username'),password=cfg.get('password'),sslmode=sslmode,connect_timeout=15)

def _sqlserver_connection_string(cfg:dict)->str:
    connection_string=str(cfg.get('connectionString') or '').strip()
    if connection_string:return connection_string
    host,database=_db_config(cfg,'sqlserver')
    driver=cfg.get('driver') or 'ODBC Driver 18 for SQL Server'
    server=host+(f',{int(cfg["port"])}' if cfg.get('port') else '')
    auth='Trusted_Connection=yes' if cfg.get('trustedConnection') else f'UID={cfg.get("user") or cfg.get("username") or ""};PWD={cfg.get("password","")}'
    # The Services UI stores the encryption checkbox as sslmode=require/disable.
    # Honour an explicit `encrypt` value first, otherwise translate sslmode while
    # keeping the secure default (Encrypt=yes) for existing configurations.
    explicit_encrypt=cfg.get('encrypt')
    if explicit_encrypt is None:
        encrypt_enabled=str(cfg.get('sslmode') or 'require').strip().lower() not in ('disable','false','0','no')
    else:
        encrypt_enabled=str(explicit_encrypt).strip().lower() not in ('disable','false','0','no')
    encrypt='yes' if encrypt_enabled else 'no'
    trust='yes' if cfg.get('trustServerCertificate') else 'no'
    return f'DRIVER={{{driver}}};SERVER={server};DATABASE={database};{auth};Encrypt={encrypt};TrustServerCertificate={trust}'

def _odbc_connect(cfg:dict):
    try:import pyodbc
    except Exception as exc:_driver_error('ODBC','pyodbc plus the database vendor ODBC driver',exc)
    connection_string=str(cfg.get('connectionString') or '').strip()
    if not connection_string:raise ValueError('An ODBC connection string is required.')
    return pyodbc.connect(connection_string,timeout=15)

def _sqlserver_connect(cfg:dict):
    try:import pyodbc
    except Exception as exc:_driver_error('SQL Server','pyodbc and Microsoft ODBC Driver 18 for SQL Server',exc)
    return pyodbc.connect(_sqlserver_connection_string(cfg),timeout=15)

def _mysql_connect(cfg:dict):
    try:import pymysql
    except Exception as exc:_driver_error('MySQL/MariaDB','pymysql',exc)
    values=dict(cfg)
    connection_string=str(values.get('connectionString') or '').strip()
    if connection_string:
        parsed=urllib.parse.urlparse(connection_string)
        if parsed.scheme not in ('mysql','mariadb'):raise ValueError('MySQL connection string must start with mysql:// or mariadb://.')
        values.update({'host':parsed.hostname,'port':parsed.port,'user':urllib.parse.unquote(parsed.username or ''),'password':urllib.parse.unquote(parsed.password or ''),'database':parsed.path.lstrip('/')})
    host,database=_db_config(values,'mysql')
    ssl={'ssl':{}} if str(values.get('sslmode') or '').lower() not in ('','disable','false','0') else {}
    return pymysql.connect(host=host,port=int(values.get('port') or 3306),database=database,user=values.get('user') or values.get('username'),password=values.get('password') or '',connect_timeout=15,read_timeout=120,write_timeout=120,charset='utf8mb4',**ssl)

def _sqlite_connect(cfg:dict):
    import sqlite3
    path=Path(str(cfg.get('path') or '').strip()).expanduser()
    if not path.is_file():raise ValueError(f'SQLite database file was not found: {path}')
    # as_uri() escapes spaces, # and % so Windows paths open correctly.
    return sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)

def _snowflake_connect(cfg:dict):
    try:import snowflake.connector
    except Exception as exc:_driver_error('Snowflake','snowflake-connector-python',exc)
    account=str(cfg.get('account') or cfg.get('host') or cfg.get('server') or '').strip()
    user=str(cfg.get('user') or cfg.get('username') or '').strip()
    database=str(cfg.get('database') or '').strip()
    warehouse=str(cfg.get('warehouse') or '').strip()
    if not account:raise ValueError('Snowflake account identifier is required (for example, myorg-myaccount).')
    if not user:raise ValueError('Snowflake user is required.')
    if not database:raise ValueError('Snowflake database is required.')
    if not warehouse:raise ValueError('Snowflake warehouse is required.')
    authenticator=str(cfg.get('authenticator') or 'snowflake').strip()
    browser_authenticators=('externalbrowser','oauth_authorization_code')
    params={
      'account':account,'user':user,'database':database,'warehouse':warehouse,
      'authenticator':authenticator,
      'login_timeout':180 if authenticator.lower() in browser_authenticators else 15,
      'network_timeout':120,'client_session_keep_alive':False,
      'application':'VTAB_Reporting_Services'
    }
    for key in ('schema','role'):
        value=str(cfg.get(key) or '').strip()
        if value:params[key]=value
    if authenticator.lower()=='oauth':
        token=str(cfg.get('token') or cfg.get('accessToken') or cfg.get('password') or '').strip()
        if not token:raise ValueError('Snowflake OAuth access token is required.')
        params['token']=token
    elif authenticator.lower() not in (*browser_authenticators,'username_password_mfa'):
        password=str(cfg.get('password') or '').strip()
        if not password:raise ValueError('Snowflake password is required.')
        params['password']=password
    elif cfg.get('password'):
        params['password']=cfg.get('password')
    return snowflake.connector.connect(**params)

def _oracle_connect(cfg:dict):
    oracledb=_optional_import('oracledb','oracledb')
    user=str(cfg.get('user') or cfg.get('username') or '').strip();password=str(cfg.get('password') or '')
    dsn=str(cfg.get('dsn') or cfg.get('connectionString') or '').strip()
    if not user or not password:raise ValueError('Oracle user and password are required.')
    params={'user':user,'password':password,'tcp_connect_timeout':15}
    if dsn:params['dsn']=dsn
    else:
        host=str(cfg.get('host') or cfg.get('server') or '').strip()
        service=str(cfg.get('serviceName') or cfg.get('service_name') or cfg.get('database') or '').strip();sid=str(cfg.get('sid') or '').strip()
        if not host or not (service or sid):raise ValueError('Oracle host and service name (or SID) are required.')
        params.update(host=host,port=int(cfg.get('port') or 1521),protocol='tcps' if str(cfg.get('sslmode') or '').lower()=='require' else 'tcp')
        params.update({'service_name':service} if service else {'sid':sid})
    # Return CLOB/BLOB values directly; LOB locators are unusable after close.
    oracledb.defaults.fetch_lobs=False
    return oracledb.connect(**params)

def _databricks_connect(cfg:dict):
    try:
        from databricks import sql
    except Exception as exc:
        _driver_error('Databricks SQL','databricks-sql-connector',exc)
    host=str(cfg.get('serverHostname') or cfg.get('host') or cfg.get('server') or '').strip().replace('https://','').rstrip('/')
    http_path=str(cfg.get('httpPath') or '').strip()
    token=str(cfg.get('accessToken') or cfg.get('token') or cfg.get('password') or '').strip()
    catalog=str(cfg.get('catalog') or '').strip()
    schema=str(cfg.get('schema') or cfg.get('database') or '').strip()
    if not host or not http_path or not token or not catalog or not schema:
        raise ValueError('Databricks server hostname, HTTP path, catalog, schema, and access token are required.')
    return sql.connect(
        server_hostname=host,
        http_path=http_path,
        access_token=token,
        catalog=catalog,
        schema=schema,
        use_cloud_fetch=False,
    )

def _bigquery_client(cfg:dict):
    """Create a client from explicit credentials only.

    The server's own ambient Google identity is never used, and the token
    endpoint is pinned so an uploaded key cannot redirect the sign-in request.
    """
    bigquery=_optional_import('google.cloud.bigquery','google-cloud-bigquery and db-dtypes')
    raw=cfg.get('serviceAccountJson') or cfg.get('serviceAccount') or cfg.get('credentialsJson')
    token=str(cfg.get('accessToken') or cfg.get('token') or '').strip()
    project=str(cfg.get('projectId') or cfg.get('project') or '').strip()
    scopes=['https://www.googleapis.com/auth/bigquery','https://www.googleapis.com/auth/drive.readonly']
    if raw:
        try:info=dict(raw) if isinstance(raw,dict) else json.loads(str(raw))
        except (TypeError,ValueError):raise ValueError('The BigQuery service account key must be valid JSON.') from None
        if not isinstance(info,dict) or info.get('type')!='service_account' or not info.get('client_email') or not info.get('private_key'):
            raise ValueError('Paste the complete Google service account key JSON (type "service_account").')
        info['token_uri']='https://oauth2.googleapis.com/token'
        service_account=_optional_import('google.oauth2.service_account','google-auth')
        try:credentials=service_account.Credentials.from_service_account_info(info,scopes=scopes)
        except ValueError:raise ValueError('The private key in the BigQuery service account JSON is not valid.') from None
        project=project or str(info.get('project_id') or '')
    elif token:credentials=_optional_import('google.oauth2.credentials','google-auth').Credentials(token)
    else:raise ValueError('A BigQuery service account key (JSON) or OAuth access token is required.')
    if not project:raise ValueError('BigQuery project ID is required.')
    return bigquery.Client(project=project,credentials=credentials,location=str(cfg.get('location') or '').strip() or None)

def _mongodb_database(cfg:dict):
    """Return the selected database; close it with ``database.client.close()``."""
    pymongo=_optional_import('pymongo','pymongo')
    uri=str(cfg.get('uri') or cfg.get('mongoUri') or cfg.get('mongodbUri') or cfg.get('connectionString') or '').strip()
    timeouts={'serverSelectionTimeoutMS':15000,'connectTimeoutMS':15000,'socketTimeoutMS':120000,'appname':'VTAB Reporting Services'}
    name=str(cfg.get('database') or '').strip()
    if uri:
        if not uri.startswith(('mongodb://','mongodb+srv://')):raise ValueError('The MongoDB URI must start with mongodb:// or mongodb+srv://.')
        if not name:name=urllib.parse.unquote(urllib.parse.urlsplit(uri).path.lstrip('/'))
        params={'host':uri,**timeouts}
    else:
        host=str(cfg.get('host') or cfg.get('server') or '').strip()
        if not host:raise ValueError('A MongoDB connection URI or host is required.')
        params={'host':host,'port':int(cfg.get('port') or 27017),**timeouts}
        user=str(cfg.get('user') or cfg.get('username') or '').strip()
        if user:params.update(username=user,password=str(cfg.get('password') or ''),authSource=str(cfg.get('authSource') or 'admin'))
        if str(cfg.get('sslmode') or '').lower()=='require':params['tls']=True
    if not name:raise ValueError('MongoDB database name is required.')
    return pymongo.MongoClient(**params)[name]

def _mongodb_query(query:str)->dict:
    """Read a collection name, SELECT * FROM collection, or a JSON find/aggregate."""
    text=str(query or '').strip().rstrip(';')
    if not text:raise ValueError('Choose a MongoDB collection.')
    if text.startswith('{'):
        json_util=_optional_import('bson.json_util','pymongo')
        try:spec=dict(json_util.loads(text))
        except Exception:raise ValueError('The MongoDB query must be valid JSON, for example {"collection":"orders","filter":{"status":"paid"}}.') from None
        spec['collection']=spec.get('collection') or spec.get('find') or spec.get('aggregate')
        spec['filter']=spec.get('filter') or spec.get('query') or {}
    else:
        match=re.match(r'select\s+\*\s+from\s+(.+)$',text,re.I|re.S)
        name=(match.group(1) if match else text).strip()
        quoted=re.findall(r'"([^"]+)"|`([^`]+)`|\[([^\]]+)\]',name)
        if quoted and re.fullmatch(r'(?:(?:"[^"]+"|`[^`]+`|\[[^\]]+\])\.?)+',name):name=next(x for x in quoted[-1] if x)
        elif re.search(r'\s',name):raise ValueError('For MongoDB use a collection name or a JSON query; SQL filters are not supported.')
        spec={'collection':name,'filter':{}}
    if not spec.get('collection') or not isinstance(spec['collection'],str):raise ValueError('The MongoDB query must name a collection.')
    def check(value):
        if isinstance(value,dict):
            for key,item in value.items():
                if key in ('$out','$merge','$where','$function','$accumulator'):raise ValueError(f'MongoDB operator {key} is not allowed; imports are read-only.')
                check(item)
        elif isinstance(value,list):
            for item in value:check(item)
    check(spec)
    return spec

def _mongodb_value(value):
    if isinstance(value,dict):return {str(k):_mongodb_value(v) for k,v in value.items()}
    if isinstance(value,(list,tuple)):return [_mongodb_value(v) for v in value]
    kind=type(value).__name__
    if kind=='Decimal128':return float(value.to_decimal())
    if kind=='Int64':return int(value)
    if isinstance(value,(bytes,bytearray)):return base64.b64encode(bytes(value)).decode('ascii')
    if type(value).__module__.startswith(('bson','uuid')):return str(value)
    return value

def _mongodb_frame(cfg:dict,query:str)->pd.DataFrame:
    spec=_mongodb_query(query);database=_mongodb_database(cfg)
    try:
        collection=database[spec['collection']]
        if spec.get('pipeline') is not None:cursor=collection.aggregate(spec['pipeline'],allowDiskUse=True)
        else:
            cursor=collection.find(spec['filter'],spec.get('projection') or None)
            if spec.get('sort'):cursor=cursor.sort(list(spec['sort'].items()) if isinstance(spec['sort'],dict) else spec['sort'])
            if spec.get('limit'):cursor=cursor.limit(int(spec['limit']))
        records=[_mongodb_value(document) for document in cursor]
    finally:database.client.close()
    if not records:raise ValueError(f'MongoDB collection "{spec["collection"]}" returned no documents.')
    return _uniform_columns(_records_frame(records))

def _bigquery_frame(cfg:dict,query:str)->pd.DataFrame:
    client=_bigquery_client(cfg)
    try:
        result=client.query(query).result()
        columns=[field.name for field in result.schema]
        nested=lambda v:json.dumps(v,ensure_ascii=False,default=str) if isinstance(v,(dict,list)) else v
        return pd.DataFrame.from_records([tuple(nested(v) for v in row.values()) for row in result],columns=columns)
    finally:client.close()

def _cursor_frame(conn,query:str)->pd.DataFrame:
    cur=conn.cursor()
    try:
        cur.execute(query);rows=cur.fetchall()
        return pd.DataFrame.from_records([tuple(row) for row in rows],columns=[str(item[0]) for item in (cur.description or [])])
    finally:cur.close()

NATIVE_FRAME_FAMILIES=frozenset({'oracledb','databricks','bigquery','mongodb'})

def read_database_frame(source_type:str,config:dict,query:str)->pd.DataFrame:
    """Run a read-only query on one of the native connectors, without local writes."""
    family=_database_family(source_type)
    try:
        if family=='mongodb':return _mongodb_frame(config,query)
        query=_safe_select(query)
        if family=='bigquery':return _bigquery_frame(config,query)
        if family not in NATIVE_FRAME_FAMILIES:raise ValueError(f'Database import is not implemented for {source_type}.')
        conn=_database_connect(source_type,config)
        try:return _cursor_frame(conn,query)
        finally:conn.close()
    except Exception as exc:raise ValueError(_clean_db_error(exc,config)) from exc

def _test_native_connection(source_type:str,cfg:dict)->None:
    family=_database_family(source_type)
    try:
        if family=='mongodb':
            database=_mongodb_database(cfg)
            try:database.list_collection_names()
            finally:database.client.close()
            return
        if family=='bigquery':
            client=_bigquery_client(cfg)
            try:list(client.query('SELECT 1').result())
            finally:client.close()
            return
        conn=_database_connect(source_type,cfg)
        try:
            cur=conn.cursor()
            cur.execute('SELECT 1 FROM dual' if family=='oracledb' else 'SELECT 1');cur.fetchone()
            # SELECT 1 succeeds even when the catalog or schema is wrong.
            if family=='databricks':cur.execute('SHOW TABLES');cur.fetchone()
            cur.close()
        finally:conn.close()
    except Exception as exc:raise ValueError(_clean_db_error(exc,cfg)) from exc

def _list_native_tables(family:str,config:dict):
    if family=='mongodb':
        database=_mongodb_database(config)
        try:names=sorted(n for n in database.list_collection_names() if not n.startswith('system.'))
        finally:database.client.close()
        return [{'schema':database.name,'name':n,'qualifiedName':f'{database.name}.{n}','objectType':'COLLECTION','query':json.dumps({'collection':n,'filter':{}})} for n in names]
    if family=='bigquery':
        client=_bigquery_client(config);project=client.project
        dataset=str(config.get('dataset') or config.get('schema') or '').strip()
        try:
            datasets=[dataset] if dataset else [item.dataset_id for item in client.list_datasets()]
            return [{'catalog':project,'schema':d,'name':t.table_id,'qualifiedName':f'{d}.{t.table_id}','objectType':'VIEW' if 'VIEW' in str(t.table_type) else 'TABLE','query':f'SELECT * FROM {tickident(project)}.{tickident(d)}.{tickident(t.table_id)}'} for d in datasets for t in client.list_tables(f'{project}.{d}')]
        finally:client.close()
    conn=_oracle_connect(config) if family=='oracledb' else _databricks_connect(config)
    try:
        cur=conn.cursor()
        try:
            if family=='databricks':
                cur.execute('SHOW TABLES')
                rows=cur.fetchall()
                cat=str(config.get('catalog') or '').strip()
                prefix=f'{tickident(cat)}.' if cat else ''
                return [{'catalog':cat or None,'schema':str(row[0]),'name':str(row[1]),'qualifiedName':f'{row[0]}.{row[1]}','objectType':'TABLE','query':f'SELECT * FROM {prefix}{tickident(row[0])}.{tickident(row[1])}'} for row in rows]
            schema=str(config.get('schema') or '').strip()
            sql="SELECT owner,object_name,object_type FROM all_objects WHERE object_type IN ('TABLE','VIEW') AND owner NOT IN (SELECT username FROM all_users WHERE oracle_maintained='Y')"
            if schema:cur.execute(sql+' AND UPPER(owner)=UPPER(:owner) ORDER BY owner,object_name',{'owner':schema})
            else:cur.execute(sql+' ORDER BY owner,object_name')
            return [{'schema':o,'name':n,'qualifiedName':f'{o}.{n}','objectType':t,'query':f'SELECT * FROM {qident(o)}.{qident(n)}'} for o,n,t in cur.fetchall()]
        finally:cur.close()
    finally:conn.close()

def _database_family(source_type:str)->str:
    aliases={'supabase':'postgresql','supabase_db':'postgresql','oracle':'oracledb','mongo':'mongodb','postgres':'postgresql','redshift':'postgresql','mariadb':'mysql','synapse':'sqlserver','fabric_warehouse':'sqlserver','access':'odbc'}
    return aliases.get((source_type or '').lower(),(source_type or '').lower())

def _database_connect(source_type:str,cfg:dict):
    if (source_type or '').lower()=='access' and not cfg.get('connectionString'):
        path=str(cfg.get('path') or '').strip()
        if not path:raise ValueError('An Access database path or ODBC connection string is required.')
        cfg={**cfg,'connectionString':f'DRIVER={{Microsoft Access Driver (*.mdb, *.accdb)}};DBQ={path}'}
    family=_database_family(source_type)
    # Supabase databases are always remote, so never fall back to plain text.
    if (source_type or '').lower() in ('supabase','supabase_db'):cfg={**cfg,'sslmode':cfg.get('sslmode') or 'require'}
    if family=='postgresql':return _postgres_connect(cfg)
    if family=='oracledb':return _oracle_connect(cfg)
    if family=='databricks':return _databricks_connect(cfg)
    if family=='sqlserver':return _sqlserver_connect(cfg)
    if family=='mysql':return _mysql_connect(cfg)
    if family=='sqlite':return _sqlite_connect(cfg)
    if family=='odbc':return _odbc_connect(cfg)
    if family=='snowflake':return _snowflake_connect(cfg)
    raise ValueError(f'{source_type} does not currently provide a database navigator. Use a supported relational connector or install its VTAB plugin.')

def test_connection(payload):
    typ=(payload.get('type') or '').lower()
    cfg=payload.get('config') or {}
    if typ=='demo':return {'ok':True,'message':'Local DuckDB columnar workspace is ready.'}
    if typ in ('postgresql','postgres','redshift','sqlserver','synapse','fabric_warehouse','mysql','mariadb','sqlite','odbc','access','snowflake'):
        conn=_database_connect(typ,cfg)
        try:
            cur=conn.cursor();cur.execute('SELECT 1');cur.fetchone();cur.close()
        finally:conn.close()
        return {'ok':True,'message':f'{next((x["name"] for x in SOURCE_CATALOG if x["id"]==typ),typ)} connection successful.'}
    if typ in ('supabase','supabase_db') or _database_family(typ) in NATIVE_FRAME_FAMILIES:
        _test_native_connection(typ,cfg)
        label={'postgresql':'Supabase','oracledb':'Oracle Database','databricks':'Databricks SQL','bigquery':'Google BigQuery','mongodb':'MongoDB'}[_database_family(typ)]
        return {'ok':True,'message':f'{label} connection successful.'}
    if typ in WEB_SOURCE_TYPES:
        frame=read_cloud_frame(typ,str(cfg.get('url') or ''),None,cfg)
        return {'ok':True,'message':f'Web API connection successful ({len(frame):,} rows, {len(frame.columns)} columns).','columns':[str(c) for c in frame.columns]}
    if typ in STORAGE_SOURCE_TYPES:
        settings=_cloud_request_settings(typ,'',None,cfg)
        with _open_remote(_remote_request(settings['url'],settings['token'],settings['headers']),30) as response:head=response.read(2048)
        if not head:raise ValueError('The storage object is empty.')
        if _HTML_START.match(head):raise ValueError('The link returned a web page instead of a file. Use a direct object URL.')
        return {'ok':True,'message':'Cloud storage connection successful. The object can be read.'}
    if typ=='db2':
        raise ValueError(f'{typ} requires a dedicated VTAB connector plugin; it is not a working connector in this build.')
    if typ in ('rest','odata','graphql'):
        url=cfg.get('url','') or cfg.get('endpoint','') or cfg.get('base_url','')
        if not url:raise ValueError('An HTTPS endpoint is required.')
        _validate_remote_url(url)
        headers={str(k):str(v) for k,v in (cfg.get('headers') or {}).items()}
        token=cfg.get('api_key') or cfg.get('token') or cfg.get('access_token')
        if token and 'Authorization' not in headers:
            headers['Authorization']=f'Bearer {token}'
        request=urllib.request.Request(url,headers=headers,method='GET')
        try:
            with urllib.request.urlopen(request,timeout=max(1,min(int(cfg.get('timeout') or 30),120))) as response:
                response.read(1)
                return {'ok':True,'message':f'{typ.upper()} connection and authentication successful (HTTP {response.status}).'}
        except urllib.error.HTTPError as error:
            raise ValueError(f'Endpoint authentication/open failed with HTTP {error.code}: {error.reason}') from error
        except Exception as error:
            raise ValueError(f'Unable to open endpoint: {error}') from error
    if typ in ('sharepoint','onedrive','google_sheets','salesforce','dynamics365','servicenow','jira','github'):
        url=cfg.get('url','') or cfg.get('endpoint','')
        if not url:raise ValueError('An HTTPS endpoint/shared/export URL is required.')
        _validate_remote_url(url)
        return {'ok':True,'message':'Secure endpoint configuration accepted. Authentication is validated when the connector executes.'}
    raise ValueError('Unsupported connector')

def _safe_select(query:str):
    value=(query or '').strip().rstrip(';')
    if not re.match(r'^(select|with)\b',value,re.I):raise ValueError('Only SELECT/CTE queries are allowed for database imports.')
    if re.search(r'\b(insert|update|delete|drop|alter|truncate|merge|execute|exec|grant|revoke)\b',value,re.I):raise ValueError('The database import query must be read-only.')
    return value

def list_database_tables(source_type:str,config:dict):
    source_type=(source_type or '').lower()
    family=_database_family(source_type)
    if family=='postgresql':
        with _database_connect(source_type,config) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT table_schema,table_name FROM information_schema.tables WHERE table_schema NOT IN ('information_schema','pg_catalog') AND table_type='BASE TABLE' ORDER BY table_schema,table_name")
                return [{'schema':s,'name':n,'qualifiedName':f'{s}.{n}','query':f'SELECT * FROM {qident(s)}.{qident(n)}'} for s,n in cur.fetchall()]
    if family=='sqlserver':
        conn=_sqlserver_connect(config)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT table_schema,table_name FROM information_schema.tables WHERE table_type='BASE TABLE' ORDER BY table_schema,table_name")
                return [{'schema':s,'name':n,'qualifiedName':f'{s}.{n}','query':f'SELECT * FROM {bident(s)}.{bident(n)}'} for s,n in cur.fetchall()]
        finally:conn.close()
    if family=='mysql':
        conn=_mysql_connect(config)
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT DATABASE()');database=cur.fetchone()[0]
                if not database:raise ValueError('MySQL did not select a database. Add the database name to the connection settings.')
                cur.execute("SELECT table_schema,table_name FROM information_schema.tables WHERE table_schema=%s AND table_type='BASE TABLE' ORDER BY table_name",(database,))
                return [{'schema':s,'name':n,'qualifiedName':f'{s}.{n}','query':f'SELECT * FROM {tickident(s)}.{tickident(n)}'} for s,n in cur.fetchall()]
        finally:conn.close()
    if family=='sqlite':
        conn=_sqlite_connect(config)
        try:
            names=[r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()]
            return [{'schema':'main','name':n,'qualifiedName':n,'query':f'SELECT * FROM {qident(n)}'} for n in names]
        finally:conn.close()
    if family=='odbc':
        conn=_odbc_connect(config)
        try:
            rows=[]
            for row in conn.cursor().tables(tableType='TABLE'):
                schema=str(row.table_schem or '').strip();name=str(row.table_name);qualified=f'{schema}.{name}' if schema else name
                query='SELECT * FROM '+'.'.join(bident(x) for x in ([schema,name] if schema else [name]))
                rows.append({'schema':schema,'name':name,'qualifiedName':qualified,'query':query})
            return sorted(rows,key=lambda x:x['qualifiedName'].casefold())
        finally:conn.close()
    if family=='snowflake':
        conn=_snowflake_connect(config)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT table_catalog,table_schema,table_name,table_type FROM information_schema.tables WHERE table_schema <> 'INFORMATION_SCHEMA' AND table_type IN ('BASE TABLE','VIEW') ORDER BY table_schema,table_name")
                rows=cur.fetchall()
            return [{'catalog':c,'schema':s,'name':n,'qualifiedName':f'{s}.{n}','objectType':'VIEW' if str(t).upper()=='VIEW' else 'TABLE','query':f'SELECT * FROM {qident(c)}.{qident(s)}.{qident(n)}'} for c,s,n,t in rows]
        finally:conn.close()
    if family not in NATIVE_FRAME_FAMILIES:raise ValueError(f'Database table discovery is not implemented for {source_type}.')
    try:return _list_native_tables(family,config)
    except Exception as exc:raise ValueError(_clean_db_error(exc,config)) from exc

def qident(value:str)->str:return '"'+str(value).replace('"','""')+'"'
def bident(value:str)->str:return '['+str(value).replace(']',']]')+']'
def tickident(value:str)->str:return '`'+str(value).replace('`','``')+'`'

def import_database(source_type:str,config:dict,query:str,name:str|None=None,stage_version:str|None=None,target_table:str|None=None):
    source_type=(source_type or '').lower();family=_database_family(source_type)
    if family!='mongodb':query=_safe_select(query)
    if family in NATIVE_FRAME_FAMILIES:df=read_database_frame(source_type,config,query)
    elif family=='postgresql':
        with _database_connect(source_type,config) as conn:
            df=pd.read_sql_query(query,conn)
    elif family in ('sqlserver','odbc'):
        conn=_sqlserver_connect(config) if family=='sqlserver' else _odbc_connect(config)
        try:df=pd.read_sql_query(query,conn)
        finally:conn.close()
    elif family=='mysql':
        conn=_mysql_connect(config)
        try:df=pd.read_sql_query(query,conn)
        finally:conn.close()
    elif family=='sqlite':
        conn=_sqlite_connect(config)
        try:df=pd.read_sql_query(query,conn)
        finally:conn.close()
    elif family=='snowflake':
        conn=_snowflake_connect(config)
        try:
            with conn.cursor() as cur:
                cur.execute(query)
                rows=cur.fetchall()
                columns=[str(item[0]) for item in (cur.description or [])]
            df=pd.DataFrame.from_records(rows,columns=columns)
        finally:conn.close()
    else:raise ValueError(f'Database import is not implemented for {source_type}.')
    fallback=safe_table_name(name or f'{source_type}_query')
    return _store_frame(df,_physical_table(fallback,target_table,stage_version),'database',fallback)

SOURCE_CATALOG=[
 # Databases
 {'id':'sqlserver','name':'SQL Server / Azure SQL','category':'Database','mode':'Import','status':'native'},
 {'id':'postgresql','name':'PostgreSQL','category':'Database','mode':'Import','status':'native'},
 {'id':'mysql','name':'MySQL','category':'Database','mode':'Import','status':'native'},
 {'id':'mariadb','name':'MariaDB','category':'Database','mode':'Import','status':'native'},
 {'id':'supabase_db','name':'Supabase','category':'Database','mode':'Import / Refresh','status':'native'},
 {'id':'oracle','name':'Oracle Database','category':'Database','mode':'Import / Refresh','status':'native'},
 {'id':'mongodb','name':'MongoDB','category':'Database','mode':'Import / Refresh','status':'native'},
 {'id':'db2','name':'IBM Db2','category':'Database','mode':'DirectQuery / Import','status':'plugin'},
 {'id':'sqlite','name':'SQLite','category':'Database','mode':'Import','status':'native'},
 {'id':'access','name':'Microsoft Access','category':'Database','mode':'ODBC Import','status':'driver'},
 {'id':'odbc','name':'ODBC','category':'Database','mode':'Import','status':'driver'},
 {'id':'jdbc','name':'JDBC','category':'Database','mode':'Import','status':'plugin'},
 # Warehouses / lakehouses
 {'id':'snowflake','name':'Snowflake','category':'Cloud Warehouse','mode':'Import / Refresh','status':'native'},
 {'id':'databricks','name':'Databricks SQL / Lakehouse','category':'Cloud Warehouse','mode':'Import / Refresh','status':'native'},
 {'id':'bigquery','name':'Google BigQuery','category':'Cloud Warehouse','mode':'Import / Refresh','status':'native'},
 {'id':'redshift','name':'Amazon Redshift','category':'Cloud Warehouse','mode':'Import','status':'native'},
 {'id':'synapse','name':'Azure Synapse Analytics','category':'Cloud Warehouse','mode':'Import','status':'native'},
 {'id':'fabric_warehouse','name':'Microsoft Fabric Warehouse / Lakehouse','category':'Cloud Warehouse','mode':'Import','status':'native'},
 # Files
 {'id':'csv','name':'CSV','category':'File','mode':'Columnar Import','status':'native'},
 {'id':'tsv','name':'Text / TSV','category':'File','mode':'Columnar Import','status':'native'},
 {'id':'excel','name':'Excel (XLSX/XLS)','category':'File','mode':'Columnar Import','status':'native'},
 {'id':'json','name':'JSON / JSONL','category':'File','mode':'Columnar Import','status':'native'},
 {'id':'parquet','name':'Parquet','category':'File','mode':'Zero-copy / Import','status':'native'},
 {'id':'xml','name':'XML','category':'File','mode':'Import','status':'native'},
 {'id':'folder','name':'Folder / Append','category':'File','mode':'Batch Import','status':'native'},
 # Cloud storage/files
 {'id':'sharepoint','name':'SharePoint','category':'Cloud Storage','mode':'Import','status':'native'},
 {'id':'onedrive','name':'OneDrive','category':'Cloud Storage','mode':'Import','status':'native'},
 {'id':'google_sheets','name':'Google Sheets','category':'Cloud Storage','mode':'Import','status':'native'},
 {'id':'azure_blob','name':'Azure Blob Storage','category':'Cloud Storage','mode':'Import / Refresh','status':'native'},
 {'id':'adls_gen2','name':'Azure Data Lake Storage Gen2','category':'Cloud Storage','mode':'Import / Refresh','status':'native'},
 {'id':'s3','name':'Amazon S3','category':'Cloud Storage','mode':'Import / Refresh','status':'native'},
 {'id':'gcs','name':'Google Cloud Storage','category':'Cloud Storage','mode':'Import / Refresh','status':'native'},
 # APIs / SaaS
 {'id':'web_api','name':'Web API','category':'API / SaaS','mode':'Import / Refresh','status':'native'},
 {'id':'rest','name':'REST API','category':'API / SaaS','mode':'Import / Refresh','status':'native'},
 {'id':'odata','name':'OData Feed','category':'API / SaaS','mode':'Import / Refresh','status':'native'},
 {'id':'graphql','name':'GraphQL API','category':'API / SaaS','mode':'Import / Refresh','status':'endpoint'},
 {'id':'salesforce','name':'Salesforce','category':'API / SaaS','mode':'Import / Refresh','status':'plugin'},
 {'id':'dynamics365','name':'Dynamics 365 / Dataverse','category':'API / SaaS','mode':'Import / Refresh','status':'plugin'},
 {'id':'servicenow','name':'ServiceNow','category':'API / SaaS','mode':'Import / Refresh','status':'plugin'},
 {'id':'jira','name':'Jira','category':'API / SaaS','mode':'Import / Refresh','status':'plugin'},
 {'id':'github','name':'GitHub','category':'API / SaaS','mode':'Import / Refresh','status':'plugin'},
]
