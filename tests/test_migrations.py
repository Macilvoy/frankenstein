from pathlib import Path

from core.orchestrator.migrations import _migration_files, _split_sql_statements


def test_migration_split_ignores_semicolons_in_full_line_comments() -> None:
    sql = """-- A migration comment; with punctuation.
CREATE TABLE example (id INTEGER);
-- Another comment; still not SQL.
CREATE INDEX example_id_idx ON example (id);
"""
    assert _split_sql_statements(sql) == [
        "CREATE TABLE example (id INTEGER)",
        "CREATE INDEX example_id_idx ON example (id)",
    ]


def test_migration_split_ignores_comment_only_tail() -> None:
    assert _split_sql_statements(
        "CREATE TABLE example (id INTEGER);\n-- trailing note; not a statement\n"
    ) == ["CREATE TABLE example (id INTEGER)"]


def test_control_operation_event_migration_is_discovered_in_order() -> None:
    directory = Path(__file__).resolve().parents[1] / "core" / "orchestrator" / "migrations"
    migrations = _migration_files(directory)

    assert migrations[-9][0] == 13
    assert migrations[-9][1] == "control_operations_events"
    assert migrations[-8][0] == 14
    assert migrations[-8][1] == "control_operation_request_context"
    assert migrations[-7][0] == 15
    assert migrations[-7][1] == "control_operation_result_invariant"
    assert migrations[-6][0] == 16
    assert migrations[-6][1] == "control_operation_success_progress"
    assert migrations[-5][0] == 17
    assert migrations[-5][1] == "evaluation_experiments"
    assert migrations[-4][0] == 18
    assert migrations[-4][1] == "evaluation_run_lifecycle"
    assert migrations[-3][0] == 19
    assert migrations[-3][1] == "evaluation_quality_reviews"
    assert migrations[-2][0] == 20
    assert migrations[-2][1] == "evaluation_native_attempts"
    assert migrations[-1][0] == 21
    assert migrations[-1][1] == "evaluation_routing_activation"


def test_control_operation_result_migration_enforces_success_only_object_results() -> None:
    directory = Path(__file__).resolve().parents[1] / "core" / "orchestrator" / "migrations"
    migration = directory / "015_control_operation_result_invariant.sql"
    sql = migration.read_text(encoding="utf-8")

    assert "jsonb_typeof(result) = 'object'" in sql
    assert "state = 'succeeded' OR result = '{}'::jsonb" in sql


def test_control_operation_success_progress_migration_requires_exact_completion() -> None:
    directory = Path(__file__).resolve().parents[1] / "core" / "orchestrator" / "migrations"
    migration = directory / "016_control_operation_success_progress.sql"
    sql = migration.read_text(encoding="utf-8")

    assert "state <> 'succeeded'" in sql
    assert "progress_percent IS NOT NULL AND progress_percent = 100" in sql



def test_evaluation_migration_persists_only_structured_experiment_and_metric_records() -> None:
    directory = Path(__file__).resolve().parents[1] / "core" / "orchestrator" / "migrations"
    migration = directory / "017_evaluation_experiments.sql"
    sql = migration.read_text(encoding="utf-8")

    assert "frank_evaluation_experiments" in sql
    assert "frank_evaluation_samples" in sql
    assert "REFERENCES {{schema}}.frank_evaluation_experiments" in sql
    assert "outcome IN ('succeeded', 'failed', 'partial', 'cancelled')" in sql
    assert "jsonb_typeof(metrics) = 'object'" in sql



def test_evaluation_run_lifecycle_migration_records_reservations_and_audit() -> None:
    directory = Path(__file__).resolve().parents[1] / "core" / "orchestrator" / "migrations"
    migration = directory / "018_evaluation_run_lifecycle.sql"
    sql = migration.read_text(encoding="utf-8")

    assert "frank_evaluation_runs" in sql
    assert "frank_evaluation_decisions" in sql
    assert "frank_evaluation_promotions" in sql
    assert "ON CONFLICT (experiment_id, run_id) DO NOTHING" in sql
    assert "state IN ('running', 'completed', 'failed')" in sql



def test_evaluation_quality_review_migration_is_append_only_evidence_storage():
    directory = Path(__file__).resolve().parents[1] / "core" / "orchestrator" / "migrations"
    migration = directory / "019_evaluation_quality_reviews.sql"
    sql = migration.read_text(encoding="utf-8")
    assert "frank_evaluation_quality_reviews" in sql
    assert "REFERENCES {{schema}}.frank_evaluation_samples" in sql
    assert "jsonb_typeof(criteria) = 'array'" in sql
    assert "jsonb_typeof(evidence_references) = 'array'" in sql



def test_evaluation_run_lifecycle_migration_enforces_failure_state_consistency():
    directory = Path(__file__).resolve().parents[1] / "core" / "orchestrator" / "migrations"
    sql = (directory / "018_evaluation_run_lifecycle.sql").read_text(encoding="utf-8")
    assert "state = 'failed' AND failure_category IS NOT NULL" in sql
    assert "state <> 'failed' AND failure_category IS NULL" in sql
    assert "failure_category ~" in sql



def test_evaluation_promotion_migration_pins_decision_variant_and_rollback_target():
    directory = Path(__file__).resolve().parents[1] / "core" / "orchestrator" / "migrations"
    sql = (directory / "018_evaluation_run_lifecycle.sql").read_text(encoding="utf-8")
    assert "UNIQUE (decision_id, experiment_id, comparison_variant)" in sql
    assert "FOREIGN KEY (decision_id, experiment_id, variant)" in sql
    assert "previous_fingerprint TEXT NOT NULL" in sql



def test_evaluation_native_attempt_migration_persists_only_native_identity_and_safe_metadata():
    directory = Path(__file__).resolve().parents[1] / "core" / "orchestrator" / "migrations"
    sql = (directory / "020_evaluation_native_attempts.sql").read_text(encoding="utf-8")
    assert "frank_evaluation_native_attempts" in sql
    assert "REFERENCES {{schema}}.frank_evaluation_runs" in sql
    assert "harness_id IN ('hermes', 'omp')" in sql
    assert "metadata JSONB NOT NULL" in sql
    assert "prompt TEXT" not in sql
    assert "output TEXT" not in sql



def test_evaluation_routing_activation_migration_adds_optional_profile_json():
    directory = Path(__file__).resolve().parents[1] / "core" / "orchestrator" / "migrations"
    sql = (directory / "021_evaluation_routing_activation.sql").read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS routing_profile JSONB" in sql
    assert "jsonb_typeof(routing_profile) = 'object'" in sql
    assert "frank_evaluation_one_active_routing_target_idx" in sql
    assert "WHERE state = 'promoted' AND routing_profile IS NOT NULL" in sql
