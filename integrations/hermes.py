"""Hermes Agent native-session harness adapter."""
from __future__ import annotations

import json
from dataclasses import replace

from .contracts import HarnessExecution, HarnessExecutionError, HarnessExecutionRequest, HarnessExecutionResult, HarnessExecutionProvider
from .process_adapter import ProcessHarnessAdapter


class HermesAdapter(ProcessHarnessAdapter):
    identifier = "hermes"
    display_name = "Hermes Agent"
    config_directory = ".hermes"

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
            result = self._execution_provider.get_result(execution_id)
            if result.status != "running" and not result.metadata.get("native_session_id"):
                session_id = self._native_session_id_from_output(result.output)
                if session_id:
                    return replace(
                        result,
                        metadata={**result.metadata, "native_session_id": session_id},
                    )
            return result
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
