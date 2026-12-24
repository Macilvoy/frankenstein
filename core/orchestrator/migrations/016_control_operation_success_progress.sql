-- A succeeded operation is complete and must expose terminal progress.
ALTER TABLE {{schema}}.frank_control_operations
    ADD CONSTRAINT frank_control_operations_success_progress_check
    CHECK (
        state <> 'succeeded'
        OR (progress_percent IS NOT NULL AND progress_percent = 100)
    );
