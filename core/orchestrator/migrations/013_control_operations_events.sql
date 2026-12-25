-- Durable Control API operations and ordered event history.
-- State transitions and their corresponding events are committed atomically.
CREATE TABLE IF NOT EXISTS {{schema}}.frank_control_operations (
    operation_id TEXT PRIMARY KEY CHECK (char_length(operation_id) BETWEEN 1 AND 128),
    operation_type TEXT NOT NULL CHECK (char_length(operation_type) BETWEEN 1 AND 128),
    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    submitted_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    progress_percent DOUBLE PRECISION CHECK (progress_percent IS NULL OR progress_percent BETWEEN 0 AND 100),
    result JSONB NOT NULL DEFAULT '{}'::jsonb,
    error_code TEXT,
    error_message TEXT,
    error_retryable BOOLEAN,
    version BIGINT NOT NULL DEFAULT 1 CHECK (version > 0),
    CHECK (
        (state = 'failed' AND error_code IS NOT NULL AND error_message IS NOT NULL AND error_retryable IS NOT NULL)
        OR (state <> 'failed' AND error_code IS NULL AND error_message IS NULL AND error_retryable IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS frank_control_operations_state_updated_idx
    ON {{schema}}.frank_control_operations (state, updated_at);

CREATE TABLE IF NOT EXISTS {{schema}}.frank_control_events (
    event_id TEXT PRIMARY KEY CHECK (char_length(event_id) BETWEEN 1 AND 128),
    operation_id TEXT NOT NULL REFERENCES {{schema}}.frank_control_operations(operation_id) ON DELETE CASCADE,
    sequence BIGINT NOT NULL CHECK (sequence > 0),
    event_type TEXT NOT NULL CHECK (char_length(event_type) BETWEEN 1 AND 128),
    occurred_at TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (operation_id, sequence)
);

CREATE INDEX IF NOT EXISTS frank_control_events_replay_idx
    ON {{schema}}.frank_control_events (operation_id, sequence);
