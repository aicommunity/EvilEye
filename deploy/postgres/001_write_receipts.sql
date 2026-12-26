-- Run against the application database before starting an upgraded writer.
-- The default EvilEye writer uses public. For a custom search_path, apply
-- the same DDL in the actual writer schema and verify resolution as that role.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
SET LOCAL search_path = pg_catalog, public;

CREATE TABLE IF NOT EXISTS public.evileye_write_receipts (
    operation_id uuid PRIMARY KEY,
    result jsonb,
    committed_at timestamptz NOT NULL DEFAULT now()
);

-- IF NOT EXISTS also succeeds for an incompatible pre-existing relation.
-- Refuse the upgrade without dropping or rewriting existing data.
DO $check$
DECLARE
    receipts regclass := 'public.evileye_write_receipts'::regclass;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_class
        WHERE oid = receipts AND relkind = 'r' AND relpersistence = 'p'
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_attribute a
        JOIN pg_constraint c ON c.conrelid = a.attrelid
        WHERE a.attrelid = receipts AND a.attname = 'operation_id'
          AND a.atttypid = 'uuid'::regtype AND a.attnotnull
          AND c.contype = 'p' AND c.conkey = ARRAY[a.attnum] AND NOT c.condeferrable
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = receipts AND attname = 'result'
          AND atttypid = 'jsonb'::regtype AND NOT attnotnull
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = receipts AND attname = 'committed_at'
          AND atttypid = 'timestamptz'::regtype AND attnotnull AND atthasdef
    ) THEN
        RAISE EXCEPTION 'Incompatible public.evileye_write_receipts. Check schema before upgrading';
    END IF;
END;
$check$;
COMMIT;
