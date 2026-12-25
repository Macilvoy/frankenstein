-- Durable outbox for detached supervisor terminal acknowledgements.
-- The intent is written before task finalization; recovery must re-check that
-- the matching task and attempt are terminal before sending the remote ACK.
CREATE TABLE IF NOT EXISTS {{schema}}.frank_supervisor_terminal_ack_outbox (
    execution_id TEXT PRIMARY KEY CHECK (char_length(execution_id) BETWEEN 1 AND 128),
    task_id UUID NOT NULL REFERENCES {{schema}}.frank_tasks(id),
    attempt_id UUID NOT NULL UNIQUE REFERENCES {{schema}}.frank_execution_attempts(id),
    harness_id TEXT NOT NULL CHECK (char_length(harness_id) BETWEEN 1 AND 128),
    root_id TEXT NOT NULL CHECK (char_length(root_id) BETWEEN 1 AND 128),
    endpoint_id CHAR(32) NOT NULL CHECK (endpoint_id ~ '^[0-9a-f]{32}$'),
    supervisor_pid BIGINT NOT NULL CHECK (supervisor_pid > 0),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'acknowledged')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    acknowledged_at TIMESTAMPTZ,
    CHECK (
        (state = 'pending' AND acknowledged_at IS NULL)
        OR (state = 'acknowledged' AND acknowledged_at IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS frank_supervisor_terminal_ack_pending_idx
    ON {{schema}}.frank_supervisor_terminal_ack_outbox (created_at)
    WHERE state = 'pending';
