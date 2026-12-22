"""Oh My Pi native-session harness adapter."""
from __future__ import annotations

from dataclasses import replace
from uuid import UUID, uuid4

from .contracts import HarnessExecutionError, HarnessExecutionRequest
from .process_adapter import ProcessHarnessAdapter


class OmpAdapter(ProcessHarnessAdapter):
    identifier = "omp"
    display_name = "Oh My Pi"
    config_directory = ".omp"

    @property
    def command_name(self) -> str:
        return "omp"

    def _prepare_request(self, request: HarnessExecutionRequest) -> HarnessExecutionRequest:
        session_id = request.metadata.get("native_session_id")
        if session_id is None:
            session_id = str(uuid4())
        try:
            parsed = UUID(session_id)
        except (ValueError, TypeError, AttributeError):
            raise HarnessExecutionError("OMP native session ID must be a lowercase UUID.") from None
        if str(parsed) != session_id or session_id.lower() != session_id:
            raise HarnessExecutionError("OMP native session ID must be a lowercase UUID.")
        metadata = dict(request.metadata)
        metadata["native_session_id"] = session_id
        return replace(request, metadata=metadata)

    def _build_command(self, request: HarnessExecutionRequest) -> list[str]:
        if not self.executable:
            raise HarnessExecutionError("Oh My Pi executable was not found")
        session_id = request.metadata.get("native_session_id")
        if not session_id:
            raise HarnessExecutionError("OMP native session identity was not prepared.")
        # Explicit text/print mode; never enable automatic approval or yolo.
        command = [self.executable, "--mode=text", "--print", f"--session-id={session_id}"]
        model = request.metadata.get("model") or request.model_id
        if model:
            command.append(f"--model={model}")
        command.append(request.prompt)
        return command
