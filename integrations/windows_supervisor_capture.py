"""Durable, redaction-before-write output capture for Windows supervision.

The caller must create and secure the spool file through the verified
supervision-root handle before constructing this object. This class accepts
only a preconfigured streaming redactor and never persists raw input bytes.
"""
from __future__ import annotations

import os
import struct
import threading
from dataclasses import dataclass
from typing import Any, BinaryIO


_MAGIC = b"FRANKOUT1"
_RECORD = struct.Struct("!QI")
_RECORD_CHUNK_BYTES = 4096


class SupervisorCaptureError(RuntimeError):
    """Output capture is invalid, exhausted, or no longer trustworthy."""


@dataclass(frozen=True, slots=True)
class OutputBatch:
    after_sequence: int
    through_sequence: int
    payload: bytes
    terminal: bool


class RedactedOutputSpool:
    """Append-only bounded spool that redacts before each durable write.

    The supplied binary stream must be a newly created, seekable file opened
    for reading and writing beneath a verified private root. A non-empty file
    is rejected; this initial implementation intentionally does not claim
    recovery of a spool after supervisor-process restart.
    """

    def __init__(
        self,
        stream: BinaryIO,
        redactor: Any,
        *,
        max_output_bytes: int = 1_000_000,
        record_chunk_bytes: int = _RECORD_CHUNK_BYTES,
    ) -> None:
        if stream is None or not all(callable(getattr(stream, name, None)) for name in (
            "read", "write", "seek", "tell", "flush", "fileno"
        )):
            raise TypeError("stream must be a seekable binary read/write file")
        if redactor is None or not all(callable(getattr(redactor, name, None)) for name in (
            "feed_bytes", "flush", "abort"
        )):
            raise TypeError("a configured streaming redactor is required")
        if type(max_output_bytes) is not int or max_output_bytes < 1:
            raise ValueError("max_output_bytes must be positive")
        if type(record_chunk_bytes) is not int or not 1 <= record_chunk_bytes <= 64 * 1024:
            raise ValueError("record_chunk_bytes must be between 1 and 65536")
        self._stream = stream
        self._redactor = redactor
        self._limit = max_output_bytes
        self._chunk_size = record_chunk_bytes
        self._lock = threading.RLock()
        self._sequence = 0
        self._payload_bytes = 0
        self._file_bytes = 0
        self._index: list[tuple[int, int, int]] = []
        self._terminal = False
        self._failed = False
        try:
            stream.seek(0, os.SEEK_END)
            if stream.tell() != 0:
                raise SupervisorCaptureError("Output spool must be newly created and empty.")
            stream.write(_MAGIC)
            stream.flush()
            os.fsync(stream.fileno())
            self._file_bytes = len(_MAGIC)
        except Exception:
            try:
                redactor.abort()
            finally:
                raise

    @property
    def capture_sequence(self) -> int:
        with self._lock:
            return self._sequence

    @property
    def terminal(self) -> bool:
        with self._lock:
            return self._terminal

    @property
    def failed(self) -> bool:
        with self._lock:
            return self._failed

    def _require_active(self) -> None:
        if self._failed:
            raise SupervisorCaptureError("Output capture has failed and is unusable.")
        if self._terminal:
            raise SupervisorCaptureError("Output capture is already terminal.")

    def _append_redacted(self, payload: bytes) -> None:
        for offset in range(0, len(payload), self._chunk_size):
            chunk = payload[offset:offset + self._chunk_size]
            if not chunk:
                continue
            record_size = _RECORD.size + len(chunk)
            if self._payload_bytes + len(chunk) > self._limit:
                raise SupervisorCaptureError("Redacted output exceeded its durable size limit.")
            if self._file_bytes + record_size > self._limit + len(_MAGIC) + (
                (self._limit + self._chunk_size - 1) // self._chunk_size
            ) * _RECORD.size:
                raise SupervisorCaptureError("Output spool exceeded its bounded storage limit.")
            sequence = self._sequence + 1
            frame = _RECORD.pack(sequence, len(chunk)) + chunk
            self._stream.seek(0, os.SEEK_END)
            offset_in_file = self._stream.tell()
            written = self._stream.write(frame)
            if written != len(frame):
                raise SupervisorCaptureError("Output spool write was incomplete.")
            self._stream.flush()
            os.fsync(self._stream.fileno())
            self._index.append((sequence, offset_in_file + _RECORD.size, len(chunk)))
            self._sequence = sequence
            self._payload_bytes += len(chunk)
            self._file_bytes += record_size

    def feed(self, raw: bytes) -> None:
        """Redact a raw process-output chunk before appending any durable bytes."""
        with self._lock:
            self._require_active()
            if not isinstance(raw, bytes) or len(raw) > 64 * 1024:
                self._fail()
                raise SupervisorCaptureError("Raw output chunk is invalid or oversized.")
            try:
                safe_text = self._redactor.feed_bytes(raw)
                if not isinstance(safe_text, str):
                    raise SupervisorCaptureError("Redactor returned a non-text result.")
                if safe_text:
                    self._append_redacted(safe_text.encode("utf-8"))
            except BaseException:
                self._fail()
                raise

    def finish(self) -> int:
        """Flush the redactor tail and mark capture terminal after durable writes."""
        with self._lock:
            self._require_active()
            try:
                tail = self._redactor.flush()
                if not isinstance(tail, str):
                    raise SupervisorCaptureError("Redactor returned a non-text final result.")
                if tail:
                    self._append_redacted(tail.encode("utf-8"))
                self._stream.flush()
                os.fsync(self._stream.fileno())
                self._terminal = True
                return self._sequence
            except BaseException:
                self._fail()
                raise

    def _fail(self) -> None:
        self._failed = True
        try:
            self._redactor.abort()
        except Exception:
            pass

    def abort(self) -> None:
        """Invalidate capture; caller must discard the spool through its trusted handle."""
        with self._lock:
            if not self._failed:
                self._fail()

    def read_after(self, sequence: int, *, max_bytes: int) -> OutputBatch:
        """Read whole redacted records after a sequence, without mutating the spool."""
        if type(sequence) is not int or sequence < 0:
            raise ValueError("sequence must be a non-negative integer")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 256 * 1024:
            raise ValueError("max_bytes must be between 1 and 262144")
        with self._lock:
            if self._failed:
                raise SupervisorCaptureError("Output capture has failed and cannot be read.")
            if sequence > self._sequence:
                raise SupervisorCaptureError("Requested output sequence is ahead of capture.")
            chunks: list[bytes] = []
            total = 0
            through = sequence
            self._stream.flush()
            for item_sequence, offset, length in self._index:
                if item_sequence <= sequence:
                    continue
                if total + length > max_bytes:
                    if not chunks:
                        raise SupervisorCaptureError("Output record exceeds requested read limit.")
                    break
                self._stream.seek(offset)
                payload = self._stream.read(length)
                if not isinstance(payload, bytes) or len(payload) != length:
                    self._fail()
                    raise SupervisorCaptureError("Durable output spool read was incomplete.")
                chunks.append(payload)
                total += length
                through = item_sequence
            return OutputBatch(
                after_sequence=sequence,
                through_sequence=through,
                payload=b"".join(chunks),
                terminal=self._terminal and through == self._sequence,
            )
