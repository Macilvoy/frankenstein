from __future__ import annotations

import signal
import threading

from integrations.worker_host import WorkerHost


class FakeService:
    def __init__(self, *, terminal_state="stopped"):
        self._shutdown = threading.Event()
        self._terminal_state = terminal_state
        self.started = False
        self.shutdown_calls = 0

    def start(self):
        self.started = True
        return {"state": "running", "ready": True}

    def run_forever(self):
        if self._terminal_state != "failed":
            self._shutdown.wait(2)
        state = self._terminal_state
        return {
            "state": state,
            "ready": False,
            "can_exit": state in {"stopped", "failed"},
        }

    def request_shutdown(self):
        self.shutdown_calls += 1
        self._shutdown.set()
        return self.snapshot()

    def run_once(self):
        return self.snapshot()

    def snapshot(self):
        return {
            "state": "stopped" if self._shutdown.is_set() else "running",
            "ready": not self._shutdown.is_set(),
            "can_exit": self._shutdown.is_set(),
        }


def test_host_starts_service_and_returns_after_graceful_shutdown(monkeypatch):
    service = FakeService()
    handlers = {}
    monkeypatch.setattr(signal, "getsignal", lambda signum: None)
    monkeypatch.setattr(
        signal, "signal",
        lambda signum, handler: handlers.__setitem__(signum, handler),
    )
    ready = []
    stopped = []
    signal_thread = None

    def on_ready(snapshot):
        nonlocal signal_thread
        ready.append(snapshot)
        signal_thread = threading.Thread(
            target=lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
        )
        signal_thread.start()

    result = WorkerHost(service).run(
        on_ready=on_ready,
        on_stopped=stopped.append,
    )
    signal_thread.join()

    assert service.started is True
    assert service.shutdown_calls == 1
    assert ready == [{"state": "running", "ready": True}]
    assert result.exit_code == 0
    assert result.shutdown_requested is True
    assert result.snapshot["state"] == "stopped"
    assert stopped == [result]


def test_host_reports_supervisor_failure():
    service = FakeService(terminal_state="failed")
    result = WorkerHost(service).run(install_signal_handlers=False)

    assert result.exit_code == 1
    assert result.snapshot["state"] == "failed"
    assert result.shutdown_requested is False


def test_signal_handlers_must_be_installed_from_main_thread():
    service = FakeService()
    errors = []

    def run_host():
        try:
            WorkerHost(service).run()
        except RuntimeError as exc:
            errors.append(str(exc))

    thread = threading.Thread(target=run_host)
    thread.start()
    thread.join()

    assert errors == [
        "OS signal handlers can only be installed from the main thread."
    ]



def test_readiness_callback_failure_closes_claim_gate():
    service = FakeService()

    def broken_readiness(_snapshot):
        raise RuntimeError("readiness output failed")

    try:
        WorkerHost(service).run(
            on_ready=broken_readiness,
            install_signal_handlers=False,
        )
    except RuntimeError as exc:
        assert str(exc) == "readiness output failed"
    else:
        raise AssertionError("readiness callback failure must propagate")

    assert service.started is True
    assert service.shutdown_calls == 1



def test_shutdown_deadline_reports_overdue_and_continues_draining(monkeypatch):
    service = FakeService()
    handlers = {}
    monkeypatch.setattr(signal, "getsignal", lambda signum: None)
    monkeypatch.setattr(
        signal, "signal",
        lambda signum, handler: handlers.__setitem__(signum, handler),
    )
    overdue = []
    signal_thread = None

    def on_ready(_snapshot):
        nonlocal signal_thread
        signal_thread = threading.Thread(
            target=lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
        )
        signal_thread.start()

    # The service deliberately remains active beyond the deadline. The
    # callback releases it only after overdue has been reported.
    original_run_forever = service.run_forever

    def delayed_run_forever():
        service._shutdown.wait(2)
        service._shutdown.clear()
        service._shutdown.wait(2)
        return original_run_forever()

    service.run_forever = delayed_run_forever

    def report_overdue(snapshot):
        overdue.append(snapshot)
        service._shutdown.set()

    result = WorkerHost(service).run(
        on_ready=on_ready,
        on_shutdown_overdue=report_overdue,
        shutdown_timeout_seconds=0.01,
    )
    signal_thread.join()

    assert result.exit_code == 0
    assert result.shutdown_requested is True
    assert result.shutdown_overdue is True
    assert result.shutdown_elapsed_seconds >= 0.01
    assert overdue[0]["shutdown_policy"] == "continue_draining"
    assert overdue[0]["shutdown_overdue"] is True
    assert service.shutdown_calls == 1


def test_shutdown_timeout_must_be_positive():
    service = FakeService()

    try:
        WorkerHost(service).run(
            shutdown_timeout_seconds=0,
            install_signal_handlers=False,
        )
    except ValueError as exc:
        assert str(exc) == "shutdown_timeout_seconds must be positive"
    else:
        raise AssertionError("non-positive shutdown timeout must be rejected")



def test_host_publishes_periodic_status_snapshots():
    service = FakeService()
    published = []
    signal_thread = None

    def on_ready(_snapshot):
        nonlocal signal_thread
        signal_thread = threading.Thread(
            target=lambda: (
                threading.Event().wait(0.25),
                service._shutdown.set(),
            )
        )
        signal_thread.start()

    result = WorkerHost(service).run(
        on_ready=on_ready,
        on_status=published.append,
        install_signal_handlers=False,
        status_interval_seconds=0.05,
    )
    signal_thread.join()

    assert result.exit_code == 0
    assert published
    assert published[0]["state"] == "running"



def test_status_callback_failure_requests_shutdown_and_reports_failure():
    service = FakeService()

    def broken_status(_snapshot):
        raise OSError("status storage unavailable")

    result = WorkerHost(service).run(
        on_status=broken_status,
        install_signal_handlers=False,
        status_interval_seconds=0.01,
    )

    assert service.shutdown_calls == 1
    assert result.exit_code == 1
    assert result.error == "OSError"
    assert result.snapshot["status_callback_error"] == "OSError"



def test_host_requests_graceful_shutdown_from_control_callback():
    service = FakeService()
    calls = []

    def should_stop():
        calls.append(True)
        return True

    result = WorkerHost(service).run(
        should_stop=should_stop,
        install_signal_handlers=False,
    )

    assert calls
    assert service.shutdown_calls == 1
    assert result.exit_code == 0
    assert result.shutdown_requested is True
    assert result.snapshot["state"] == "stopped"


def test_control_callback_failure_requests_shutdown_and_reports_failure():
    service = FakeService()

    def broken_control():
        raise OSError("control channel unavailable")

    result = WorkerHost(service).run(
        should_stop=broken_control,
        install_signal_handlers=False,
    )

    assert service.shutdown_calls == 1
    assert result.exit_code == 1
    assert result.error == "OSError"
    assert result.snapshot["control_callback_error"] == "OSError"
