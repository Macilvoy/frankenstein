from types import SimpleNamespace

from integrations.worker import HarnessWorker


class _CompletionCoordinator:
    def __init__(self, confirmed):
        self.confirmed = confirmed
        self.calls = []

    def acknowledge_completion(self, task_id, attempt_id):
        self.calls.append((task_id, attempt_id))
        if not self.confirmed:
            raise RuntimeError("execution completion acknowledgement has no durable evidence")
        return True


class _Session:
    task_id = "task-1"
    attempt_id = "attempt-1"
    execution = SimpleNamespace(execution_id="execution-1")

    @property
    def execution_id(self):
        return self.execution.execution_id


def _worker(*, confirmed):
    worker = object.__new__(HarnessWorker)
    worker._executions = _CompletionCoordinator(confirmed)
    worker._completion_ack_pending = {("task-1", "attempt-1")}
    worker._completion_affinity_finished = {("task-1", "attempt-1")}
    return worker


def test_worker_delegates_completion_acknowledgement_and_clears_pending_state():
    worker = _worker(confirmed=True)
    session = _Session()

    worker._acknowledge_execution_completion(session)

    assert worker._executions.calls == [("task-1", "attempt-1")]
    assert worker._completion_ack_pending == set()
    assert worker._completion_affinity_finished == set()


def test_worker_retains_pending_ack_when_provider_acknowledgement_fails():
    worker = _worker(confirmed=False)
    session = _Session()

    try:
        worker._acknowledge_execution_completion(session)
    except Exception as exc:
        assert "execution completion acknowledgement has no durable evidence" in str(exc)
    else:
        raise AssertionError("Failed completion acknowledgement was accepted")

    assert worker._completion_ack_pending == {("task-1", "attempt-1")}
