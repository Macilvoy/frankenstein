-- Durable binding between authenticated supervisor lifecycle and terminal DB state.
CREATE TABLE IF NOT EXISTS {{schema}}.frank_supervisor_reconciliations (
    execution_id TEXT PRIMARY KEY CHECK (char_length(execution_id) BETWEEN 1 AND 128),
    task_id UUID NOT NULL REFERENCES {{schema}}.frank_tasks(id),
    attempt_id UUID NOT NULL UNIQUE REFERENCES {{schema}}.frank_execution_attempts(id),
    journal_sequence BIGINT NOT NULL CHECK (journal_sequence > 0),
    journal_sha256 CHAR(64) NOT NULL CHECK (journal_sha256 ~ '^[0-9a-f]{64}$'),
    capture_sequence BIGINT NOT NULL CHECK (capture_sequence >= 0),
    acknowledged_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (task_id, attempt_id)
);

CREATE INDEX IF NOT EXISTS frank_supervisor_reconciliations_task_idx
    ON {{schema}}.frank_supervisor_reconciliations (task_id, acknowledged_at);
