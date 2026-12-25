-- Bounded, redacted harness output is stored separately from attempt metadata.
CREATE TABLE IF NOT EXISTS {{schema}}.frank_execution_results (
    task_id UUID NOT NULL REFERENCES {{schema}}.frank_tasks(id),
    attempt_id UUID PRIMARY KEY REFERENCES {{schema}}.frank_execution_attempts(id),
    status TEXT NOT NULL CHECK (
        status IN ('succeeded', 'failed', 'interrupted', 'cancelled')
    ),
    output TEXT NOT NULL CHECK (char_length(output) <= 1000000),
    created_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS frank_execution_results_task_created_idx
    ON {{schema}}.frank_execution_results (task_id, created_at);
