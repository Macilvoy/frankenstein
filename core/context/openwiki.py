from __future__ import annotations

import hashlib
import json
import queue
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

from core.context.providers import ProviderContextRecord


class OpenWikiProviderError(RuntimeError):
    pass


class OpenWikiKnowledgeProvider:
    """Read-only OpenWiki bridge kept alive for one application session.

    Node and the OpenWiki retrieval module are initialized once. Requests are
    serialized over a line-delimited JSON protocol, avoiding a new Node startup
    for every task. Only the child process created by this provider is stopped.
    """

    def __init__(
        self,
        *,
        node_executable=None,
        package_root=None,
        timeout_seconds=20.0,
        startup_timeout_seconds=30.0,
        max_results=4,
        max_section_characters=12000,
    ):
        self.node_executable = node_executable or shutil.which("node")
        self.timeout_seconds = timeout_seconds
        self.startup_timeout_seconds = startup_timeout_seconds
        self.max_results = max_results
        self.max_section_characters = max_section_characters
        self.bridge_path = Path(__file__).with_name("openwiki_bridge.mjs")
        if not self.node_executable:
            raise OpenWikiProviderError("Node.js executable was not found.")
        if not self.bridge_path.is_file():
            raise OpenWikiProviderError("OpenWiki bridge file is missing.")
        if (
            timeout_seconds <= 0
            or startup_timeout_seconds <= 0
            or not 1 <= max_results <= 8
            or max_section_characters < 256
        ):
            raise ValueError("Invalid OpenWiki retrieval limits.")
        if package_root:
            self.package_root = Path(package_root).expanduser().resolve()
        else:
            npm = shutil.which("npm")
            if not npm:
                raise OpenWikiProviderError(
                    "npm not found; set FRANKENSTEIN_OPENWIKI_PACKAGE_ROOT."
                )
            result = subprocess.run(
                [npm, "root", "-g"],
                capture_output=True,
                text=True,
                timeout=min(timeout_seconds, 10),
                check=True,
                shell=False,
            )
            self.package_root = Path(result.stdout.strip()).resolve() / "openwiki"
        module = self.package_root / "dist/integrations/core/retrieval-tools.js"
        if not module.is_file():
            raise OpenWikiProviderError("OpenWiki retrieval module not found.")

        self._process: subprocess.Popen | None = None
        self._responses: queue.Queue[str | None] | None = None
        self._lock = threading.RLock()
        self._reader: threading.Thread | None = None

    def start(self) -> str:
        """Start the bridge once and wait until its module is initialized."""
        with self._lock:
            self._start_locked()
            return "OpenWiki bridge is ready and will be reused for this session."

    def _start_locked(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return
        self._stop_locked()
        process = subprocess.Popen(
            [self.node_executable, str(self.bridge_path), str(self.package_root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
            shell=False,
        )
        responses: queue.Queue[str | None] = queue.Queue()
        self._process = process
        self._responses = responses

        def read_output() -> None:
            try:
                assert process.stdout is not None
                for line in process.stdout:
                    responses.put(line)
            finally:
                responses.put(None)

        self._reader = threading.Thread(
            target=read_output,
            name="frankenstein-openwiki-stdout",
            daemon=True,
        )
        self._reader.start()
        try:
            line = responses.get(timeout=self.startup_timeout_seconds)
        except queue.Empty as exc:
            self._stop_locked()
            raise OpenWikiProviderError(
                "OpenWiki bridge did not become ready before the startup timeout."
            ) from exc
        if line is None:
            code = process.poll()
            self._stop_locked()
            raise OpenWikiProviderError(
                f"OpenWiki bridge exited during startup (exit code {code})."
            )
        try:
            ready = json.loads(line)
        except json.JSONDecodeError as exc:
            self._stop_locked()
            raise OpenWikiProviderError(
                "OpenWiki bridge returned an invalid startup response."
            ) from exc
        if not isinstance(ready, dict) or ready.get("status") != "ready":
            detail = ready.get("error") if isinstance(ready, dict) else None
            self._stop_locked()
            raise OpenWikiProviderError(
                str(detail or "OpenWiki bridge failed during initialization")[:600]
            )

    def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._start_locked()
            process = self._process
            responses = self._responses
            if process is None or process.stdin is None or responses is None:
                raise OpenWikiProviderError("OpenWiki bridge is not running.")
            try:
                process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                process.stdin.flush()
            except (OSError, BrokenPipeError) as exc:
                self._stop_locked()
                raise OpenWikiProviderError("OpenWiki bridge input pipe failed.") from exc
            try:
                line = responses.get(timeout=self.timeout_seconds)
            except queue.Empty as exc:
                self._stop_locked()
                raise OpenWikiProviderError("OpenWiki retrieval timed out.") from exc
            if line is None:
                code = process.poll()
                self._stop_locked()
                raise OpenWikiProviderError(
                    f"OpenWiki bridge exited during retrieval (exit code {code})."
                )
            try:
                response = json.loads(line)
            except json.JSONDecodeError as exc:
                self._stop_locked()
                raise OpenWikiProviderError(
                    "OpenWiki bridge returned invalid JSON."
                ) from exc
            if not isinstance(response, dict) or response.get("status") != "ok":
                detail = response.get("error") if isinstance(response, dict) else None
                raise OpenWikiProviderError(
                    str(detail or "OpenWiki bridge returned an unsupported response.")[:600]
                )
            return response

    def retrieve(self, request: Any):
        return ()

    def retrieve_for_project(self, request: Any, project_runtime: Any):
        if project_runtime is None or project_runtime.id != request.project_id:
            raise OpenWikiProviderError(
                "A matching verified project runtime is required."
            )
        root = Path(project_runtime.config.checkout_root).resolve()
        if not root.is_dir():
            raise OpenWikiProviderError(
                "Verified project checkout root is unavailable."
            )
        snapshot = project_runtime.location_snapshot
        checkout_id = str(snapshot.location_id) if snapshot is not None else None
        if (
            request.checkout_location_id is not None
            and checkout_id != request.checkout_location_id
        ):
            raise OpenWikiProviderError(
                "OpenWiki checkout does not match the pinned location."
            )
        parts = [str(getattr(request, "task_description", "") or "")]
        parts.extend(
            str(x) for x in (getattr(request, "acceptance_criteria", ()) or ())
        )
        parts.extend(
            str(x) for x in (getattr(request, "context_requirements", ()) or ())
        )
        query = "\n".join(x.strip() for x in parts if x.strip())[:1200]
        if not query:
            return ()
        payload = {
            "root": str(root),
            "query": query,
            "limit": self.max_results,
            "maxSectionCharacters": self.max_section_characters,
        }
        paths = list(getattr(request, "requested_paths", ()) or ())[:8]
        if paths:
            payload["paths"] = paths

        response = self._request(payload)
        records = []
        data_class = request.security_context.source_data_classes.get("knowledge")
        for entry in response["records"]:
            if not isinstance(entry, dict):
                continue
            page, section, content = (
                entry.get("page"),
                entry.get("section"),
                entry.get("content"),
            )
            if not all(
                isinstance(value, str) and value.strip()
                for value in (page, section, content)
            ):
                continue
            content = content[: self.max_section_characters]
            provenance = entry.get("provenance")
            if isinstance(provenance, dict):
                content += (
                    "\n\nRecorded OpenWiki provenance "
                    "(not independently re-verified):\n"
                )
                content += json.dumps(
                    provenance, ensure_ascii=False, sort_keys=True
                )[:4000]
            path = (
                f"{entry.get('wiki', '')}:{page}#{section}"
                if entry.get("wiki")
                else f"{page}#{section}"
            )
            digest = hashlib.sha256(
                f"{request.project_id}\0{checkout_id}\0{path}\0{content}".encode()
            ).hexdigest()[:24]
            records.append(
                ProviderContextRecord(
                    record_id=f"openwiki:{digest}",
                    title=f"Project wiki: {page} — {section}",
                    content=content,
                    source_name="openwiki",
                    project_id=request.project_id,
                    checkout_location_id=checkout_id,
                    content_path=path,
                    data_class=data_class,
                )
            )
        return tuple(records)

    def close(self) -> None:
        """Stop only the Node process started and owned by this provider."""
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        process = self._process
        self._process = None
        self._responses = None
        self._reader = None
        if process is None:
            return
        if process.poll() is None:
            try:
                if process.stdin is not None:
                    process.stdin.close()
                process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
