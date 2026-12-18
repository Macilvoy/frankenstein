-- Durable retry scheduling.
-- Existing tasks remain immediately claimable because available_at is NULL.
ALTER TABLE {{schema}}.frank_tasks
    ADD COLUMN IF NOT EXISTS available_at TIMESTAMPTZ NULL;

CREATE INDEX IF NOT EXISTS frank_tasks_due_ready_idx
    ON {{schema}}.frank_tasks (available_at, created_at)
    WHERE status = 'ready';
