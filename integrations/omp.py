"""Oh My Pi native-session harness adapter."""
from __future__ import annotations

from dataclasses import replace
from uuid import UUID, uuid4

from .contracts import HarnessExecution, HarnessExecutionError, HarnessExecutionRequest, HarnessExecutionResult, HarnessExecutionProvider
from .process_adapter import ProcessHarnessAdapter


class OmpAdapter(ProcessHarnessAdapter):
    identifier = "omp"
    display_name = "Oh My Pi"
    config_directory = ".omp"

    def __init__(
        self,
        executable: str | None = None,
        *,
        data_dir=None,
        max_output_chars: int = 1_000_000,
        execution_provider: HarnessExecutionProvider | None = None,
    ) -> None:
        super().__init__(executable, data_dir=data_dir, max_output_chars=max_output_chars)
        if execution_provider is not None:
            for method in ("start", "get_result", "cancel"):
                if not callable(getattr(execution_provider, method, None)):
                    raise TypeError(f"execution_provider must provide {method}()")
        self._execution_provider = execution_provider

    @property
    def supports_adapter_restoration(self) -> bool:
        """True only when this adapter has an actual restoration provider configured."""
        return bool(self._execution_provider is not None and getattr(self._execution_provider, "supports_adapter_restoration", False) is True)

    @property
    def requires_completion_acknowledgement(self) -> bool:
        """Whether the configured provider requires post-finalization confirmation."""
        return bool(
            self._execution_provider is not None
            and getattr(self._execution_provider, "requires_completion_acknowledgement", False) is True
        )

    @property
    def recovery_capabilities(self):
        if self._execution_provider is None:
            return frozenset()
        return frozenset(getattr(self._execution_provider, "recovery_capabilities", frozenset()))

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

    def start(self, request: HarnessExecutionRequest) -> HarnessExecution:
        if self._execution_provider is None:
            return super().start(request)
        prepared = self._prepare_request(request)
        cwd = self._working_directory(prepared)
        prepared = replace(prepared, metadata={**prepared.metadata, "cwd": str(cwd)})
        return self._execution_provider.start(prepared)

    def restore_existing(self, request: HarnessExecutionRequest) -> HarnessExecution:
        if self._execution_provider is None:
            raise HarnessExecutionError("Execution restoration is not configured.")
        prepared = self._prepare_request(request)
        cwd = self._working_directory(prepared)
        prepared = replace(prepared, metadata={**prepared.metadata, "cwd": str(cwd)})
        restore = getattr(self._execution_provider, "restore_existing", None)
        if not callable(restore):
            raise HarnessExecutionError("Execution provider does not support restoration.")
        return restore(prepared)

    def get_result(self, execution_id: str) -> HarnessExecutionResult:
        if self._execution_provider is not None:
            return self._execution_provider.get_result(execution_id)
        return super().get_result(execution_id)

    def persisted_execution_metadata(self, execution: HarnessExecution) -> dict[str, str]:
        """Let an optional provider translate only its own durable identity fields."""
        serializer = getattr(self._execution_provider, "persisted_execution_metadata", None)
        if callable(serializer):
            return serializer(execution)
        return {}

    def acknowledge_terminal(self, execution_id: str) -> None:
        if self._execution_provider is not None:
            acknowledge = getattr(self._execution_provider, "acknowledge_terminal", None)
            if callable(acknowledge):
                acknowledge(execution_id)

    def cancel(self, execution_id: str) -> None:
        if self._execution_provider is not None:
            self._execution_provider.cancel(execution_id)
            return
        super().cancel(execution_id)
