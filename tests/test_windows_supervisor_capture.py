import tempfile

import pytest

from core.credentials.providers import CredentialValue
from core.credentials.redaction import SecretRedactor
from integrations.windows_supervisor_capture import (
    RedactedOutputSpool,
    SupervisorCaptureError,
)


def make_stream(initial=b""):
    value = tempfile.TemporaryFile(mode="w+b")
    if initial:
        value.write(initial)
        value.flush()
    return value


def contents(value):
    value.seek(0)
    return value.read()


def redactor(secret="capture-secret-value"):
    value = SecretRedactor()
    value.register(CredentialValue(secret))
    return value


def test_spool_redacts_before_durable_write_and_sequences_output():
    stream = make_stream()
    spool = RedactedOutputSpool(
        stream, redactor(), max_output_bytes=4096, record_chunk_bytes=8
    )

    spool.feed(b"prefix capture-secret-")
    spool.feed(b"value suffix")
    final_sequence = spool.finish()

    assert final_sequence >= 1
    assert spool.terminal
    persisted = contents(stream)
    assert b"capture-secret-value" not in persisted
    assert b"[REDACTED]" in persisted

    batch = spool.read_after(0, max_bytes=4096)
    assert batch.after_sequence == 0
    assert batch.through_sequence == final_sequence
    assert b"prefix " in batch.payload
    assert b"[REDACTED]" in batch.payload
    assert b" suffix" in batch.payload
    assert batch.terminal


def test_spool_reads_bounded_whole_records_and_resumes_by_sequence():
    stream = make_stream()
    spool = RedactedOutputSpool(
        stream, SecretRedactor(), max_output_bytes=4096, record_chunk_bytes=4
    )
    spool.feed(b"abcdefgh")
    spool.finish()

    first = spool.read_after(0, max_bytes=4)
    assert first.payload == b"abcd"
    assert first.through_sequence == 1
    assert not first.terminal

    second = spool.read_after(first.through_sequence, max_bytes=4)
    assert second.payload == b"efgh"
    assert second.through_sequence == 2
    assert second.terminal


def test_spool_rejects_nonempty_file_instead_of_reusing_ambiguous_state():
    stream = make_stream(b"old output")
    with pytest.raises(SupervisorCaptureError, match="newly created"):
        RedactedOutputSpool(stream, SecretRedactor())


def test_spool_fails_closed_on_invalid_utf8_and_becomes_unreadable():
    stream = make_stream()
    spool = RedactedOutputSpool(stream, SecretRedactor())
    with pytest.raises(Exception):
        spool.feed(b"valid-prefix\xff")
    assert spool.failed
    with pytest.raises(SupervisorCaptureError, match="failed"):
        spool.read_after(0, max_bytes=1024)


def test_spool_enforces_output_limit_and_aborts_redactor():
    stream = make_stream()
    active_redactor = SecretRedactor()
    spool = RedactedOutputSpool(
        stream, active_redactor, max_output_bytes=5, record_chunk_bytes=4
    )
    with pytest.raises(SupervisorCaptureError, match="size limit"):
        spool.feed(b"123456")
    assert spool.failed
    assert active_redactor.finished


def test_spool_rejects_invalid_reads_and_feed_after_terminal():
    stream = make_stream()
    spool = RedactedOutputSpool(stream, SecretRedactor())
    spool.feed(b"done")
    spool.finish()
    with pytest.raises(ValueError):
        spool.read_after(-1, max_bytes=100)
    with pytest.raises(SupervisorCaptureError, match="terminal"):
        spool.feed(b"late")
