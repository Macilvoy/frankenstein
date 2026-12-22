import pytest

from integrations.windows_supervisor_output_handoff import (
    WindowsSupervisorOutputHandoff,
    WindowsSupervisorOutputHandoffError,
)


class FakeClient:
    def __init__(self, *, state="running", batch=None):
        self.current_state = state
        self.batch = batch
        self.acks = 0
        self.reads = []

    def status(self):
        return type("Status", (), {"state": self.current_state})()

    def read_output(self, after_sequence, **kwargs):
        self.reads.append((after_sequence, kwargs))
        return self.batch

    def acknowledge_terminal(self):
        self.acks += 1


def batch(after=0, through=1, payload=b"redacted", terminal=False):
    return type("Batch", (), {
        "after_sequence": after,
        "through_sequence": through,
        "payload": payload,
        "terminal": terminal,
    })()


def test_output_cursor_advances_only_after_durable_persistence():
    client = FakeClient(batch=batch())
    persisted = []
    handoff = WindowsSupervisorOutputHandoff(
        client, persist_batch=lambda payload, seq: persisted.append((payload, seq)) or True,
    )

    result = handoff.drain_once()

    assert persisted == [(b"redacted", 1)]
    assert result.next_sequence == handoff.next_sequence == 1
    assert result.acknowledged is False
    assert client.acks == 0


def test_persistence_failure_does_not_advance_cursor_or_acknowledge():
    client = FakeClient(state="terminal", batch=batch(terminal=True))
    handoff = WindowsSupervisorOutputHandoff(
        client, persist_batch=lambda _payload, _seq: False,
    )

    with pytest.raises(WindowsSupervisorOutputHandoffError, match="durable"):
        handoff.drain_once()

    assert handoff.next_sequence == 0
    assert client.acks == 0


def test_terminal_acknowledgement_follows_persistence_and_final_capture():
    events = []
    client = FakeClient(state="terminal", batch=batch(through=4, terminal=True))

    def persist(payload, sequence):
        events.append(("persist", payload, sequence))
        return True

    def acknowledge():
        events.append(("ack",))
        client.acks += 1

    client.acknowledge_terminal = acknowledge
    handoff = WindowsSupervisorOutputHandoff(client, persist_batch=persist)

    result = handoff.drain_once()

    assert events == [("persist", b"redacted", 4), ("ack",)]
    assert result.acknowledged is True
    assert client.acks == 1


def test_terminal_acknowledgement_is_withheld_until_capture_finalizes():
    client = FakeClient(state="terminal", batch=batch(terminal=False))
    handoff = WindowsSupervisorOutputHandoff(
        client, persist_batch=lambda _payload, _seq: True,
    )

    with pytest.raises(WindowsSupervisorOutputHandoffError, match="not finalized"):
        handoff.drain_once()

    assert client.acks == 0


def test_uncertain_execution_is_not_drained_or_acknowledged():
    client = FakeClient(state="uncertain", batch=batch())
    handoff = WindowsSupervisorOutputHandoff(
        client, persist_batch=lambda _payload, _seq: True,
    )

    with pytest.raises(WindowsSupervisorOutputHandoffError, match="uncertain"):
        handoff.drain_once()

    assert client.reads == []
    assert client.acks == 0


def test_output_bytes_without_sequence_progress_are_rejected():
    client = FakeClient(batch=batch(through=0, payload=b"unexpected"))
    handoff = WindowsSupervisorOutputHandoff(
        client, persist_batch=lambda _payload, _seq: True,
    )

    with pytest.raises(WindowsSupervisorOutputHandoffError, match="without advancing"):
        handoff.drain_once()

    assert handoff.next_sequence == 0
