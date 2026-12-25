-- Append-only human quality review evidence for completed evaluation runs.
CREATE TABLE IF NOT EXISTS {{schema}}.frank_evaluation_quality_reviews (
    review_id TEXT PRIMARY KEY CHECK (char_length(review_id) BETWEEN 1 AND 128),
    experiment_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    reviewer_id TEXT NOT NULL CHECK (char_length(reviewer_id) BETWEEN 1 AND 128),
    assessed_at TIMESTAMPTZ NOT NULL,
    criteria JSONB NOT NULL CHECK (jsonb_typeof(criteria) = 'array'),
    evidence_references JSONB NOT NULL CHECK (jsonb_typeof(evidence_references) = 'array'),
    quality_score DOUBLE PRECISION,
    FOREIGN KEY (experiment_id, run_id)
        REFERENCES {{schema}}.frank_evaluation_samples(experiment_id, run_id) ON DELETE CASCADE,
    CHECK (quality_score IS NULL OR (quality_score >= 0 AND quality_score <= 1))
);

CREATE INDEX IF NOT EXISTS frank_evaluation_quality_reviews_run_idx
    ON {{schema}}.frank_evaluation_quality_reviews (experiment_id, run_id, assessed_at DESC);
