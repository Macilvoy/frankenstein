-- Redacted detached-supervisor output batches are durable independently of worker memory.
-- A sequence is idempotent: retrying the same sequence must reproduce the same bytes.
CREATE TABLE IF NOT EXISTS {{schema}}.frank_supervisor_output_batches (
    execution_id TEXT NOT NULL CHECK (char_length(execution_id) BETWEEN 1 AND 128),
    through_sequence BIGINT NOT NULL CHECK (through_sequence > 0),
    payload BYTEA NOT NULL CHECK (octet_length(payload) BETWEEN 1 AND 65536),
    payload_sha256 CHAR(64) NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (execution_id, through_sequence)
);

CREATE INDEX IF NOT EXISTS frank_supervisor_output_batches_created_idx
    ON {{schema}}.frank_supervisor_output_batches (execution_id, through_sequence);
