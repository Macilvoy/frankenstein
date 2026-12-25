ALTER TABLE {{schema}}.frank_native_session_affinities
    ADD COLUMN IF NOT EXISTS reconciled_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS reconciled_by TEXT,
    ADD COLUMN IF NOT EXISTS reconciliation_reason TEXT;

ALTER TABLE {{schema}}.frank_native_session_affinities
    ADD CONSTRAINT frank_native_session_affinities_reconciliation_audit_check
    CHECK (
        (reconciled_at IS NULL AND reconciled_by IS NULL
            AND reconciliation_reason IS NULL)
        OR
        (reconciled_at IS NOT NULL AND reconciled_by IS NOT NULL
            AND reconciliation_reason IS NOT NULL)
    );
