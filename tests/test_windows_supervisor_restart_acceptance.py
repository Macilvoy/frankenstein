"""Portable structural checks for the opt-in Windows restart acceptance helper."""

from pathlib import Path


def test_restart_worker_helper_compiles_and_exposes_graceful_cleanup():
    helper = Path(__file__).with_name("windows_supervisor_restart_worker.py")
    source = helper.read_text(encoding="utf-8")

    compile(source, str(helper), "exec")

    assert 'parser.add_argument("--stop-file", required=True, type=Path)' in source
    assert "service.request_shutdown()" in source
    assert "service.run_forever()" in source
    assert "Thread(" in source


def test_restart_acceptance_uses_separate_first_output_and_overall_deadlines():
    source = Path(__file__).with_name("test_live_postgres_worker_integration.py").read_text(
        encoding="utf-8"
    )
    assert "FRANKENSTEIN_SUPERVISOR_FIRST_OUTPUT_TIMEOUT_SECONDS" in source
    assert '"720" if harness_id == "hermes" else "900"' in source
    assert "overall_deadline = time.monotonic() + timeout_seconds" in source
    assert "seconds=first_output_timeout_seconds" in source

def test_restart_acceptance_reports_every_failure_phase_with_consolidated_state():
    source = Path(__file__).with_name("test_live_postgres_worker_integration.py").read_text(
        encoding="utf-8"
    )
    assert "def failure_report(exc: BaseException) -> str:" in source
    assert 'f"phase={phase}"' in source
    assert '"traceback:"' in source
    assert "attempt_metadata=" in source
    assert "ack_outbox=" in source
    assert "durable_output_tail=" in source
    assert "initial_worker_health" in source
    assert "replacement_worker_health" in source
    assert '("initial_worker_log", first_log_path)' in source
    assert '("replacement_worker_log", replacement_log_path)' in source
    assert 'lines.append(f"{label}_tail=' in source
    assert "except BaseException as exc:" in source
    assert "pytest.fail(failure_report(exc), pytrace=False)" in source

def test_restart_acceptance_uses_harness_specific_pre_restart_output_threshold():
    source = Path(__file__).with_name("test_live_postgres_worker_integration.py").read_text(
        encoding="utf-8"
    )
    assert "minimum_pre_restart_output_bytes = 1 if harness_id == \"omp\" else 256" in source
    assert "Harness completed before the worker-crash window" in source
    assert "restart reattachment was not exercised" in source
