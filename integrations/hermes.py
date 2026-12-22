"""Hermes Agent native-session harness adapter."""
from __future__ import annotations

import json

from .contracts import HarnessExecutionError, HarnessExecutionRequest
from .process_adapter import ProcessHarnessAdapter


class HermesAdapter(ProcessHarnessAdapter):
    identifier = "hermes"
    display_name = "Hermes Agent"
    config_directory = ".hermes"

    @property
    def command_name(self) -> str:
        return "hermes"

    def _build_command(self, request: HarnessExecutionRequest) -> list[str]:
        if not self.executable:
            raise HarnessExecutionError("Hermes executable was not found")
        # stream-json is required to obtain the native session ID without
        # scraping human-readable terminal output. Keep native approvals intact.
        command = [self.executable, "chat", "-q", request.prompt, "--format", "stream-json"]
        session_id = request.metadata.get("native_session_id")
        if session_id:
            command.extend(["--resume", session_id])
        model = request.metadata.get("model") or request.model_id
        if model:
            command.extend(["-m", model])
        return command

    def _native_session_id_from_output(self, output: str) -> str | None:
        session_id = None
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(event, dict) or event.get("type") not in {"system", "result"}:
                continue
            candidate = event.get("session_id")
            if isinstance(candidate, str) and candidate.strip():
                session_id = candidate.strip()
        return session_id
