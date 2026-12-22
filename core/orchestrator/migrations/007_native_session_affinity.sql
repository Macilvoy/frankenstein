CREATE TABLE IF NOT EXISTS {{schema}}.frank_native_session_affinities (
    scope_hash TEXT PRIMARY KEY CHECK (scope_hash ~ '^[a-f0-9]{64}$'),
    project_id TEXT,
    checkout_id UUID,
    harness_id TEXT NOT NULL CHECK (char_length(harness_id) BETWEEN 1 AND 128),
    model_id TEXT NOT NULL CHECK (char_length(model_id) BETWEEN 1 AND 255),
    role_id TEXT NOT NULL CHECK (char_length(role_id) BETWEEN 1 AND 128),
    native_session_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('available', 'reserved', 'uncertain')),
    owner_worker_id TEXT,
    owner_task_id UUID,
    owner_attempt_id UUID,
    reserved_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (state = 'available' AND owner_worker_id IS NULL
            AND owner_task_id IS NULL AND owner_attempt_id IS NULL)
        OR
        (state IN ('reserved', 'uncertain') AND owner_worker_id IS NOT NULL
            AND owner_task_id IS NOT NULL AND owner_attempt_id IS NOT NULL)
    ),
    CHECK (
        (owner_task_id IS NULL AND owner_attempt_id IS NULL)
        OR (owner_task_id IS NOT NULL AND owner_attempt_id IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS frank_native_session_affinities_owner_idx
    ON {{schema}}.frank_native_session_affinities
        (owner_worker_id, owner_task_id, owner_attempt_id)
    WHERE state IN ('reserved', 'uncertain');
