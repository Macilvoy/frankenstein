-- Optional, evidence-backed routing profile activation for evaluation promotions.
ALTER TABLE {{schema}}.frank_evaluation_promotions
    ADD COLUMN IF NOT EXISTS routing_profile JSONB;

ALTER TABLE {{schema}}.frank_evaluation_promotions
    DROP CONSTRAINT IF EXISTS frank_evaluation_promotions_routing_profile_object;

ALTER TABLE {{schema}}.frank_evaluation_promotions
    ADD CONSTRAINT frank_evaluation_promotions_routing_profile_object
    CHECK (routing_profile IS NULL OR jsonb_typeof(routing_profile) = 'object');

CREATE UNIQUE INDEX IF NOT EXISTS frank_evaluation_one_active_routing_target_idx
    ON {{schema}}.frank_evaluation_promotions
       (lower(routing_profile->>'harness_id'), lower(routing_profile->>'model_id'))
    WHERE state = 'promoted' AND routing_profile IS NOT NULL;
