"""Single-owner composition for one trusted Windows supervisor execution.

The host persists capability, spool, immutable manifest, and the initial
journal transition before the suspended child can execute. It then composes
redacted capture, authenticated reconnect IPC, terminal journal persistence,
and the PostgreSQL acknowledgement callback around the existing runtime.
The trusted root lease remains caller-owned and must outlive this host.
"""
from __future__ import annotations

import os
import re
import secrets
import sys
import threading
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from core.orchestrator.database import DatabaseRuntime
from core.credentials.providers import CredentialValue
from integrations.windows_process_identity import WindowsProcessIdentityInspector
from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_process_supervision import (
    WindowsReconnectCapabilityStore,
    WindowsSupervisorJournalStore,
    WindowsSupervisorManifestStore,
    _apply_created_file_dacl,
)
from integrations.windows_supervisor_capture import RedactedOutputSpool
from integrations.windows_supervisor_control import WindowsSupervisorControlPlane
from integrations.windows_supervisor_manifest_factory import build_supervisor_manifest
from integrations.windows_supervisor_output import WindowsSupervisorOutputPump
from integrations.windows_supervisor_reconciliation import (
    PostgresSupervisorReconciliationStore,
    RecoveredSupervisorAcknowledgement,
    reconcile_completed_supervisor_from_root,
)
from integrations.windows_supervisor_runtime import WindowsSupervisorExecutionRuntime
from integrations.windows_supervisor_spool import WindowsSupervisorSpoolStore
from integrations.windows_supervisor_suspended_child import WindowsSuspendedChildProcess
from integrations.windows_supervisor_ipc import WindowsSupervisorPipeService


