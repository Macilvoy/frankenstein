-- Durable native harness identity for foreground evaluation executions.
-- Prompt/context and raw execution output are deliberately excluded.
CREATE TABLE IF NOT EXISTS {{schema}}.frank_evaluation_native_attempts (
    experiment_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL CHECK (char_length(task_id) BETWEEN 1 AND 512),
    attempt_id TEXT NOT NULL CHECK (char_length(attempt_id) BETWEEN 1 AND 128),
    role_id TEXT NOT NULL CHECK (char_length(role_id) BETWEEN 1 AND 128),
    harness_id TEXT NOT NULL CHECK (harness_id IN ('hermes', 'omp')),
    model_id TEXT NOT NULL CHECK (char_length(model_id) BETWEEN 1 AND 256),
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'interrupted', 'cancelled')),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    failure_category TEXT,
    metadata JSONB NOT NULL CHECK (jsonb_typeof(metadata) = 'object'),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (experiment_id, run_id),
    UNIQUE (experiment_id, attempt_id),
    FOREIGN KEY (experiment_id, run_id)
        REFERENCES {{schema}}.frank_evaluation_runs(experiment_id, run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS frank_evaluation_native_attempt_status_idx
    ON {{schema}}.frank_evaluation_native_attempts (experiment_id, status, updated_at DESC);
