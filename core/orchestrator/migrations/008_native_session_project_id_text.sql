ALTER TABLE {{schema}}.frank_native_session_affinities
    ALTER COLUMN project_id TYPE TEXT
    USING project_id::text;
