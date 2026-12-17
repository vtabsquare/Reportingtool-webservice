// Connection forms for the connector platform shared with VTAB Desktop 6.0.0.
// Each connector is described once here; the dialog, payload and validation all
// read that description, so adding a connector means adding one entry.

export type ConnectorField = {
  key: string;
  label: string;
  required?: boolean;
  secret?: boolean;
  kind?: 'text' | 'textarea' | 'select';
  options?: Array<[string, string]>;
  placeholder?: string;
  initial?: string;
  /** Other names Desktop may have used for the same setting. */
  aliases?: string[];
  /** Show the field only for these form values. */
  when?: (form: Record<string, any>) => boolean;
  wide?: boolean;
};

export type ConnectorForm = {
  label: string;
  hint: string;
  fields: ConnectorField[];
  /** What each model table needs: a query, its own object URL, or nothing. */
  tables: 'query' | 'url' | 'none';
  queryHint?: string;
  /** One of the values allowed by the semantic_model_connections table. */
  authentication: (form: Record<string, any>) => 'database' | 'anonymous' | 'api_key' | 'oauth2';
};

const password = () => 'database' as const;
const tls: Array<[string, string]> = [['require', 'Required'], ['prefer', 'Not required']];

const objectStorage = (label: string, placeholder: string, hint: string): ConnectorForm => ({
  label,
  hint,
  tables: 'url',
  authentication: form => (form.accessToken ? 'oauth2' : 'anonymous'),
  fields: [
    { key: 'url', label: 'Object URL *', required: true, placeholder, wide: true },
    { key: 'accessToken', label: 'OAuth access token (optional)', secret: true, aliases: ['token'], wide: true },
  ],
});

const webAuth = (mode: string) => (form: Record<string, any>) => form.authMode === mode;

