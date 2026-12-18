-- Durable worker leases.
CREATE TABLE IF NOT EXISTS {{schema}}.frank_worker_leases (
    task_id UUID PRIMARY KEY REFERENCES {{schema}}.frank_tasks(id),
    worker_id TEXT NOT NULL,
    lease_token UUID NOT NULL UNIQUE,
    leased_at TIMESTAMPTZ NOT NULL,
    heartbeat_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS frank_worker_leases_expiry_idx
    ON {{schema}}.frank_worker_leases (expires_at);
