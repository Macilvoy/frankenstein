-- Durable, privacy-minimal evaluation definitions and measured task metrics.
CREATE TABLE IF NOT EXISTS {{schema}}.frank_evaluation_experiments (
    experiment_id TEXT PRIMARY KEY CHECK (char_length(experiment_id) BETWEEN 1 AND 128),
    created_at TIMESTAMPTZ NOT NULL,
    definition JSONB NOT NULL CHECK (jsonb_typeof(definition) = 'object')
);

CREATE TABLE IF NOT EXISTS {{schema}}.frank_evaluation_samples (
    experiment_id TEXT NOT NULL REFERENCES {{schema}}.frank_evaluation_experiments(experiment_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL CHECK (char_length(run_id) BETWEEN 1 AND 128),
    task_id TEXT NOT NULL CHECK (char_length(task_id) BETWEEN 1 AND 512),
    workload_id TEXT NOT NULL CHECK (char_length(workload_id) BETWEEN 1 AND 256),
    dataset_version TEXT NOT NULL CHECK (char_length(dataset_version) BETWEEN 1 AND 128),
    variant TEXT NOT NULL CHECK (char_length(variant) BETWEEN 1 AND 128),
    outcome TEXT NOT NULL CHECK (outcome IN ('succeeded', 'failed', 'partial', 'cancelled')),
    measured_at TIMESTAMPTZ NOT NULL,
    metrics JSONB NOT NULL CHECK (jsonb_typeof(metrics) = 'object'),
    PRIMARY KEY (experiment_id, run_id)
);

CREATE INDEX IF NOT EXISTS frank_evaluation_samples_variant_idx
    ON {{schema}}.frank_evaluation_samples (experiment_id, variant, measured_at, run_id);
CREATE INDEX IF NOT EXISTS frank_evaluation_samples_workload_idx
    ON {{schema}}.frank_evaluation_samples (experiment_id, workload_id, dataset_version, task_id);
