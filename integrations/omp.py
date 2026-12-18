"""Oh My Pi one-shot harness adapter."""
from __future__ import annotations

from .contracts import HarnessExecutionError, HarnessExecutionRequest
from .process_adapter import ProcessHarnessAdapter


class OmpAdapter(ProcessHarnessAdapter):
    identifier = "omp"
    display_name = "Oh My Pi"
    config_directory = ".omp"

    @property
    def command_name(self) -> str:
        return "omp"

    def _build_command(self, request: HarnessExecutionRequest) -> list[str]:
        if not self.executable:
            raise HarnessExecutionError("Oh My Pi executable was not found")
        # Explicit text output; do not pass --auto-approve or yolo modes.
        command = [self.executable, "--mode=text", "--print"]
        model = request.metadata.get("model") or request.model_id
        if model:
            command.append(f"--model={model}")
        command.append(request.prompt)
        return command
