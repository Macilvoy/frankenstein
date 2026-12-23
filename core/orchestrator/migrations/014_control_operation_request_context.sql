-- Persist the minimum safe selector needed for domain-specific outcome reconciliation.
ALTER TABLE {{schema}}.frank_control_operations
    ADD COLUMN IF NOT EXISTS request_context JSONB NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(request_context) = 'object');