export const CONNECTOR_FORMS: Record<string, ConnectorForm> = {
  supabase_db: {
    label: 'Supabase Database',
    hint: 'Use the Session pooler host from Supabase → Connect when Services cannot reach the direct database host (direct hosts are IPv6 only).',
    tables: 'query',
    authentication: password,
    fields: [
      { key: 'host', label: 'Host *', required: true, aliases: ['server'], placeholder: 'db.project-ref.supabase.co' },
      { key: 'port', label: 'Port', initial: '5432' },
      { key: 'database', label: 'Database *', required: true, initial: 'postgres' },
      { key: 'user', label: 'User *', required: true, aliases: ['username'], initial: 'postgres' },
      { key: 'password', label: 'Database password *', required: true, secret: true },
    ],
  },
  oracle: {
    label: 'Oracle Database',
    hint: 'Connects in Oracle thin mode. Enter a service name, or a SID for older databases.',
    tables: 'query',
    authentication: password,
    fields: [
      { key: 'host', label: 'Host *', required: true, aliases: ['server'] },
      { key: 'port', label: 'Port', initial: '1521' },
      { key: 'serviceName', label: 'Service name', aliases: ['service_name', 'database'] },
      { key: 'sid', label: 'SID (when no service name)' },
      { key: 'user', label: 'User *', required: true, aliases: ['username'] },
      { key: 'password', label: 'Password *', required: true, secret: true },
      { key: 'sslmode', label: 'TLS encryption', kind: 'select', options: tls, initial: 'prefer' },
    ],
  },
  databricks: {
    label: 'Databricks SQL',
    hint: 'Copy the server hostname and HTTP path from the SQL warehouse → Connection details page. The token needs SELECT access to the catalog and schema.',
    tables: 'query',
    authentication: () => 'oauth2',
    fields: [
      { key: 'serverHostname', label: 'Server hostname *', required: true, aliases: ['host', 'server'], placeholder: 'adb-1234567890.1.azuredatabricks.net' },
      { key: 'httpPath', label: 'HTTP path *', required: true, placeholder: '/sql/1.0/warehouses/…' },
      { key: 'catalog', label: 'Catalog *', required: true },
      { key: 'schema', label: 'Schema *', required: true, aliases: ['database'] },
      { key: 'accessToken', label: 'Access token *', required: true, secret: true, aliases: ['token'], wide: true },
    ],
  },
  bigquery: {
    label: 'Google BigQuery',
    hint: 'Create a Google Cloud service account with the BigQuery Data Viewer and BigQuery Job User roles, then paste its JSON key.',
    tables: 'query',
    authentication: () => 'oauth2',
    fields: [
      { key: 'projectId', label: 'Project ID *', required: true, aliases: ['project'] },
      { key: 'dataset', label: 'Dataset (optional)', aliases: ['schema'] },
      { key: 'location', label: 'Location (optional)', placeholder: 'US, EU or asia-south1' },
      { key: 'serviceAccountJson', label: 'Service account key (JSON) *', required: true, secret: true, kind: 'textarea', wide: true },
    ],
  },
  mongodb: {
    label: 'MongoDB',
    hint: 'The URI may include the user name and password. It is encrypted and never returned to the browser.',
    tables: 'query',
    queryHint: 'Collection name, or {"collection":"orders","filter":{"status":"paid"}}',
    authentication: password,
    fields: [
      { key: 'connectionMode', label: 'Connect with', kind: 'select', options: [['uri', 'Connection URI'], ['host', 'Host and port']], initial: 'uri' },
      { key: 'database', label: 'Database *', required: true },
      { key: 'uri', label: 'Connection URI *', required: true, secret: true, wide: true, placeholder: 'mongodb+srv://user:password@cluster.example.net', when: form => form.connectionMode !== 'host' },
      { key: 'host', label: 'Host *', required: true, aliases: ['server'], when: form => form.connectionMode === 'host' },
      { key: 'port', label: 'Port', initial: '27017', when: form => form.connectionMode === 'host' },
      { key: 'user', label: 'User', aliases: ['username'], when: form => form.connectionMode === 'host' },
      { key: 'password', label: 'Password', secret: true, when: form => form.connectionMode === 'host' },
      { key: 'authSource', label: 'Authentication database', initial: 'admin', when: form => form.connectionMode === 'host' },
      { key: 'sslmode', label: 'TLS encryption', kind: 'select', options: tls, initial: 'require', when: form => form.connectionMode === 'host' },
    ],
  },
  web_api: {
    label: 'Web API',
    hint: 'Services calls this HTTPS address with a read-only GET request at every refresh.',
    tables: 'none',
    authentication: form => (form.authMode === 'bearer' ? 'oauth2' : form.authMode === 'api_key' ? 'api_key' : 'anonymous'),
    fields: [
      { key: 'url', label: 'Base URL *', required: true, aliases: ['baseUrl', 'base_url'], placeholder: 'https://api.example.com/v1', wide: true },
      { key: 'relativePath', label: 'Relative path', placeholder: 'orders/list' },
      { key: 'responseFormat', label: 'Response format', kind: 'select', aliases: ['format'], initial: 'auto', options: [['auto', 'Detect automatically'], ['json', 'JSON'], ['csv', 'CSV'], ['xml', 'XML'], ['excel', 'Excel'], ['parquet', 'Parquet']] },
      { key: 'queryParameters', label: 'Query parameters (one name=value per line)', kind: 'textarea', aliases: ['queryParams', 'params'] },
      { key: 'headers', label: 'Request headers (one Name: value per line)', kind: 'textarea', aliases: ['customHeaders'] },
      { key: 'recordPath', label: 'Record path (JSON)', placeholder: 'data.items', aliases: ['record_path'] },
      { key: 'authMode', label: 'Authentication', kind: 'select', initial: 'none', options: [['none', 'None'], ['bearer', 'Bearer token'], ['api_key', 'API key in the query string']] },
      { key: 'bearerToken', label: 'Bearer token *', required: true, secret: true, aliases: ['accessToken', 'token'], when: webAuth('bearer'), wide: true },
      { key: 'apiKeyName', label: 'API key parameter name *', required: true, initial: 'api_key', when: webAuth('api_key') },
      { key: 'apiKeyValue', label: 'API key value *', required: true, secret: true, aliases: ['apiKey'], when: webAuth('api_key') },
    ],
  },
  azure_blob: objectStorage('Azure Blob Storage', 'https://account.blob.core.windows.net/container/sales.csv?sv=…&sig=…', 'Paste the file URL with a read-only SAS token, or enter a Microsoft Entra access token. A container SAS covers every file in that container.'),
  adls_gen2: objectStorage('Azure Data Lake Gen2', 'https://account.dfs.core.windows.net/container/sales.parquet?sv=…&sig=…', 'Paste the file URL with a read-only SAS token, or enter a Microsoft Entra access token. A container SAS covers every file in that container.'),
  s3: objectStorage('Amazon S3', 'https://bucket.s3.region.amazonaws.com/sales.csv', 'Paste an HTTPS object URL that Services can read. Presigned URLs stop working when they expire (7 days at most), so scheduled refresh needs a longer-lived URL.'),
  gcs: objectStorage('Google Cloud Storage', 'https://storage.googleapis.com/bucket/sales.csv', 'Paste an HTTPS object URL that Services can read. Signed URLs and OAuth tokens expire, so scheduled refresh needs a longer-lived URL.'),
};

