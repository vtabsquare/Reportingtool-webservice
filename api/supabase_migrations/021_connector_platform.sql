-- Connector platform: allow scheduled refresh for every source type the
-- Services worker can execute. Non-destructive; apply after 020.
-- The previous constraint also omitted snowflake.

ALTER TABLE public.scheduled_jobs DROP CONSTRAINT IF EXISTS scheduled_jobs_source_type_check;
ALTER TABLE public.scheduled_jobs ADD CONSTRAINT scheduled_jobs_source_type_check CHECK (
  source_type IN (
    'semantic_model','google_sheets','postgresql','postgres','redshift','sqlserver','synapse',
    'fabric_warehouse','mysql','mariadb','snowflake','supabase','supabase_db','oracle','oracledb',
    'databricks','bigquery','mongodb','web_api','azure_blob','adls_gen2','s3','aws_s3','gcs'
  )
);
