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
