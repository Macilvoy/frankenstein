-- Durable evaluation run reservations, terminal outcomes, decisions, and promotion audit.
CREATE TABLE IF NOT EXISTS {{schema}}.frank_evaluation_runs (
    experiment_id TEXT NOT NULL REFERENCES {{schema}}.frank_evaluation_experiments(experiment_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL CHECK (char_length(run_id) BETWEEN 1 AND 128),
    task_id TEXT NOT NULL CHECK (char_length(task_id) BETWEEN 1 AND 512),
    workload_id TEXT NOT NULL CHECK (char_length(workload_id) BETWEEN 1 AND 256),
    dataset_version TEXT NOT NULL CHECK (char_length(dataset_version) BETWEEN 1 AND 128),
    variant TEXT NOT NULL CHECK (char_length(variant) BETWEEN 1 AND 128),
    state TEXT NOT NULL CHECK (state IN ('running', 'completed', 'failed')),
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    failure_category TEXT,
    PRIMARY KEY (experiment_id, run_id),
    CHECK ((state = 'running' AND finished_at IS NULL) OR
           (state IN ('completed', 'failed') AND finished_at IS NOT NULL)),
    CHECK ((state = 'failed' AND failure_category IS NOT NULL) OR
           (state <> 'failed' AND failure_category IS NULL)),
    CHECK (failure_category IS NULL OR failure_category ~ '^[a-z][a-z0-9_]{0,63}
);

CREATE INDEX IF NOT EXISTS frank_evaluation_runs_state_idx
    ON {{schema}}.frank_evaluation_runs (experiment_id, state, started_at);

-- Preserve completed samples already written before the run ledger existed.
INSERT INTO {{schema}}.frank_evaluation_runs
    (experiment_id, run_id, task_id, workload_id, dataset_version, variant,
     state, started_at, finished_at)
SELECT experiment_id, run_id, task_id, workload_id, dataset_version, variant,
       'completed', measured_at, measured_at
FROM {{schema}}.frank_evaluation_samples
ON CONFLICT (experiment_id, run_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS {{schema}}.frank_evaluation_decisions (
    decision_id TEXT PRIMARY KEY CHECK (char_length(decision_id) BETWEEN 1 AND 128),
    experiment_id TEXT NOT NULL REFERENCES {{schema}}.frank_evaluation_experiments(experiment_id) ON DELETE CASCADE,
    comparison_variant TEXT NOT NULL CHECK (char_length(comparison_variant) BETWEEN 1 AND 128),
    status TEXT NOT NULL CHECK (status IN ('accepted', 'rejected', 'no_improvement', 'insufficient_data')),
    paired_sample_count INTEGER NOT NULL CHECK (paired_sample_count >= 0),
    policy JSONB NOT NULL CHECK (jsonb_typeof(policy) = 'object'),
    reasons JSONB NOT NULL CHECK (jsonb_typeof(reasons) = 'array'),
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (decision_id, experiment_id, comparison_variant)
);

CREATE INDEX IF NOT EXISTS frank_evaluation_decisions_experiment_idx
    ON {{schema}}.frank_evaluation_decisions (experiment_id, created_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.frank_evaluation_promotions (
    promotion_id TEXT PRIMARY KEY CHECK (char_length(promotion_id) BETWEEN 1 AND 128),
    experiment_id TEXT NOT NULL REFERENCES {{schema}}.frank_evaluation_experiments(experiment_id) ON DELETE CASCADE,
    decision_id TEXT NOT NULL,
    variant TEXT NOT NULL CHECK (char_length(variant) BETWEEN 1 AND 128),
    state TEXT NOT NULL CHECK (state IN ('promoted', 'rolled_back')),
    target_fingerprint TEXT NOT NULL CHECK (target_fingerprint ~ '^[0-9a-f]{64}$'),
    previous_fingerprint TEXT NOT NULL,
    rollback_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    CHECK (previous_fingerprint ~ '^[0-9a-f]{64}
    CHECK ((state = 'promoted' AND rollback_reason IS NULL) OR
           (state = 'rolled_back' AND rollback_reason IS NOT NULL)),
    FOREIGN KEY (decision_id, experiment_id, variant)
        REFERENCES {{schema}}.frank_evaluation_decisions(decision_id, experiment_id, comparison_variant)
);

CREATE INDEX IF NOT EXISTS frank_evaluation_promotions_experiment_idx
    ON {{schema}}.frank_evaluation_promotions (experiment_id, created_at DESC);
)
);

CREATE INDEX IF NOT EXISTS frank_evaluation_runs_state_idx
    ON {{schema}}.frank_evaluation_runs (experiment_id, state, started_at);

-- Preserve completed samples already written before the run ledger existed.
INSERT INTO {{schema}}.frank_evaluation_runs
    (experiment_id, run_id, task_id, workload_id, dataset_version, variant,
     state, started_at, finished_at)
SELECT experiment_id, run_id, task_id, workload_id, dataset_version, variant,
       'completed', measured_at, measured_at
FROM {{schema}}.frank_evaluation_samples
ON CONFLICT (experiment_id, run_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS {{schema}}.frank_evaluation_decisions (
    decision_id TEXT PRIMARY KEY CHECK (char_length(decision_id) BETWEEN 1 AND 128),
    experiment_id TEXT NOT NULL REFERENCES {{schema}}.frank_evaluation_experiments(experiment_id) ON DELETE CASCADE,
    comparison_variant TEXT NOT NULL CHECK (char_length(comparison_variant) BETWEEN 1 AND 128),
    status TEXT NOT NULL CHECK (status IN ('accepted', 'rejected', 'no_improvement', 'insufficient_data')),
    paired_sample_count INTEGER NOT NULL CHECK (paired_sample_count >= 0),
    policy JSONB NOT NULL CHECK (jsonb_typeof(policy) = 'object'),
    reasons JSONB NOT NULL CHECK (jsonb_typeof(reasons) = 'array'),
    created_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS frank_evaluation_decisions_experiment_idx
    ON {{schema}}.frank_evaluation_decisions (experiment_id, created_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.frank_evaluation_promotions (
    promotion_id TEXT PRIMARY KEY CHECK (char_length(promotion_id) BETWEEN 1 AND 128),
    experiment_id TEXT NOT NULL REFERENCES {{schema}}.frank_evaluation_experiments(experiment_id) ON DELETE CASCADE,
    decision_id TEXT NOT NULL REFERENCES {{schema}}.frank_evaluation_decisions(decision_id),
    variant TEXT NOT NULL CHECK (char_length(variant) BETWEEN 1 AND 128),
    state TEXT NOT NULL CHECK (state IN ('promoted', 'rolled_back')),
    target_fingerprint TEXT NOT NULL CHECK (target_fingerprint ~ '^[0-9a-f]{64}$'),
    previous_fingerprint TEXT,
    rollback_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    CHECK (previous_fingerprint IS NULL OR previous_fingerprint ~ '^[0-9a-f]{64}$'),
    CHECK ((state = 'promoted' AND rollback_reason IS NULL) OR
           (state = 'rolled_back' AND rollback_reason IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS frank_evaluation_promotions_experiment_idx
    ON {{schema}}.frank_evaluation_promotions (experiment_id, created_at DESC);
),
    CHECK ((state = 'promoted' AND rollback_reason IS NULL) OR
           (state = 'rolled_back' AND rollback_reason IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS frank_evaluation_promotions_experiment_idx
    ON {{schema}}.frank_evaluation_promotions (experiment_id, created_at DESC);
)
);

CREATE INDEX IF NOT EXISTS frank_evaluation_runs_state_idx
    ON {{schema}}.frank_evaluation_runs (experiment_id, state, started_at);

-- Preserve completed samples already written before the run ledger existed.
INSERT INTO {{schema}}.frank_evaluation_runs
    (experiment_id, run_id, task_id, workload_id, dataset_version, variant,
     state, started_at, finished_at)
SELECT experiment_id, run_id, task_id, workload_id, dataset_version, variant,
       'completed', measured_at, measured_at
FROM {{schema}}.frank_evaluation_samples
ON CONFLICT (experiment_id, run_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS {{schema}}.frank_evaluation_decisions (
    decision_id TEXT PRIMARY KEY CHECK (char_length(decision_id) BETWEEN 1 AND 128),
    experiment_id TEXT NOT NULL REFERENCES {{schema}}.frank_evaluation_experiments(experiment_id) ON DELETE CASCADE,
    comparison_variant TEXT NOT NULL CHECK (char_length(comparison_variant) BETWEEN 1 AND 128),
    status TEXT NOT NULL CHECK (status IN ('accepted', 'rejected', 'no_improvement', 'insufficient_data')),
    paired_sample_count INTEGER NOT NULL CHECK (paired_sample_count >= 0),
    policy JSONB NOT NULL CHECK (jsonb_typeof(policy) = 'object'),
    reasons JSONB NOT NULL CHECK (jsonb_typeof(reasons) = 'array'),
    created_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS frank_evaluation_decisions_experiment_idx
    ON {{schema}}.frank_evaluation_decisions (experiment_id, created_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.frank_evaluation_promotions (
    promotion_id TEXT PRIMARY KEY CHECK (char_length(promotion_id) BETWEEN 1 AND 128),
    experiment_id TEXT NOT NULL REFERENCES {{schema}}.frank_evaluation_experiments(experiment_id) ON DELETE CASCADE,
    decision_id TEXT NOT NULL REFERENCES {{schema}}.frank_evaluation_decisions(decision_id),
    variant TEXT NOT NULL CHECK (char_length(variant) BETWEEN 1 AND 128),
    state TEXT NOT NULL CHECK (state IN ('promoted', 'rolled_back')),
    target_fingerprint TEXT NOT NULL CHECK (target_fingerprint ~ '^[0-9a-f]{64}$'),
    previous_fingerprint TEXT,
    rollback_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    CHECK (previous_fingerprint IS NULL OR previous_fingerprint ~ '^[0-9a-f]{64}$'),
    CHECK ((state = 'promoted' AND rollback_reason IS NULL) OR
           (state = 'rolled_back' AND rollback_reason IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS frank_evaluation_promotions_experiment_idx
    ON {{schema}}.frank_evaluation_promotions (experiment_id, created_at DESC);
