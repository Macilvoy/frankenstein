from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
from collections import deque
from typing import Any


_DEFAULT_MODEL = "microsoft/llmlingua-2-xlm-roberta-large-meetingbank"

_WORKER_SOURCE = r"""
import contextlib
import json
import sys
import traceback

protocol_out = sys.stdout
compressor = None
model_name = None

def send(payload):
    protocol_out.write(json.dumps(payload, ensure_ascii=False) + "\n")
    protocol_out.flush()

for raw_line in sys.stdin:
    try:
        request = json.loads(raw_line)
        request_id = request.get("id")
        command = request.get("command")

        if command == "shutdown":
            break

        if command != "compress":
            send({"id": request_id, "error": "Unsupported worker command."})
            continue

        text = request.get("text")
        requested_model = request.get("model")
        if not isinstance(text, str) or not text:
            send({"id": request_id, "error": "Compression input is empty or invalid."})
            continue

        try:
            with contextlib.redirect_stdout(sys.stderr):
                if compressor is None or model_name != requested_model:
                    from llmlingua import PromptCompressor
                    compressor = PromptCompressor(
                        model_name=requested_model,
                        device_map="cpu",
                        use_llmlingua2=True,
                    )
                    model_name = requested_model

                result = compressor.compress_prompt(
                    context=[text],
                    rate=float(request.get("rate", 0.85)),
                    force_reserve_digit=True,
                )

            candidate = result.get("compressed_prompt")
            if not isinstance(candidate, str) or not candidate.strip():
                raise RuntimeError("LLMLingua returned an empty or invalid result.")

            send({
                "id": request_id,
                "compressed_prompt": candidate,
                "origin_tokens": result.get("origin_tokens"),
                "compressed_tokens": result.get("compressed_tokens"),
            })
        except Exception as exc:
            send({
                "id": request_id,
                "error": f"{type(exc).__name__}: {exc}",
            })
    except Exception as exc:
        send({"id": None, "error": f"Worker protocol error: {type(exc).__name__}: {exc}"})
"""


class LLMLinguaWorkerError(RuntimeError):
    """Raised when the isolated LLMLingua worker cannot complete a request."""


class LLMLinguaCompressor:
    """Lazy, persistent LLMLingua-2 adapter running in its managed Python environment."""

    def __init__(
        self,
        *,
        python_executable: str | Path | None = None,
        model_name: str = _DEFAULT_MODEL,
        retention_rate: float = 0.85,
        timeout_seconds: float = 900.0,
        max_input_characters: int = 24000,
    ) -> None:
        if not 0.5 <= retention_rate < 1.0:
            raise ValueError("retention_rate must be at least 0.5 and below 1.0.")
        if timeout_seconds < 10:
            raise ValueError("timeout_seconds must be at least 10.")
        if max_input_characters < 1024:
            raise ValueError("max_input_characters must be at least 1024.")

        self.python_executable = (
            Path(python_executable)
            if python_executable is not None
            else self._default_interpreter()
        )
        self.model_name = model_name
        self.retention_rate = retention_rate
        self.timeout_seconds = timeout_seconds
        self.max_input_characters = max_input_characters

        self._process: subprocess.Popen[str] | None = None
        self._responses: queue.Queue[str | None] = queue.Queue()
        self._lock = threading.Lock()
        self._stderr_tail: deque[str] = deque(maxlen=20)
        self._request_id = 0
        atexit.register(self.close)

    @staticmethod
    def _default_interpreter() -> Path:
        override = os.environ.get("FRANKENSTEIN_LLMLINGUA_PYTHON")
        if override:
            return Path(override).expanduser()

        if os.name == "nt":
            root = Path(
                os.environ.get(
                    "LOCALAPPDATA",
                    Path.home() / "AppData/Local",
                )
            )
            return root / "Frankenstein/runtime/python/llmlingua/Scripts/python.exe"

        data_home = Path(
            os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")
        )
        return data_home / "frankenstein/runtime/python/llmlingua/bin/python"

    def _drain_stderr(self, stream: Any) -> None:
        try:
            for line in stream:
                self._stderr_tail.append(line.rstrip()[:1000])
        except (OSError, ValueError):
            pass

    def _read_stdout(self, stream: Any) -> None:
        try:
            for line in stream:
                self._responses.put(line)
        finally:
            self._responses.put(None)

    def _start_worker(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return

        self._stop_worker()
        if not self.python_executable.is_file():
            raise LLMLinguaWorkerError(
                f"Managed Python interpreter not found: {self.python_executable}"
            )

        self._responses = queue.Queue()
        self._stderr_tail.clear()
        try:
            process = subprocess.Popen(
                [str(self.python_executable), "-u", "-c", _WORKER_SOURCE],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            raise LLMLinguaWorkerError(f"Could not start LLMLingua worker: {exc}") from exc

        self._process = process
        threading.Thread(
            target=self._read_stdout,
            args=(process.stdout,),
            daemon=True,
            name="frankenstein-llmlingua-stdout",
        ).start()
        threading.Thread(
            target=self._drain_stderr,
            args=(process.stderr,),
            daemon=True,
            name="frankenstein-llmlingua-stderr",
        ).start()

    def _stop_worker(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return

        if process.poll() is None:
            try:
                if process.stdin is not None:
                    process.stdin.write('{"command":"shutdown"}\n')
                    process.stdin.flush()
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            self._stop_worker()

    def compress(
        self,
        text: str,
        *,
        category: str,
        execution_role: str,
    ) -> str | None:
        if category not in {"memory", "knowledge"}:
            return None
        if not isinstance(text, str) or len(text) > self.max_input_characters:
            return None
        if not text.strip():
            return None

        with self._lock:
            self._start_worker()
            process = self._process
            if process is None or process.stdin is None:
                raise LLMLinguaWorkerError("LLMLingua worker did not initialize.")

            self._request_id += 1
            request_id = self._request_id
            request = {
                "id": request_id,
                "command": "compress",
                "text": text,
                "model": self.model_name,
                "rate": self.retention_rate,
                "category": category,
                "execution_role": execution_role,
            }

            try:
                process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
                process.stdin.flush()
                raw_response = self._responses.get(timeout=self.timeout_seconds)
            except (OSError, queue.Empty) as exc:
                self._stop_worker()
                detail = "; ".join(self._stderr_tail)
                raise LLMLinguaWorkerError(
                    f"LLMLingua worker failed or timed out. {detail}"
                ) from exc

            if raw_response is None:
                self._stop_worker()
                detail = "; ".join(self._stderr_tail)
                raise LLMLinguaWorkerError(
                    f"LLMLingua worker exited unexpectedly. {detail}"
                )

            try:
                response = json.loads(raw_response)
            except json.JSONDecodeError as exc:
                self._stop_worker()
                raise LLMLinguaWorkerError("LLMLingua worker returned invalid JSON.") from exc

            if response.get("id") != request_id:
                self._stop_worker()
                raise LLMLinguaWorkerError("LLMLingua worker response ID mismatch.")
            if response.get("error"):
                raise LLMLinguaWorkerError(response["error"])

            candidate = response.get("compressed_prompt")
            if not isinstance(candidate, str):
                raise LLMLinguaWorkerError("LLMLingua worker omitted compressed_prompt.")
            return candidate

    def __enter__(self) -> "LLMLinguaCompressor":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