const ALIASES: Record<string, string> = { supabase: 'supabase_db', oracledb: 'oracle', mongo: 'mongodb', web: 'web_api', aws_s3: 's3' };
export const connectorType = (value: any): string => {
  const key = String(value || '').toLowerCase();
  return ALIASES[key] || key;
};

/** Sources Services reaches over HTTPS itself; these never need a Data Bridge. */
export const CLOUD_CONNECTOR_TYPES = ['web_api', 'azure_blob', 'adls_gen2', 's3', 'gcs'];

const textValue = (value: any): string => {
  if (value === undefined || value === null) return '';
  if (typeof value !== 'object') return String(value);
  const pairs = Array.isArray(value) ? value.map((x: any) => [x?.name || x?.key, x?.value]) : Object.entries(value);
  return pairs.filter(([name]) => name).map(([name, item]) => `${name}=${item ?? ''}`).join('\n');
};

const lookup = (field: ConnectorField, ...configs: any[]): string => {
  for (const config of configs) {
    for (const key of [field.key, ...(field.aliases || [])]) {
      const value = config?.[key];
      if (value === undefined || value === null || value === '') continue;
      const text = textValue(value);
      return field.key === 'headers' && typeof value === 'object' ? text.replace(/^([^=\n]+)=/gm, '$1: ') : text;
    }
  }
  return '';
};

export const tableNameOf = (item: any): string => String(item?.modelTable || item?.table || item?.name || '').trim();

export function initialConnectorState(type: string, sourceConfig: any, sourceTables: any[], current?: any): Record<string, any> {
  const form = CONNECTOR_FORMS[type];
  const saved = current?.connection_config;
  const state: Record<string, any> = {};
  form.fields.forEach(field => {
    // Credentials are never sent to the browser, so they always start blank.
    const found = field.secret ? '' : lookup(field, saved, sourceConfig);
    // A deliberately cleared optional setting must not return to its default.
    state[field.key] = found || (saved && field.key in saved ? '' : field.initial || '');
  });
  if (type === 'web_api' && !['none', 'bearer', 'api_key'].includes(state.authMode)) state.authMode = 'none';
  if (type === 'web_api' && !saved && sourceConfig?.apiKeyName) state.authMode = 'api_key';
  const mapped = new Map((current?.table_mappings || []).map((m: any) => [String(m?.table || '').trim(), m]));
  state.mappings = sourceTables.map((item: any) => {
    const table = tableNameOf(item), old: any = mapped.get(table);
    return { table, query: old?.query || item.query || '', url: old?.url || item.url || '', sheet: old?.sheet || item.sheet || '', storage_path: item.managedStoragePath || old?.storage_path || '' };
  }).filter((item: any) => item.table);
  return state;
}

const visibleFields = (type: string, state: Record<string, any>) => CONNECTOR_FORMS[type].fields.filter(field => !field.when || field.when(state));

const signInMode = (values: any): string => String(values?.authMode || values?.connectionMode || '');

/** A saved credential may stay blank, but only while its sign-in method is unchanged. */
const keepsSaved = (type: string, field: ConnectorField, state: Record<string, any>, current?: any) =>
  Boolean(current && connectorType(current.source_type) === type && field.secret && signInMode(current.connection_config) === signInMode(state));

export function missingConnectorFields(type: string, state: Record<string, any>, current?: any): string[] {
  const missing = visibleFields(type, state)
    .filter(field => field.required && !String(state[field.key] || '').trim() && !keepsSaved(type, field, state, current))
    .map(field => field.label.replace(' *', ''));
  if (type === 'oracle' && !state.serviceName && !state.sid) missing.push('Service name or SID');
  if (CONNECTOR_FORMS[type].tables === 'query') {
    state.mappings.forEach((item: any) => { if (!String(item.query || '').trim()) missing.push(`Query for ${item.table}`); });
  }
  return missing;
}

