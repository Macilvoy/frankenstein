"""Hermes Agent one-shot harness adapter."""
from __future__ import annotations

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
        # Hermes documents -z/--oneshot PROMPT. Deliberately do not pass
        # --yolo, --accept-hooks, or any approval-bypass setting.
        command = [self.executable, "-z", request.prompt]
        model = request.metadata.get("model") or request.model_id
        if model:
            command.extend(["-m", model])
        return command
