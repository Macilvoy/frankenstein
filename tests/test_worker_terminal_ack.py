from types import SimpleNamespace

from integrations.worker import HarnessWorker


class _AckOutbox:
    def __init__(self):
        self.marked = []

    def mark_acknowledged(self, execution_id):
        self.marked.append(execution_id)
        return True


class _AckEvidence:
    def __init__(self, confirmed):
        self.confirmed = confirmed
        self.calls = []

    def has_terminal_ack(self, **kwargs):
        self.calls.append(kwargs)
        return self.confirmed


def _worker(*, confirmed):
    worker = object.__new__(HarnessWorker)
    worker._executions = SimpleNamespace(
        acknowledge_terminal=lambda *_args: (_ for _ in ()).throw(OSError("pipe closed")),
    )
    worker._supervisor_ack_outbox = _AckOutbox()
    worker._supervisor_reconciliation = _AckEvidence(confirmed)
    worker._terminal_ack_pending = {("task-1", "attempt-1")}
    worker._terminal_affinity_finished = {("task-1", "attempt-1")}
    return worker


def test_worker_confirms_durable_supervisor_ack_after_lost_pipe_response():
    worker = _worker(confirmed=True)
    session = SimpleNamespace(
        task_id="task-1", attempt_id="attempt-1",
        execution=SimpleNamespace(execution_id="execution-1"),
    )

    worker._acknowledge_terminal_supervisor(session)

    assert worker._supervisor_reconciliation.calls == [{
        "execution_id": "execution-1",
        "task_id": "task-1",
        "attempt_id": "attempt-1",
    }]
    assert worker._supervisor_ack_outbox.marked == ["execution-1"]
    assert worker._terminal_ack_pending == set()
    assert worker._terminal_affinity_finished == set()


def test_worker_retains_pending_ack_when_no_durable_supervisor_evidence_exists():
    worker = _worker(confirmed=False)
    session = SimpleNamespace(
        task_id="task-1", attempt_id="attempt-1",
        execution=SimpleNamespace(execution_id="execution-1"),
    )

    try:
        worker._acknowledge_terminal_supervisor(session)
    except Exception as exc:
        assert "no durable supervisor ACK evidence" in str(exc)
    else:
        raise AssertionError("ACK without durable supervisor evidence was accepted")

    assert worker._supervisor_ack_outbox.marked == []
    assert worker._terminal_ack_pending == {("task-1", "attempt-1")}
