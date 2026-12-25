-- Keep durable operation result JSON structurally consistent with lifecycle state.
ALTER TABLE {{schema}}.frank_control_operations
    ADD CONSTRAINT frank_control_operations_result_state_check
    CHECK (
        jsonb_typeof(result) = 'object'
        AND (state = 'succeeded' OR result = '{}'::jsonb)
    );
