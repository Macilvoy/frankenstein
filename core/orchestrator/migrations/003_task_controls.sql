-- Durable cooperative worker controls.
CREATE TABLE IF NOT EXISTS {{schema}}.frank_task_controls (
    task_id UUID PRIMARY KEY REFERENCES {{schema}}.frank_tasks(id),
    action TEXT NOT NULL CHECK (action IN ('pause', 'cancel')),
    requested_by TEXT NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
