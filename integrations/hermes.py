"""Hermes Agent native-session harness adapter."""
from __future__ import annotations

import json
from dataclasses import replace
from typing import Callable

from .contracts import HarnessExecution, HarnessExecutionError, HarnessExecutionRequest, HarnessExecutionResult
from .process_adapter import ProcessHarnessAdapter
from .windows_supervisor_adapter import DetachedSupervisorAdapterBridge, DetachedSupervisorLaunch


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
        detached_launch: Callable[[HarnessExecutionRequest, tuple[str, ...], str], DetachedSupervisorLaunch] | None = None,
        detached_persistence_factory: Callable[[str], Callable[[bytes, int], bool]] | None = None,
        detached_reconnect_provider=None,
    ) -> None:
        super().__init__(executable, data_dir=data_dir, max_output_chars=max_output_chars)
        if (detached_launch is None) != (detached_persistence_factory is None):
            raise ValueError("detached launch and output persistence providers must be configured together")
        self._detached_bridge = (
            DetachedSupervisorAdapterBridge(
                harness_id=self.identifier,
                launch=detached_launch,
                command_builder=lambda request: tuple(self._build_command(request)),
                persistence_factory=detached_persistence_factory,
                reconnect_provider=detached_reconnect_provider,
            )
            if detached_launch is not None else None
        )

    @property
    def supports_adapter_restoration(self) -> bool:
        """True only when this adapter has an actual restoration provider configured."""
        return self._detached_bridge is not None

    @property
    def recovery_capabilities(self):
        if self._detached_bridge is None:
            return frozenset()
        return self._detached_bridge.recovery_capabilities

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
        if self._detached_bridge is None:
            return super().start(request)
        prepared = self._prepare_request(request)
        cwd = self._working_directory(prepared)
        prepared = replace(prepared, metadata={**prepared.metadata, "cwd": str(cwd)})
        return self._detached_bridge.start(prepared)

    def restore_existing(self, request: HarnessExecutionRequest) -> HarnessExecution:
        if self._detached_bridge is None:
            raise HarnessExecutionError("Detached supervisor recovery is not configured.")
        prepared = self._prepare_request(request)
        cwd = self._working_directory(prepared)
        prepared = replace(prepared, metadata={**prepared.metadata, "cwd": str(cwd)})
        return self._detached_bridge.restore_existing(prepared)

    def get_result(self, execution_id: str) -> HarnessExecutionResult:
        if self._detached_bridge is not None:
            result = self._detached_bridge.get_result(execution_id)
            if result.status != "running" and not result.metadata.get("native_session_id"):
                session_id = self._native_session_id_from_output(result.output)
                if session_id:
                    return replace(
                        result,
                        metadata={**result.metadata, "native_session_id": session_id},
                    )
            return result
        return super().get_result(execution_id)

    def acknowledge_terminal(self, execution_id: str) -> None:
        if self._detached_bridge is not None:
            self._detached_bridge.acknowledge_terminal(execution_id)

    def cancel(self, execution_id: str) -> None:
        if self._detached_bridge is not None:
            self._detached_bridge.cancel(execution_id)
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
