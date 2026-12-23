-- Persist the minimum safe selector needed for domain-specific outcome reconciliation.
ALTER TABLE {{schema}}.frank_control_operations
    ADD COLUMN IF NOT EXISTS request_context JSONB NOT NULL DEFAULT '{}'::jsonb;

DO $$ BEGIN
    ALTER TABLE {{schema}}.frank_control_operations
        ADD CONSTRAINT frank_control_operations_request_context_object
        CHECK (jsonb_typeof(request_context) = 'object');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
