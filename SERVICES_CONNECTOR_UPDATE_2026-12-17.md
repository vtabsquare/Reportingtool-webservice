# Services connector update (Desktop 6.0.0 parity)

Based on `SERVICES_UPDATE_FROM_LATESTT_DESKTOP_6.0.0.md`.

## To deploy

1. Extract over the existing Services folder. `web.env`, `data/` and `*.db` are not in the package, so yours are kept.
2. `pip install -r api/requirements.txt` (adds oracledb, databricks-sql-connector, google-cloud-bigquery, db-dtypes, pymongo).
3. Run `api/supabase_migrations/021_connector_platform.sql` in Supabase. Until then the database rejects schedules stored with a new source type.
4. `dist-web` is already rebuilt. To rebuild: `npm run build:web`.

## What was updated

| MD section | Change | Files |
|---|---|---|
| 1 Dependencies | Five database drivers; PyInstaller hidden imports | `api/requirements.txt`, `api/*.spec` |
| 2 Connectors | Supabase, Oracle, Databricks, BigQuery, MongoDB, Web API, Azure Blob, ADLS Gen2, S3, GCS: test, browse tables, import | `api/app/connectors.py`, `local_engine.py` |
| 3 Refresh | Services refreshes all of these directly, without a Data Bridge. Existing worker logic is kept | `data_bridge.py`, `refresh_worker.py` |
| 4 Secrets | Nested credentials are encrypted at rest, masked in the browser and removed from published models and packages. Signed URLs are stored with the encrypted credentials | `storage.py`, `supabase_store.py`, `package_service.py`, `reporting_service.py` |
| 5 Routes | Listed below | `server.py` |
| 6 Table rename | Renaming a table updates measures, relationships, formats and visuals | `server.py` |
| 7 Settings UI | A form for each new connector, including required `Catalog *` and `Schema *` for Databricks | `src/v11/connectorForms.tsx` (new), `SimpleSemanticModelSettings.tsx`, `SemanticModelService.tsx`, `AdminWorkbench.tsx` |

New routes: `GET/POST /data/status`, `POST /data/refresh`, `GET /database/connections`, `POST /database/connections/reconnect`,
`POST /cloud/connections/reconnect`, `POST /files/rebind`, `PUT /transform/queries/{id}/name`, `POST /measures/delete` (all under `/api/v1`).
A refresh loads beside the current data and replaces it only when every table has loaded and passed the column check.

## Existing problems fixed on the way

- Editing a connection with a blank password erased the saved password.
- Two sources of the same type shared one connection in the settings page.
- PostgreSQL and Snowflake forms sent an `authentication_method` that migration 011 does not allow.
- The schedule constraint did not allow Snowflake.
- `dataSources` was dropped when a project was saved.

## Not done

- **MD sections 6 and 7, newer Desktop engine and visual files** (DAX engine, measure registry, map, canvas, theme, report workbench): the Desktop source was not supplied.
- **AI measure routes**: release 6.1.5 removed them on purpose and `test_manual_measure_only_615.py` enforces that.

Unchanged, as the MD asks: `PublishedViewer.tsx`, `Chart.tsx`, `MatrixVisual.tsx`, `styles.css`, `email_worker.py`, `automation_worker.py`, `rls_runtime.py`, `update_agent.py`.

## Test results

- Backend: 274 passed, 12 failed, 3 files could not load. The original code has the same 12 failures and the same 3 load errors (plus one fixed here).
- One further test, `test_chart_execution_is_not_serialized_by_the_ddl_lock`, hangs on both versions and was skipped.
- Drivers were tested with mocks. **No live database, storage account or Supabase project was used.**

## Check with live accounts

1. Databricks: publish from Desktop, configure in Services, refresh now, then a scheduled refresh.
2. Web API and MongoDB: the exact setting names Desktop publishes could not be confirmed; common spellings are accepted.

## Security items to act on (not changed)

- `web.env` in the shared archive holds live keys (Supabase service role, encryption key, Brevo, ticket key). Rotate them; re-encrypt saved credentials when changing the encryption key.
- `render.yaml` contains a hard-coded `VTAB_AGENT_TOKEN`. Rotate it and move it to a Render secret.
- `_workspace_user` in `server.py` accepts any long token starting with `eyJ` as Admin without verifying it. The new data and reconnect routes verify the token; older authoring routes do not.
- `storage.py` has a default administrator password.