class WindowsSupervisorLifecycleError(RuntimeError):
    """A supervisor lifecycle could not be established or completed safely."""

    _CODES = frozenset({
        "lifecycle_failed",
        "terminal_precondition_failed",
        "journal_discovery_failed",
        "journal_directory_verify_failed",
        "journal_enumeration_failed",
        "journal_record_verification_failed",
        "journal_terminal_append_failed",
        "journal_digest_failed",
        "postgres_reconciliation_failed",
    })

    def __init__(self, message: str, *, code: str = "lifecycle_failed") -> None:
        if code not in self._CODES:
            raise ValueError("Unsupported supervisor lifecycle error code.")
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class WindowsSupervisorExecutionSpec:
    command: tuple[str, ...]
    working_directory: Path
    working_directory_identity: Any
    environment: Mapping[str, str]
    task_id: str
    attempt_id: str
    harness_id: str
    worker_id: str
    user_sid: str
    output_limit_bytes: int = 1_000_000

    def __post_init__(self) -> None:
        if (isinstance(self.command, (str, bytes)) or not isinstance(self.command, Sequence)
                or not self.command or any(not isinstance(x, str) or not x or "\x00" in x for x in self.command)):
            raise ValueError("command must contain non-empty NUL-free arguments")
        if not isinstance(self.working_directory, Path) or not self.working_directory.is_absolute():
            raise ValueError("working_directory must be an absolute Path")
        if not isinstance(self.working_directory_identity, WindowsDirectoryIdentity):
            raise TypeError("working_directory_identity must be a verified WindowsDirectoryIdentity")
        if not isinstance(self.environment, Mapping):
            raise TypeError("environment must be a mapping")
        for key, value in self.environment.items():
            if not isinstance(key, str) or not key or "=" in key or "\x00" in key:
                raise ValueError("environment contains an invalid key")
            if not isinstance(value, str) or "\x00" in value:
                raise ValueError("environment contains an invalid value")
        for name in ("task_id", "attempt_id", "harness_id", "worker_id", "user_sid"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError(f"{name} is required")
        if type(self.output_limit_bytes) is not int or self.output_limit_bytes < 1:
            raise ValueError("output_limit_bytes must be positive")


@dataclass(frozen=True, slots=True)
class WindowsSupervisorExecutionResult:
    execution_id: str
    exit_code: int
    capture_sequence: int
    journal_sequence: int
    acknowledged: bool


class WindowsSupervisorExecutionLifecycle:
    """Own the complete in-process lifecycle for one execution.

    Construct with from_trusted_root() so all durable stores share the exact
    provisioned directory handle and attested DACL. The root lease is borrowed,
    not closed, because its lifetime is managed by the caller.
    """

    def __init__(
        self,
        *,
        spec: WindowsSupervisorExecutionSpec,
        execution_id: str,
        capability: bytes,
        capability_store: Any,
        manifest_store: Any,
        journal_store: Any,
        spool_store: Any,
        reconciliation_store: PostgresSupervisorReconciliationStore,
        spool_stream_factory: Callable[[str], Any],
        manifest_factory: Callable[[Any, str, str], Any],
        child_factory: Callable[..., Any],
        redactor_factory: Callable[[], Any],
        pipe_service_factory: Callable[[str, bytes, str], Any],
        broker_endpoint_id: str | None = None,
        broker_invocation_service_factory: Callable[[str, str], Any] | None = None,
        appcontainer_isolation: bool = False,
        broker_pipe_api_factory: Callable[[], Any] | None = None,
        inference_endpoint_id: str | None = None,
        inference_frame_handler_factory: Callable[[str, str, str, str], Any] | None = None,
        inference_pipe_api_factory: Callable[[], Any] | None = None,
    ) -> None:
        if not isinstance(spec, WindowsSupervisorExecutionSpec):
            raise TypeError("spec must be a WindowsSupervisorExecutionSpec")
        if not isinstance(execution_id, str) or not execution_id:
            raise ValueError("execution_id is required")
        if not isinstance(capability, bytes) or len(capability) != 32:
            raise ValueError("capability must contain exactly 32 bytes")
        if not isinstance(reconciliation_store, PostgresSupervisorReconciliationStore):
            raise TypeError("reconciliation_store must be a PostgresSupervisorReconciliationStore")
        for name, value in (
            ("capability_store", capability_store), ("manifest_store", manifest_store),
            ("journal_store", journal_store), ("spool_store", spool_store),
        ):
            if value is None:
                raise TypeError(f"{name} is required")
        for name, value in (
            ("spool_stream_factory", spool_stream_factory),
            ("manifest_factory", manifest_factory), ("child_factory", child_factory),
            ("redactor_factory", redactor_factory), ("pipe_service_factory", pipe_service_factory),
        ):
            if not callable(value):
                raise TypeError(f"{name} must be callable")
        self.spec = spec
        self.execution_id = execution_id
        self._capability = capability
        self._capability_store = capability_store
        self._manifest_store = manifest_store
        self._journal_store = journal_store
        self._spool_store = spool_store
        self._reconciliation_store = reconciliation_store
        self._spool_stream_factory = spool_stream_factory
        self._manifest_factory = manifest_factory
        self._child_factory = child_factory
        self._redactor_factory = redactor_factory
        self._pipe_service_factory = pipe_service_factory
        if broker_invocation_service_factory is not None and not callable(broker_invocation_service_factory):
            raise TypeError("broker_invocation_service_factory must be callable")
        if broker_invocation_service_factory is not None:
            if not isinstance(broker_endpoint_id, str) or not re.fullmatch(r"[0-9a-f]{32}", broker_endpoint_id):
                raise ValueError("broker_endpoint_id must be lowercase UUID hex when broker mediation is enabled")
        elif broker_endpoint_id is not None:
            raise ValueError("broker_endpoint_id requires broker_invocation_service_factory")
        if type(appcontainer_isolation) is not bool:
            raise TypeError("appcontainer_isolation must be a bool")
        if broker_invocation_service_factory is not None and not appcontainer_isolation:
            raise ValueError("broker mediation requires appcontainer_isolation=True")
        self._appcontainer_isolation = appcontainer_isolation
        if broker_pipe_api_factory is not None and not callable(broker_pipe_api_factory):
            raise TypeError("broker_pipe_api_factory must be callable")
        if broker_pipe_api_factory is not None and broker_invocation_service_factory is None:
            raise ValueError("broker_pipe_api_factory requires broker mediation")
        self._broker_pipe_api_factory = broker_pipe_api_factory
        self._broker_endpoint_id = broker_endpoint_id
        self._broker_invocation_service_factory = broker_invocation_service_factory
        self._broker_server: Any | None = None
        self._broker_thread: threading.Thread | None = None
        self._broker_error: BaseException | None = None
        if inference_frame_handler_factory is not None:
            if not callable(inference_frame_handler_factory):
                raise TypeError("inference_frame_handler_factory must be callable")
            if not appcontainer_isolation:
                raise ValueError("Inference IPC requires AppContainer execution isolation")
            if not isinstance(inference_endpoint_id, str) or not re.fullmatch(r"[0-9a-f]{32}", inference_endpoint_id):
                raise ValueError("inference_endpoint_id must be lowercase UUID hex when inference IPC is enabled")
        elif inference_endpoint_id is not None:
            raise ValueError("inference_endpoint_id requires inference_frame_handler_factory")
        if inference_pipe_api_factory is not None and not callable(inference_pipe_api_factory):
            raise TypeError("inference_pipe_api_factory must be callable")
        if inference_pipe_api_factory is not None and inference_frame_handler_factory is None:
            raise ValueError("inference_pipe_api_factory requires inference IPC")
        self._inference_endpoint_id = inference_endpoint_id
        self._inference_frame_handler_factory = inference_frame_handler_factory
        self._inference_pipe_api_factory = inference_pipe_api_factory
        self._inference_handler: Any | None = None
        self._inference_server: Any | None = None
        self._inference_thread: threading.Thread | None = None
        self._inference_error: BaseException | None = None
        self._inference_http_token: str | None = None
        self.manifest: Any | None = None
        self.capture: RedactedOutputSpool | None = None
        self._child: Any | None = None
        self._acknowledged = False

    @property
    def bootstrap_capability(self) -> bytes:
        """Execution-scoped secret for the private inherited-pipe handshake only."""
        return self._capability

    @classmethod
    def from_trusted_root(
        cls,
        *,
        root_lease: Any,
        adapter: Any,
        database: DatabaseRuntime,
        spec: WindowsSupervisorExecutionSpec,
        redactor_factory: Callable[[], Any],
        child_factory: Callable[..., Any] | None = None,
        inspector: Any | None = None,
        api_factory: Callable[[], Any] | None = None,
        appcontainer_isolation: bool = False,
        broker_invocation_service_factory: Callable[[str, str], Any] | None = None,
        broker_pipe_api_factory: Callable[[], Any] | None = None,
        inference_frame_handler_factory: Callable[[str, str, str, str], Any] | None = None,
        inference_pipe_api_factory: Callable[[], Any] | None = None,
    ) -> "WindowsSupervisorExecutionLifecycle":
        """Build every durable store from one already-provisioned root lease."""
        if root_lease is None or adapter is None:
            raise TypeError("a provisioned root_lease and its adapter are required")
        if not isinstance(database, DatabaseRuntime):
            raise TypeError("database must be a DatabaseRuntime")
        if not callable(redactor_factory):
            raise TypeError("redactor_factory must be callable")
        attestation = root_lease.attestation
        directory = root_lease.directory_handle
        common = {
            "expected_directory_identity": attestation.identity,
            "expected_directory_dacl_sddl": attestation.directory_dacl_sddl,
            "expected_file_dacl_sddl": attestation.file_dacl_sddl,
        }
        capability_store = WindowsReconnectCapabilityStore(adapter, directory, **common)
        manifest_store = WindowsSupervisorManifestStore(adapter, directory, **common)
        journal_store = WindowsSupervisorJournalStore(adapter, directory, **common)
        spool_store = WindowsSupervisorSpoolStore(adapter, directory, **common)
        reconciliation_store = PostgresSupervisorReconciliationStore(database)

        if type(appcontainer_isolation) is not bool:
            raise TypeError("appcontainer_isolation must be a bool")
        execution_id = uuid.uuid4().hex
        capability = secrets.token_bytes(32)
        endpoint_id = uuid.uuid4().hex
        supervisor_instance_id = uuid.uuid4().hex
        output_name = "output-" + execution_id + ".spool"
        output_relative_path = output_name
        process_inspector = inspector or WindowsProcessIdentityInspector()

        def create_spool_stream(_relative_path: str):
            access = (
                0x80000000 | 0x40000000 | 0x00020000 | 0x00000080
                | 0x00100000 | 0x00040000
            )
            handle = adapter.create_file_child(directory, output_name, desired_access=access)
            try:
                if adapter.file_handle_is_reparse_point(handle) or not adapter.file_handle_is_regular(handle):
                    raise WindowsSupervisorLifecycleError("New output spool is not a regular non-reparse file.")
                _apply_created_file_dacl(adapter, handle, attestation.file_dacl_sddl)
                fd = adapter.file_handle_open_fd(handle, os.O_RDWR)
                return os.fdopen(fd, "w+b")
            finally:
                handle.close()

        def create_manifest(child: Any, _path: str, _endpoint: str):
            return build_supervisor_manifest(
                inspector=process_inspector,
                supervisor_pid=os.getpid(),
                child_pid=child.pid,
                command=spec.command,
                working_directory=spec.working_directory,
                working_directory_identity=spec.working_directory_identity,
                execution_id=execution_id,
                supervisor_instance_id=supervisor_instance_id,
                endpoint_id=endpoint_id,
                output_relative_path=output_relative_path,
                output_limit_bytes=spec.output_limit_bytes,
                task_id=spec.task_id,
                attempt_id=spec.attempt_id,
                harness_id=spec.harness_id,
                worker_id=spec.worker_id,
            )

        def create_pipe(_execution_id: str, _capability: bytes, _endpoint_id: str):
            return WindowsSupervisorPipeService(
                endpoint_id=endpoint_id,
                user_sid=spec.user_sid,
                execution_id=execution_id,
                capability=capability,
                api_factory=api_factory,
            )

        selected_child_factory = child_factory
        if selected_child_factory is None and appcontainer_isolation:
            from integrations.windows_appcontainer_child import WindowsAppContainerChildProcess

            def selected_child_factory(command, *, cwd, environment):
                runtime_access_factory = None
                if inference_frame_handler_factory is not None:
                    from integrations.windows_appcontainer_runtime_access import (
                        WindowsAppContainerRuntimeAccess,
                    )

                    runtime_access_factory = lambda package_sid: WindowsAppContainerRuntimeAccess(
                        package_sid,
                        harness_id=spec.harness_id,
                        harness_executable=spec.command[0],
                        python_executable=getattr(sys, "_base_executable", sys.executable),
                    )
                return WindowsAppContainerChildProcess.create_suspended(
                    command,
                    cwd=cwd,
                    environment=environment,
                    execution_id=execution_id,
                    task_id=(
                        spec.task_id
                        if inference_frame_handler_factory is not None
                        else None
                    ),
                    runtime_access_factory=runtime_access_factory,
                )
        if selected_child_factory is None:
            selected_child_factory = WindowsSuspendedChildProcess.create_suspended

        return cls(
            spec=spec,
            execution_id=execution_id,
            capability=capability,
            capability_store=capability_store,
            manifest_store=manifest_store,
            journal_store=journal_store,
            spool_store=spool_store,
            reconciliation_store=reconciliation_store,
            spool_stream_factory=create_spool_stream,
            manifest_factory=create_manifest,
            child_factory=selected_child_factory,
            redactor_factory=redactor_factory,
            pipe_service_factory=create_pipe,
            broker_endpoint_id=endpoint_id if broker_invocation_service_factory is not None else None,
            broker_invocation_service_factory=broker_invocation_service_factory,
            appcontainer_isolation=appcontainer_isolation,
            broker_pipe_api_factory=broker_pipe_api_factory,
            inference_endpoint_id=endpoint_id if inference_frame_handler_factory is not None else None,
            inference_frame_handler_factory=inference_frame_handler_factory,
            inference_pipe_api_factory=inference_pipe_api_factory,
        )

    def _persist_terminal_ack(self, child: Any, capture: RedactedOutputSpool) -> bool:
        if not capture.terminal or capture.failed or child.poll_exit_code() is None:
            raise WindowsSupervisorLifecycleError(
                "Terminal acknowledgement requires exited child and finalized capture.",
                code="terminal_precondition_failed",
            )
        try:
            records = self._journal_store.discover(
                self.execution_id, capability=self._capability,
            )
        except Exception as exc:
            raise WindowsSupervisorLifecycleError(
                "Authenticated journal discovery failed during terminal acknowledgement.",
                code=getattr(exc, "code", "journal_discovery_failed"),
            ) from exc
        if not records:
            raise WindowsSupervisorLifecycleError(
                "Authenticated lifecycle journal is missing.",
                code="journal_discovery_failed",
            )
        tail = records[-1]
        if tail.state == "running":
            try:
                self._journal_store.append(
                    self.execution_id, sequence=tail.sequence + 1,
                    state="terminal", capability=self._capability,
                )
            except Exception as exc:
                raise WindowsSupervisorLifecycleError(
                    "Terminal journal transition could not be persisted.",
                    code="journal_terminal_append_failed",
                ) from exc
            try:
                records = self._journal_store.discover(
                    self.execution_id, capability=self._capability,
                )
            except Exception as exc:
                raise WindowsSupervisorLifecycleError(
                    "Terminal journal transition could not be verified.",
                    code=getattr(exc, "code", "journal_discovery_failed"),
                ) from exc
            if not records:
                raise WindowsSupervisorLifecycleError(
                    "Terminal journal transition is missing after persistence.",
                    code="journal_discovery_failed",
                )
            tail = records[-1]
        if tail.state != "terminal":
            raise WindowsSupervisorLifecycleError(
                "Journal is not in a terminal-acknowledgeable state.",
                code="journal_discovery_failed",
            )
        try:
            digest = self._journal_store.record_digest(
                self.execution_id, sequence=tail.sequence, capability=self._capability,
            )
        except Exception as exc:
            raise WindowsSupervisorLifecycleError(
                "Authenticated terminal journal digest could not be verified.",
                code="journal_digest_failed",
            ) from exc
        try:
            persisted = self._reconciliation_store.persist_terminal_ack(
                execution_id=self.execution_id,
                task_id=self.spec.task_id,
                attempt_id=self.spec.attempt_id,
                journal_sequence=tail.sequence,
                journal_sha256=digest,
                capture_sequence=capture.capture_sequence,
            )
        except Exception as exc:
            raise WindowsSupervisorLifecycleError(
                "PostgreSQL terminal reconciliation could not be persisted.",
                code="postgres_reconciliation_failed",
            ) from exc
        if persisted is not True:
            raise WindowsSupervisorLifecycleError(
                "PostgreSQL did not confirm durable terminal acknowledgement.",
                code="postgres_reconciliation_failed",
            )
        self._acknowledged = True
        return True

    def _mark_uncertain(self) -> None:
        try:
            records = self._journal_store.discover(self.execution_id, capability=self._capability)
            if records and records[-1].state in {"starting", "running"}:
                tail = records[-1]
                self._journal_store.append(
                    self.execution_id, sequence=tail.sequence + 1,
                    state="uncertain", capability=self._capability,
                )
        except Exception:
            # A missing/corrupt journal is already an unrecoverable quarantine
            # condition. Never replace it with an inferred state.
            pass

    def run(self, *, on_ready: Callable[[], None] | None = None) -> WindowsSupervisorExecutionResult:
        """Persist launch prerequisites, publish readiness, then await durable DB ack."""
        if on_ready is not None and not callable(on_ready):
            raise TypeError("on_ready must be callable when supplied")
        child = None
        capture = None
        stream = None
        primary_error: BaseException | None = None
        try:
            self._capability_store.store(self.execution_id, self._capability)
            if self._inference_frame_handler_factory is not None:
                try:
                    handler = self._inference_frame_handler_factory(
                        self.spec.task_id, self.spec.attempt_id,
                        self.spec.harness_id, self.execution_id,
                    )
                except Exception:
                    raise WindowsSupervisorLifecycleError(
                        "Inference handler initialization failed."
                    ) from None
                if (not callable(getattr(handler, "handle_frame", None))
                        or not callable(getattr(handler, "close", None))):
                    close = getattr(handler, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:
                            pass
                    raise WindowsSupervisorLifecycleError(
                        "Inference frame handler factory returned an invalid handler."
                    )
                self._inference_handler = handler
            child_environment = dict(self.spec.environment)
            child_environment.pop("FRANKENSTEIN_INFERENCE_PIPE", None)
            child_environment.pop("FRANKENSTEIN_CREDENTIAL_BROKER_PIPE", None)
            child_command = self.spec.command
            if self._inference_frame_handler_factory is not None:
                self._inference_http_token = secrets.token_urlsafe(36)
                child_environment["FRANKENSTEIN_INFERENCE_PIPE"] = (
                    rf"\\.\pipe\frankenstein-inference-{self._inference_endpoint_id}"
                )
                child_environment["FRANKENSTEIN_INFERENCE_HTTP_TOKEN"] = (
                    self._inference_http_token
                )
                child_environment["FRANKENSTEIN_HARNESS_ID"] = self.spec.harness_id
                child_environment["FRANKENSTEIN_TASK_ID"] = self.spec.task_id
                selected_model = getattr(self._inference_handler, "model", None)
                selected_model_id = getattr(selected_model, "identifier", None)
                if not isinstance(selected_model_id, str) or not selected_model_id.strip():
                    raise WindowsSupervisorLifecycleError(
                        "The active local model was not detected before harness launch."
                    )
                child_environment["FRANKENSTEIN_LOCAL_MODEL_ID"] = selected_model_id
                selected_context = getattr(selected_model, "context_window", None)
                if isinstance(selected_context, int) and not isinstance(selected_context, bool):
                    child_environment["FRANKENSTEIN_LOCAL_MODEL_CONTEXT_WINDOW"] = str(selected_context)
                selected_output = getattr(selected_model, "max_output_tokens", None)
                if isinstance(selected_output, int) and not isinstance(selected_output, bool):
                    child_environment["FRANKENSTEIN_LOCAL_MODEL_MAX_OUTPUT_TOKENS"] = str(selected_output)
                module_root = str(Path(__file__).resolve().parents[1])
                python_paths = [module_root]
                python_paths.extend(
                    item for item in sys.path
                    if isinstance(item, str) and item and item not in python_paths
                )
                inherited_pythonpath = child_environment.get("PYTHONPATH")
                if inherited_pythonpath:
                    python_paths.extend(
                        item for item in inherited_pythonpath.split(os.pathsep)
                        if item and item not in python_paths
                    )
                child_environment["PYTHONPATH"] = os.pathsep.join(python_paths)
                # Launch the base interpreter directly. The venv executable
                # can be a redirector whose runtime files are not beside it;
                # the AppContainer runtime lease grants access to this exact
                # interpreter installation and its adjacent DLLs.
                python_executable = Path(
                    getattr(sys, "_base_executable", sys.executable)
                ).resolve()
                if not python_executable.is_file():
                    raise WindowsSupervisorLifecycleError(
                        "Base Python interpreter is unavailable for isolated inference."
                    )
                child_command = (
                    str(python_executable),
                    "-m",
                    "integrations.windows_inference_harness_wrapper",
                    "--",
                    *self.spec.command,
                )
            if self._broker_invocation_service_factory is not None:
                if not self._appcontainer_isolation:
                    raise WindowsSupervisorLifecycleError(
                        "Trusted broker mediation requires AppContainer execution isolation."
                    )
                child_environment["FRANKENSTEIN_CREDENTIAL_BROKER_PIPE"] = (
                    rf"\\.\pipe\frankenstein-broker-{self._broker_endpoint_id}"
                )
            child = self._child_factory(
                child_command,
                cwd=self.spec.working_directory,
                environment=child_environment,
            )
            self._child = child
            output_path = "output-" + self.execution_id + ".spool"
            stream = self._spool_stream_factory(output_path)
            redactor = self._redactor_factory()
            if self._inference_http_token is not None:
                register_secret = getattr(redactor, "register", None)
                if not callable(register_secret):
                    raise WindowsSupervisorLifecycleError(
                        "Output redactor cannot register the local inference capability."
                    )
                try:
                    register_secret(CredentialValue(self._inference_http_token))
                except Exception:
                    raise WindowsSupervisorLifecycleError(
                        "Local inference capability could not be registered for output redaction."
                    ) from None
            capture = RedactedOutputSpool(
                stream, redactor,
                max_output_bytes=self.spec.output_limit_bytes,
            )
            self.capture = capture
            manifest = self._manifest_factory(child, output_path, "")
            self._manifest_store.store(manifest, capability=self._capability)
            self.manifest = manifest
            self._journal_store.append(
                self.execution_id, sequence=1, state="starting",
                capability=self._capability,
            )

            pipe_service = self._pipe_service_factory(
                self.execution_id, self._capability, manifest.endpoint_id,
            )
            if self._broker_invocation_service_factory is not None:
                from integrations.windows_broker_ipc import WindowsBrokerPipeServer

                invocation_service = self._broker_invocation_service_factory(
                    self.spec.task_id, self.spec.attempt_id,
                )
                self._broker_server = WindowsBrokerPipeServer(
                    endpoint_id=self._broker_endpoint_id,
                    user_sid=self.spec.user_sid,
                    package_sid=child.package_sid,
                    job_handle=child.job_handle,
                    task_id=self.spec.task_id,
                    attempt_id=self.spec.attempt_id,
                    invocation_service=invocation_service,
                    api=self._broker_pipe_api_factory() if self._broker_pipe_api_factory else None,
                )
                listening = threading.Event()

                def serve_broker() -> None:
                    try:
                        self._broker_server.serve_once(on_listening=listening.set)
                    except BaseException as exc:
                        self._broker_error = exc

                self._broker_thread = threading.Thread(
                    target=serve_broker,
                    name=f"frankenstein-broker-{self.execution_id[:8]}",
                    daemon=True,
                )
                self._broker_thread.start()
                if not listening.wait(5.0):
                    raise WindowsSupervisorLifecycleError(
                        "Credential broker pipe did not become ready before harness launch."
                    )
            if self._inference_frame_handler_factory is not None:
                from integrations.windows_inference_ipc import WindowsInferencePipeServer

                handler = self._inference_handler
                server = None

                def dispatch_inference_frame(frame) -> None:
                    handler.handle_frame(frame, server.send_frame)

                try:
                    pipe_api = (
                        self._inference_pipe_api_factory()
                        if self._inference_pipe_api_factory else None
                    )
                except Exception:
                    raise WindowsSupervisorLifecycleError(
                        "Inference pipe API initialization failed."
                    ) from None
                server = WindowsInferencePipeServer(
                    endpoint_id=self._inference_endpoint_id,
                    user_sid=self.spec.user_sid,
                    package_sid=child.package_sid,
                    job_handle=child.job_handle,
                    on_frame=dispatch_inference_frame,
                    api=pipe_api,
                )
                self._inference_server = server
                listening = threading.Event()

                def serve_inference() -> None:
                    try:
                        server.serve(on_listening=listening.set)
                    except BaseException as exc:
                        self._inference_error = exc
                        listening.set()

                self._inference_thread = threading.Thread(
                    target=serve_inference,
                    name=f"frankenstein-inference-{self.execution_id[:8]}",
                    daemon=True,
                )
                self._inference_thread.start()
                if not listening.wait(5.0):
                    raise WindowsSupervisorLifecycleError(
                        "Inference pipe did not become ready before harness launch."
                    )
                if self._inference_error is not None:
                    raise WindowsSupervisorLifecycleError(
                        "Inference pipe failed during startup."
                    ) from None
            pump = WindowsSupervisorOutputPump(
                (child.stdout, child.stderr), capture, cancel=child.cancel,
            )
            control = WindowsSupervisorControlPlane(
                pipe_service=pipe_service,
                child=child,
                capture=capture,
                persist_terminal_ack=lambda: self._persist_terminal_ack(child, capture),
            )

            def started() -> None:
                if self._inference_error is not None:
                    raise WindowsSupervisorLifecycleError(
                        "Inference pipe failed before harness resume."
                    ) from None
                child.resume()
                self._journal_store.append(
                    self.execution_id, sequence=2, state="running",
                    capability=self._capability,
                )

            runtime = WindowsSupervisorExecutionRuntime(
                child=child, output_pump=pump, control_plane=control,
                on_started=started,
                on_ready=on_ready,
            )
            exit_code = runtime.run()
            self._stop_inference_server()
            if self._broker_server is not None and self._broker_thread is not None:
                if self._broker_thread.is_alive():
                    self._broker_server.cancel()
                self._broker_thread.join(timeout=15.0)
                if self._broker_thread.is_alive():
                    raise WindowsSupervisorLifecycleError(
                        "Credential broker server did not stop after harness termination."
                    )
                if self._broker_error is not None:
                    raise WindowsSupervisorLifecycleError(
                        "Credential broker request failed during harness execution."
                    ) from self._broker_error
            records = self._journal_store.discover(self.execution_id, capability=self._capability)
            if not self._acknowledged or not records or records[-1].state != "terminal":
                raise WindowsSupervisorLifecycleError("Runtime exited without a durable terminal acknowledgement.")
            return WindowsSupervisorExecutionResult(
                execution_id=self.execution_id,
                exit_code=exit_code,
                capture_sequence=capture.capture_sequence,
                journal_sequence=records[-1].sequence,
                acknowledged=True,
            )
        except BaseException as exc:
            primary_error = exc
            self._mark_uncertain()
            if capture is not None and not capture.terminal and not capture.failed:
                try:
                    capture.abort()
                except Exception:
                    pass
            raise
        finally:
            cleanup_error: BaseException | None = None
            try:
                self._stop_inference_server()
            except Exception as exc:
                if primary_error is None:
                    cleanup_error = exc
            if self._inference_handler is not None:
                try:
                    self._inference_handler.close()
                except Exception:
                    if primary_error is None and cleanup_error is None:
                        cleanup_error = WindowsSupervisorLifecycleError(
                            "Inference handler cleanup failed."
                        )
                finally:
                    self._inference_handler = None
            self._inference_http_token = None
            if self._broker_server is not None and self._broker_thread is not None and self._broker_thread.is_alive():
                try:
                    self._broker_server.cancel()
                    self._broker_thread.join(timeout=15.0)
                except Exception:
                    pass
            if child is not None:
                try:
                    child.close()
                except Exception as exc:
                    if primary_error is None and cleanup_error is None:
                        cleanup_error = exc
            if self._inference_thread is not None and self._inference_thread.is_alive():
                self._inference_thread.join(timeout=5.0)
                if self._inference_thread.is_alive() and primary_error is None and cleanup_error is None:
                    cleanup_error = WindowsSupervisorLifecycleError(
                        "Inference pipe thread remained active after child teardown."
                    )
            if capture is not None:
                try:
                    capture.close()
                except Exception as exc:
                    if primary_error is None and cleanup_error is None:
                        cleanup_error = exc
            elif stream is not None:
                try:
                    stream.close()
                except Exception as exc:
                    if primary_error is None and cleanup_error is None:
                        cleanup_error = exc
            if cleanup_error is not None:
                raise cleanup_error

    def _stop_inference_server(self) -> None:
        if (self._inference_server is None or self._inference_thread is None
                or self._inference_thread.ident is None):
            return
        if self._inference_thread.is_alive():
            self._inference_server.cancel()
        self._inference_thread.join(timeout=15.0)
        if self._inference_thread.is_alive():
            raise WindowsSupervisorLifecycleError(
                "Inference pipe server did not stop after harness termination."
            )
        if self._inference_error is not None:
            raise WindowsSupervisorLifecycleError(
                "Inference pipe failed during harness execution."
            ) from None

    def recover_completed(self) -> RecoveredSupervisorAcknowledgement:
        """Reconcile a previously completed execution using its DPAPI capability."""
        capability = self._capability_store.load(self.execution_id)
        return reconcile_completed_supervisor_from_root(
            journal_store=self._journal_store,
            manifest_store=self._manifest_store,
            spool_store=self._spool_store,
            reconciliation_store=self._reconciliation_store,
            execution_id=self.execution_id,
            capability=capability,
            task_id=self.spec.task_id,
            attempt_id=self.spec.attempt_id,
        )
