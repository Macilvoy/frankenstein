CREATE UNIQUE INDEX IF NOT EXISTS frank_execution_attempts_id_task_idx
    ON {{schema}}.frank_execution_attempts (id, task_id);

CREATE TABLE IF NOT EXISTS {{schema}}.frank_execution_artifacts (
    task_id UUID NOT NULL REFERENCES {{schema}}.frank_tasks(id),
    attempt_id UUID NOT NULL REFERENCES {{schema}}.frank_execution_attempts(id),
    artifact_id TEXT NOT NULL CHECK (artifact_id ~ '^[a-f0-9]{64}$'),
    name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 255),
    media_type TEXT NOT NULL CHECK (char_length(media_type) BETWEEN 3 AND 127),
    size_bytes BIGINT NOT NULL CHECK (size_bytes BETWEEN 0 AND 52428800),
    sha256 TEXT NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
    content BYTEA NOT NULL CHECK (octet_length(content) <= 52428800),
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (attempt_id, artifact_id),
    FOREIGN KEY (attempt_id, task_id)
        REFERENCES {{schema}}.frank_execution_attempts (id, task_id),
    CHECK (octet_length(content) = size_bytes)
);

CREATE INDEX IF NOT EXISTS frank_execution_artifacts_task_attempt_idx
    ON {{schema}}.frank_execution_artifacts (task_id, attempt_id, name);