export function connectorPayload(type: string, sourceType: string, name: string, state: Record<string, any>, current?: any) {
  const form = CONNECTOR_FORMS[type];
  const config: Record<string, any> = {}, credentials: Record<string, any> = {};
  visibleFields(type, state).forEach(field => {
    const value = String(state[field.key] ?? '').trim();
    if (field.secret) { if (value) credentials[field.key] = value; }
    else if (value || current) config[field.key] = field.key === 'port' && value ? Number(value) : value;
  });
  // Switching the sign-in method must not leave the previous secret in use.
  const secrets = form.fields.filter(field => field.secret && !credentials[field.key]).flatMap(field => [field.key, ...(field.aliases || [])]);
  let clear: string[] = current && signInMode(current.connection_config) !== signInMode(state) ? secrets : [];
  let authentication: string = form.authentication(state);
  if (current && form.tables === 'url') {
    if (credentials.accessToken) clear = ['url'];
    else if (/[?&](sig|signature|x-amz-signature|x-goog-signature)=/i.test(config.url)) clear = secrets;
    else authentication = current.authentication_method || authentication;
  }
  return {
    id: current?.id,
    name,
    source_type: sourceType,
    connection_config: config,
    credentials,
    clear_credentials: clear,
    authentication_method: authentication,
    privacy_level: 'organizational',
    encrypted_transport: !('sslmode' in config) || config.sslmode === 'require',
    table_mappings: state.mappings.map((item: any) => ({
      table: item.table,
      ...(form.tables === 'query' ? { query: String(item.query || '').trim() } : {}),
      // One storage connection can serve several files; a single file uses the URL above.
      ...(form.tables === 'url' ? { url: state.mappings.length > 1 ? String(item.url || '').trim() || config.url : '', sheet: item.sheet || '' } : {}),
      storage_path: item.storage_path || '',
    })),
  };
}

export function ConnectorFields({ type, state, current, onChange, styles }: {
  type: string;
  state: Record<string, any>;
  current?: any;
  onChange: (next: Record<string, any>) => void;
  styles: { label: React.CSSProperties; control: React.CSSProperties; grid: React.CSSProperties };
}) {
  const form = CONNECTOR_FORMS[type];
  const set = (key: string, value: string) => onChange({ ...state, [key]: value });
  const setMapping = (index: number, patch: any) => onChange({ ...state, mappings: state.mappings.map((item: any, i: number) => i === index ? { ...item, ...patch } : item) });
  const area: React.CSSProperties = { ...styles.control, height: 'auto', minHeight: 64, fontFamily: 'ui-monospace, Consolas, monospace', fontSize: 12, resize: 'vertical' };
  const perTable = form.tables === 'query' || (form.tables === 'url' && state.mappings.length > 1);
  return <>
    <div style={styles.grid}>
      {visibleFields(type, state).map(field => {
        const saved = keepsSaved(type, field, state, current);
        const common = {
          className: 'pbi-settings-control', name: `vtab-${type}-${field.key}`, value: state[field.key] ?? '',
          placeholder: saved ? 'Leave blank to keep the saved value' : field.placeholder, autoComplete: field.secret ? 'new-password' : 'off', spellCheck: false,
        };
        return <label key={field.key} style={{ ...styles.label, alignContent: 'start', ...(field.wide ? { gridColumn: '1 / -1' } : {}) }}>{field.label}
          {field.kind === 'select' ? <select className="pbi-settings-control" value={state[field.key]} onChange={e => set(field.key, e.target.value)} style={styles.control}>{field.options!.map(([value, text]) => <option key={value} value={value}>{text}</option>)}</select>
            : field.kind === 'textarea' ? <textarea {...common} rows={3} onChange={e => set(field.key, e.target.value)} style={area} />
            : <input {...common} type={field.secret ? 'password' : 'text'} onChange={e => set(field.key, e.target.value)} style={styles.control} />}
        </label>;
      })}
    </div>
    {perTable && !!state.mappings.length && <div style={{ marginTop: 14 }}>
      <span style={{ fontSize: 12, fontWeight: 700 }}>{form.tables === 'query' ? 'Source query for each model table' : 'Object URL for each model table'}</span>
      <div style={{ display: 'grid', gap: 10, marginTop: 8 }}>
        {state.mappings.map((item: any, index: number) => <label key={item.table} style={styles.label}>{item.table}
          {form.tables === 'query'
            ? <textarea className="pbi-settings-control" rows={2} spellCheck={false} value={item.query} placeholder={form.queryHint || 'SELECT * FROM schema.table'} onChange={e => setMapping(index, { query: e.target.value })} style={area} />
            : <input className="pbi-settings-control" autoComplete="off" value={item.url} placeholder="Leave blank to use the object URL above" onChange={e => setMapping(index, { url: e.target.value })} style={styles.control} />}
        </label>)}
      </div>
    </div>}
  </>;
}
