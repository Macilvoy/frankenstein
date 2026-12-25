from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.credentials.providers import CredentialValue
from core.credentials.redaction import SecretRedactor
from integrations.codex import CodexAdapter, _Execution
from integrations.omp import OmpAdapter
from integrations.process_adapter import _ProcessRecord


class _ChunkStream:
    def __init__(self, chunks):
        self._chunks = iter(chunks)
        self.closed = False

    def read1(self, _size):
        item = next(self._chunks, b"")
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        self.closed = True


class _Process:
    pid = 12345

    def __init__(self, chunks):
        self.stdout = _ChunkStream(chunks)

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


def _redactor(secret="managed-secret-value"):
    redactor = SecretRedactor()
    redactor.register(CredentialValue(secret))
    return redactor


def test_process_adapter_persists_only_redacted_split_chunk_output(tmp_path):
    secret = "managed-secret-value"
    process = _Process([b"before managed-", b"secret-value after", b""])
    output = tmp_path / "output.log"
    record = _ProcessRecord(
        execution_id="execution-process-redaction",
        process=process,
        output_path=output,
        started_at=datetime.now(timezone.utc),
        redactor=_redactor(secret),
    )
    adapter = OmpAdapter(executable="omp-test", data_dir=tmp_path)

    adapter._capture_output(record)

    persisted = output.read_bytes()
    assert secret.encode() not in persisted
    assert b"[REDACTED]" in persisted
    assert persisted == b"before [REDACTED] after"
    assert record.capture_failed is False
    assert record.redactor.finished is True
    assert process.stdout.closed is True


def test_codex_event_sink_persists_only_redacted_split_chunk_output(tmp_path):
    secret = "managed-secret-value"
    process = _Process([b'{"text":"managed-', b'secret-value"}', b""])
    event_log = tmp_path / "events.jsonl"
    record = _Execution(
        execution_id="execution-codex-redaction",
        process=process,
        directory=str(tmp_path),
        output_path=tmp_path / "last-message.txt",
        event_log_path=event_log,
        manifest_path=tmp_path / "manifest.json",
        started_at=datetime.now(timezone.utc),
        redactor=_redactor(secret),
    )
    adapter = CodexAdapter(executable="codex-test")

    adapter._capture_events(record)

    persisted = event_log.read_bytes()
    assert secret.encode() not in persisted
    assert b"[REDACTED]" in persisted
    assert persisted == b'{"text":"[REDACTED]"}'
    assert record.capture_failed is False
    assert record.redactor.finished is True
    assert process.stdout.closed is True


@pytest.mark.parametrize("adapter_kind", ["process", "codex"])
def test_output_sink_discards_partial_capture_on_stream_failure(tmp_path, adapter_kind):
    secret = "managed-secret-value"
    process = _Process([b"safe-prefix managed-", OSError("private stream failure")])
    redactor = _redactor(secret)
    output = tmp_path / ("output.log" if adapter_kind == "process" else "events.jsonl")

    if adapter_kind == "process":
        record = _ProcessRecord(
            execution_id="execution-process-failure",
            process=process,
            output_path=output,
            started_at=datetime.now(timezone.utc),
            redactor=redactor,
        )
        OmpAdapter(executable="omp-test", data_dir=tmp_path)._capture_output(record)
    else:
        record = _Execution(
            execution_id="execution-codex-failure",
            process=process,
            directory=str(tmp_path),
            output_path=tmp_path / "last-message.txt",
            event_log_path=output,
            manifest_path=tmp_path / "manifest.json",
            started_at=datetime.now(timezone.utc),
            redactor=redactor,
        )
        CodexAdapter(executable="codex-test")._capture_events(record)

    assert record.capture_failed is True
    assert not output.exists()
    assert redactor.finished is True
    assert process.stdout.closed is True
