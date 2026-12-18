-- Initial orchestration schema.
-- The migration runner substitutes the validated configured schema.
CREATE TABLE IF NOT EXISTS {{schema}}.frank_tasks (
    id UUID PRIMARY KEY,
    parent_task_id UUID NULL REFERENCES {{schema}}.frank_tasks(id),
    project_id TEXT NULL,
    checkout_id TEXT NULL,
    status TEXT NOT NULL,
    request JSONB NOT NULL,
    plan JSONB NULL,
    state JSONB NOT NULL DEFAULT '{}'::jsonb,
    version BIGINT NOT NULL DEFAULT 0 CHECK (version >= 0),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    current_attempt_id UUID NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS frank_tasks_status_created_idx
    ON {{schema}}.frank_tasks (status, created_at);

CREATE INDEX IF NOT EXISTS frank_tasks_project_created_idx
    ON {{schema}}.frank_tasks (project_id, created_at);

CREATE INDEX IF NOT EXISTS frank_tasks_parent_idx
    ON {{schema}}.frank_tasks (parent_task_id);

CREATE TABLE IF NOT EXISTS {{schema}}.frank_execution_attempts (
    id UUID PRIMARY KEY,
    task_id UUID NOT NULL REFERENCES {{schema}}.frank_tasks(id),
    attempt_number INTEGER NOT NULL CHECK (attempt_number > 0),
    status TEXT NOT NULL,
    role_id TEXT NULL,
    harness_id TEXT NULL,
    model_id TEXT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    failure_category TEXT NULL,
    started_at TIMESTAMPTZ NULL,
    finished_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (task_id, attempt_number)
);

CREATE INDEX IF NOT EXISTS frank_attempts_task_created_idx
    ON {{schema}}.frank_execution_attempts (task_id, created_at);

CREATE TABLE IF NOT EXISTS {{schema}}.frank_task_events (
    id UUID PRIMARY KEY,
    task_id UUID NOT NULL REFERENCES {{schema}}.frank_tasks(id),
    sequence BIGINT NOT NULL CHECK (sequence > 0),
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL,
    from_status TEXT NULL,
    to_status TEXT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    occurred_at TIMESTAMPTZ NOT NULL,
    UNIQUE (task_id, sequence)
);

CREATE INDEX IF NOT EXISTS frank_task_events_timeline_idx
    ON {{schema}}.frank_task_events (task_id, sequence);
