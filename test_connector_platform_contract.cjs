// Contract: every connector Desktop 6.0.0 can publish has a Services form and refresh route.
const fs = require('node:fs'), assert = require('node:assert');
const read = path => fs.readFileSync(`${__dirname}/${path}`, 'utf8');
const forms = read('src/v11/connectorForms.tsx'), settings = read('src/v11/SimpleSemanticModelSettings.tsx'), bridge = read('api/app/data_bridge.py'), migration = read('api/supabase_migrations/021_connector_platform.sql');
for (const type of ['supabase_db', 'oracle', 'databricks', 'bigquery', 'mongodb', 'web_api', 'azure_blob', 'adls_gen2', 's3', 'gcs']) {
  assert.match(forms, new RegExp(`^  ${type}: `, 'm'), `form for ${type}`);
  assert.ok(bridge.includes(`"${type}"`), `refresh routing for ${type}`);
  assert.ok(migration.includes(`'${type}'`), `schedule constraint for ${type}`);
}
assert.ok(forms.includes("key: 'catalog', label: 'Catalog *', required: true") && forms.includes("key: 'schema', label: 'Schema *', required: true"));
assert.ok(forms.includes("autoComplete: field.secret ? 'new-password' : 'off'"));
for (const kept of ['Google Sheets URL', 'Account identifier', '4. Scheduled refresh', 'Notify on failure', 'Notify on success']) assert.ok(settings.includes(kept), kept);
console.log('Connector platform contract passed.');
