"""Bounded concurrent stdout/stderr draining into redaction-first capture.

The pump owns reader threads and serializes all chunks through one spool writer,
so the streaming redactor has a single ordered caller. Queue capacity bounds
transient raw output held in memory; a slow durable spool applies backpressure
to the child pipes rather than allowing unbounded buffering.
"""
from __future__ import annotations

import queue
import threading
from typing import Any, BinaryIO, Iterable


class SupervisorOutputPumpError(RuntimeError):
    """Native child output could not be captured safely."""


_EOF = object()


class WindowsSupervisorOutputPump:
    """Drain one or more binary child pipes into a single redacted spool.

    Call start() once, then wait() from the supervisor lifecycle thread. The
    cancel callback must terminate the owned child when a pipe or spool fails.
    The caller retains ownership of pipe streams and the spool file.
    """

    def __init__(
        self,
        streams: Iterable[BinaryIO],
        capture: Any,
        *,
        cancel: Any,
        chunk_bytes: int = 16 * 1024,
        queue_chunks: int = 16,
    ) -> None:
        values = tuple(streams)
        if not values or any(not callable(getattr(stream, "read", None)) for stream in values):
            raise TypeError("at least one readable binary child stream is required")
        if len({id(stream) for stream in values}) != len(values):
            raise ValueError("child output streams must be distinct")
        if not all(callable(getattr(capture, name, None)) for name in ("feed", "finish", "abort")):
            raise TypeError("capture must provide feed(), finish(), and abort()")
        if not callable(cancel):
            raise TypeError("cancel must be callable")
        if type(chunk_bytes) is not int or not 1 <= chunk_bytes <= 64 * 1024:
            raise ValueError("chunk_bytes must be between 1 and 65536")
        if type(queue_chunks) is not int or not 1 <= queue_chunks <= 256:
            raise ValueError("queue_chunks must be between 1 and 256")
        self._streams = values
        self._capture = capture
        self._cancel = cancel
        self._chunk_bytes = chunk_bytes
        self._queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=queue_chunks)
        self._stop = threading.Event()
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._started = False
        self._error: str | None = None
        self._readers: list[threading.Thread] = []
        self._coordinator: threading.Thread | None = None

    @property
    def finished(self) -> bool:
        return self._done.is_set()

    @property
    def error(self) -> str | None:
        with self._lock:
            return self._error

    @property
    def pending_chunk_limit_bytes(self) -> int:
        return self._queue.maxsize * self._chunk_bytes

    def _record_failure(self, message: str) -> None:
        with self._lock:
            if self._error is None:
                self._error = message
        self._stop.set()
        try:
            self._capture.abort()
        except Exception:
            pass
        try:
            self._cancel()
        except Exception:
            pass

    def _publish(self, item: tuple[str, Any]) -> bool:
        while not self._stop.is_set():
            try:
                self._queue.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def _read_stream(self, index: int, stream: BinaryIO) -> None:
        try:
            while not self._stop.is_set():
                chunk = stream.read(self._chunk_bytes)
                if not isinstance(chunk, bytes):
                    raise TypeError("child pipe returned non-bytes output")
                if not chunk:
                    self._publish(("eof", index))
                    return
                if len(chunk) > self._chunk_bytes:
                    raise ValueError("child pipe exceeded the requested read size")
                if not self._publish(("data", chunk)):
                    return
        except BaseException:
            self._publish(("error", index))

    def _run(self) -> None:
        try:
            self._readers = [
                threading.Thread(
                    target=self._read_stream,
                    args=(index, stream),
                    name=f"frank-supervisor-output-{index}",
                    daemon=False,
                )
                for index, stream in enumerate(self._streams)
            ]
            for reader in self._readers:
                reader.start()

            eof_count = 0
            while eof_count < len(self._readers):
                if self._stop.is_set():
                    raise SupervisorOutputPumpError("A child output reader failed.")
                try:
                    kind, value = self._queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                if kind == "data":
                    try:
                        self._capture.feed(value)
                    except BaseException as exc:
                        self._record_failure("Redacted output capture failed.")
                        raise SupervisorOutputPumpError(
                            "Redacted output capture failed."
                        ) from exc
                elif kind == "eof":
                    eof_count += 1
                else:
                    self._record_failure("A child output pipe could not be read.")
                    raise SupervisorOutputPumpError(
                        "A child output pipe could not be read."
                    )
            try:
                self._capture.finish()
            except BaseException as exc:
                self._record_failure("Redacted output finalization failed.")
                raise SupervisorOutputPumpError(
                    "Redacted output finalization failed."
                ) from exc
        except BaseException as exc:
            if self.error is None:
                self._record_failure(
                    exc.args[0] if isinstance(exc, SupervisorOutputPumpError)
                    else "Child output pump terminated unexpectedly."
                )
        finally:
            self._stop.set()
            for reader in self._readers:
                reader.join(timeout=0.25)
            self._done.set()

    def start(self) -> None:
        with self._lock:
            if self._started:
                raise SupervisorOutputPumpError("Output pump can only be started once.")
            self._started = True
            self._coordinator = threading.Thread(
                target=self._run,
                name="frank-supervisor-output-pump",
                daemon=False,
            )
            self._coordinator.start()

    def wait(self, timeout: float | None = None) -> None:
        if not self._started or self._coordinator is None:
            raise SupervisorOutputPumpError("Output pump has not been started.")
        if not self._done.wait(timeout):
            raise TimeoutError("Child output pump is still draining.")
        if self.error is not None:
            raise SupervisorOutputPumpError(self.error)
