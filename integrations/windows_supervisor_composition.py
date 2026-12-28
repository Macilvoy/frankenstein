"""Trusted production composition for detached Windows supervisor executions.

Trust anchors are deployment-owned inputs. No expected filesystem identity or
DACL is derived from the candidate supervision root. The detached bootstrap
request selects a configured root and supplies only ephemeral task execution
inputs; database and redaction dependencies remain owned by the application.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from core.orchestrator.database import DatabaseRuntime
from integrations.windows_acl import WindowsAclError, protected_dacl_sddl_matches
from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_acl_pywin32_handles import PyWin32WindowsHandleAclAdapter
from integrations.windows_process_supervision_root import (
    WindowsSupervisionRootAttestationStore,
    WindowsSupervisionRootLease,
    WindowsSupervisionRootProvisioner,
)
from integrations.windows_supervisor_bootstrap import SupervisorBootstrapRequest
from integrations.windows_supervisor_lifecycle import (
    WindowsSupervisorExecutionLifecycle,
    WindowsSupervisorExecutionSpec,
)
from integrations.windows_process_supervision import SupervisorManifestError


class WindowsSupervisorCompositionError(RuntimeError):
    """Trusted detached-supervisor dependencies could not be composed safely."""


@dataclass(frozen=True, slots=True)
class WindowsSupervisorRootTrust:
    """Installer-owned trust anchors for one named supervision root."""

    root_id: str
    parent_path: Path
    root_path: Path
    parent_identity: WindowsDirectoryIdentity
    parent_dacl_sddl: str
    attestation_file_dacl_sddl: str

    def __post_init__(self) -> None:
        if not isinstance(self.root_id, str) or not self.root_id:
            raise ValueError("root_id is required")
        if (not isinstance(self.parent_path, Path) or not self.parent_path.is_absolute()
                or not isinstance(self.root_path, Path) or not self.root_path.is_absolute()):
            raise ValueError("Trusted parent and root paths must be absolute Path values")
        if self.root_path.parent != self.parent_path or self.root_path.name in {"", ".", ".."}:
            raise ValueError("The supervision root must be a direct child of its trusted parent")
        if not isinstance(self.parent_identity, WindowsDirectoryIdentity):
            raise TypeError("parent_identity must be a WindowsDirectoryIdentity")
        if not self.parent_dacl_sddl or not self.attestation_file_dacl_sddl:
            raise ValueError("Trusted parent and attestation-file DACLs are required")


class WindowsSupervisorDetachedExecutionHost:
    """Own root/parent handles for the complete detached lifecycle run."""

    def __init__(
        self,
        *,
        lifecycle: WindowsSupervisorExecutionLifecycle,
        parent_handle: Any,
        root_lease: WindowsSupervisionRootLease,
    ) -> None:
        self._lifecycle = lifecycle
        self._parent_handle = parent_handle
        self._root_lease = root_lease
        self._closed = False

    @property
    def execution_id(self) -> str:
        return self._lifecycle.execution_id

    @property
    def manifest(self) -> Any:
        return self._lifecycle.manifest

    @property
    def bootstrap_capability(self) -> bytes:
        return self._lifecycle.bootstrap_capability

    def run(self, *, on_ready: Callable[[], None] | None = None) -> Any:
        if self._closed:
            raise WindowsSupervisorCompositionError("Detached execution host is closed.")
        try:
            return self._lifecycle.run(on_ready=on_ready)
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._root_lease.close()
        finally:
            self._parent_handle.close()


def build_detached_supervisor_host(
    request: SupervisorBootstrapRequest,
    *,
    root_trust: WindowsSupervisorRootTrust,
    database: DatabaseRuntime,
    user_sid: str,
    redactor_factory_resolver: Callable[[str, Mapping[str, str]], Callable[[], Any]],
    adapter: Any | None = None,
    api_factory: Callable[[], Any] | None = None,
    broker_invocation_service_factory: Callable[[str, str], Any] | None = None,
    inference_frame_handler_factory: Callable[[str, str, str, str], Any] | None = None,
    inference_pipe_api_factory: Callable[[], Any] | None = None,
) -> WindowsSupervisorDetachedExecutionHost:
    """Build a detached lifecycle only after verifying installer-owned trust.

    The parent directory is opened first and checked against the configured
    file identity and protected DACL. The DPAPI attestation is then loaded
    relative to that retained handle, and only that attestation can authorize
    handle-relative reopening of the root. The working directory identity is
    captured from a separately opened, non-reparse directory handle.
    """
    if not isinstance(request, SupervisorBootstrapRequest):
        raise TypeError("request must be a SupervisorBootstrapRequest")
    if not isinstance(root_trust, WindowsSupervisorRootTrust):
        raise TypeError("root_trust must be a WindowsSupervisorRootTrust")
    if request.root_id != root_trust.root_id:
        raise WindowsSupervisorCompositionError("Bootstrap root selector is not configured.")
    if not isinstance(database, DatabaseRuntime):
        raise TypeError("database must be a DatabaseRuntime")
    if not isinstance(user_sid, str) or not user_sid:
        raise ValueError("The authenticated current-user SID is required")
    if not callable(redactor_factory_resolver):
        raise TypeError("redactor_factory_resolver must be callable")

    filesystem = adapter or PyWin32WindowsHandleAclAdapter()
    parent_handle = None
    root_lease = None
    working_handle = None
    stage = "open_trusted_parent"
    try:
        parent_handle = filesystem.open_directory(root_trust.parent_path)
        if not filesystem.handle_is_directory(parent_handle):
            raise WindowsSupervisorCompositionError("Configured supervision parent is not a directory.")
        if filesystem.handle_is_reparse_point(parent_handle):
            raise WindowsSupervisorCompositionError("Configured supervision parent is a reparse point.")
        if filesystem.handle_identity(parent_handle) != root_trust.parent_identity:
            raise WindowsSupervisorCompositionError("Configured supervision parent identity changed.")
        if not protected_dacl_sddl_matches(
            filesystem.read_handle_dacl_sddl(parent_handle),
            root_trust.parent_dacl_sddl,
        ):
            raise WindowsSupervisorCompositionError("Configured supervision parent DACL changed.")

        stage = "load_root_attestation"
        attestation_store = WindowsSupervisionRootAttestationStore(
            filesystem,
            parent_handle,
            expected_parent_identity=root_trust.parent_identity,
            expected_parent_dacl_sddl=root_trust.parent_dacl_sddl,
            expected_file_dacl_sddl=root_trust.attestation_file_dacl_sddl,
        )
        attestation = attestation_store.load(
            root_trust.root_path.name, root_trust.root_path,
        )
        stage = "reopen_attested_supervision_root"
        root_lease = WindowsSupervisionRootProvisioner(filesystem).open_existing(
            parent_handle=parent_handle,
            parent_identity=root_trust.parent_identity,
            root_name=root_trust.root_path.name,
            root_path=root_trust.root_path,
            attestation=attestation,
        )

        stage = "verify_working_directory"
        working_path = Path(request.working_directory)
        working_handle = filesystem.open_directory(working_path)
        if (not filesystem.handle_is_directory(working_handle)
                or filesystem.handle_is_reparse_point(working_handle)):
            raise WindowsSupervisorCompositionError(
                "Requested working directory is not a verified non-reparse directory."
            )
        working_identity = filesystem.handle_identity(working_handle)
        working_handle.close()
        working_handle = None

        stage = "resolve_redaction_profile"
        redactor_factory = redactor_factory_resolver(
            request.redaction_profile, request.redaction_material,
        )
        if not callable(redactor_factory):
            raise WindowsSupervisorCompositionError(
                "Configured redaction profile did not provide a redactor factory."
            )
        stage = "build_execution_spec"
        spec = WindowsSupervisorExecutionSpec(
            command=request.command,
            working_directory=working_path,
            working_directory_identity=working_identity,
            environment=request.environment,
            task_id=request.task_id,
            attempt_id=request.attempt_id,
            harness_id=request.harness_id,
            worker_id=request.worker_id,
            user_sid=user_sid,
            output_limit_bytes=request.output_limit_bytes,
        )
        stage = "create_execution_lifecycle"
        broker_factory = broker_invocation_service_factory
        if broker_factory is not None and not callable(broker_factory):
            raise WindowsSupervisorCompositionError(
                "Trusted broker invocation service factory is invalid."
            )
        lifecycle = WindowsSupervisorExecutionLifecycle.from_trusted_root(
            root_lease=root_lease,
            adapter=filesystem,
            database=database,
            spec=spec,
            redactor_factory=redactor_factory,
            api_factory=api_factory,
            appcontainer_isolation=(broker_factory is not None or inference_frame_handler_factory is not None),
            broker_invocation_service_factory=broker_factory,
            inference_frame_handler_factory=inference_frame_handler_factory,
            inference_pipe_api_factory=inference_pipe_api_factory,
        )
        host = WindowsSupervisorDetachedExecutionHost(
            lifecycle=lifecycle,
            parent_handle=parent_handle,
            root_lease=root_lease,
        )
        parent_handle = None
        root_lease = None
        return host
    except WindowsSupervisorCompositionError:
        raise
    except Exception as exc:
        # Never forward arbitrary exception messages: OS/provider errors can
        # embed paths, request fields, or credential material. The following
        # SupervisorManifestError messages are fixed validation outcomes from
        # trusted-store constructors, so allow-list them to identify which
        # root invariant rejected the retained handle.
        cause_type = type(exc).__name__[:80]
        detail = f"Detached supervisor composition failed during {stage} ({cause_type})"
        safe_manifest_details = {
            "Capability storage root is not a directory.",
            "Capability storage root cannot be a reparse point.",
            "Capability storage root identity changed.",
            "Capability storage root DACL does not match policy.",
            "Manifest storage root is not a directory.",
            "Manifest storage root is a reparse point.",
            "Manifest storage root identity changed.",
            "Manifest storage root DACL changed.",
            "Journal root is not a directory.",
            "Journal root is a reparse point.",
            "Journal root identity changed.",
            "Journal root DACL changed.",
            "Spool root is not a directory.",
            "Spool root is a reparse point.",
            "Spool root identity changed.",
            "Spool root DACL changed.",
        }
        if isinstance(exc, SupervisorManifestError) and str(exc) in safe_manifest_details:
            detail += f": {exc}"
        raise WindowsSupervisorCompositionError(detail + ".") from exc
    finally:
        if working_handle is not None:
            working_handle.close()
        if root_lease is not None:
            root_lease.close()
        if parent_handle is not None:
            parent_handle.close()

def configured_lifecycle_factory(
    *,
    root_trust_resolver: Callable[[str], WindowsSupervisorRootTrust],
    database_factory: Callable[[], DatabaseRuntime],
    user_sid_provider: Callable[[], str],
    redactor_factory_resolver: Callable[[str, Mapping[str, str]], Callable[[], Any]],
    adapter_factory: Callable[[], Any] | None = None,
    api_factory: Callable[[], Any] | None = None,
    broker_invocation_service_factory: Callable[[str, str], Any] | None = None,
    inference_frame_handler_factory: Callable[[str, str, str, str], Any] | None = None,
    inference_pipe_api_factory: Callable[[], Any] | None = None,
) -> Callable[[SupervisorBootstrapRequest], WindowsSupervisorDetachedExecutionHost]:
    """Create the lifecycle_factory callback consumed by run_supervisor_bootstrap.

    Resolvers are deployment-owned: they select a pre-provisioned trust record,
    open the configured database runtime, obtain the current user's SID, and
    instantiate only an allow-listed redaction profile. None of these trust
    anchors or providers can be selected by arbitrary bootstrap payload fields.
    """
    for name, callback in (
        ("root_trust_resolver", root_trust_resolver),
        ("database_factory", database_factory),
        ("user_sid_provider", user_sid_provider),
        ("redactor_factory_resolver", redactor_factory_resolver),
        ("broker_invocation_service_factory", broker_invocation_service_factory),
        ("inference_frame_handler_factory", inference_frame_handler_factory),
        ("inference_pipe_api_factory", inference_pipe_api_factory),
    ):
        if callback is None and name in {
            "broker_invocation_service_factory",
            "inference_frame_handler_factory",
            "inference_pipe_api_factory",
        }:
            continue
        if not callable(callback):
            raise TypeError(f"{name} must be callable")

    def create(request: SupervisorBootstrapRequest) -> WindowsSupervisorDetachedExecutionHost:
        trust = root_trust_resolver(request.root_id)
        if not isinstance(trust, WindowsSupervisorRootTrust) or trust.root_id != request.root_id:
            raise WindowsSupervisorCompositionError(
                "Configured root resolver did not return the selected trusted root."
            )
        return build_detached_supervisor_host(
            request,
            root_trust=trust,
            database=database_factory(),
            user_sid=user_sid_provider(),
            redactor_factory_resolver=redactor_factory_resolver,
            adapter=adapter_factory() if adapter_factory is not None else None,
            api_factory=api_factory,
            broker_invocation_service_factory=broker_invocation_service_factory,
            inference_frame_handler_factory=inference_frame_handler_factory,
            inference_pipe_api_factory=inference_pipe_api_factory,
        )

    return create

def run_configured_supervisor_bootstrap(
    *,
    root_trust_resolver: Callable[[str], WindowsSupervisorRootTrust],
    database_factory: Callable[[], DatabaseRuntime],
    user_sid_provider: Callable[[], str],
    redactor_factory_resolver: Callable[[str, Mapping[str, str]], Callable[[], Any]],
    adapter_factory: Callable[[], Any] | None = None,
    api_factory: Callable[[], Any] | None = None,
    environ: Any | None = None,
    process_api: Any | None = None,
    pipe_api: Any | None = None,
    broker_invocation_service_factory: Callable[[str, str], Any] | None = None,
    inference_frame_handler_factory: Callable[[str, str, str, str], Any] | None = None,
    inference_pipe_api_factory: Callable[[], Any] | None = None,
) -> Any:
    """Run the actual inherited-handle entrypoint with trusted composition.

    This is the executable-facing bridge: callers provide only deployment
    configuration providers, while the entrypoint owns handle consumption,
    request framing, nonce-bound readiness, and lifecycle execution.
    """
    from integrations.windows_supervisor_entrypoint import run_supervisor_bootstrap

    factory = configured_lifecycle_factory(
        root_trust_resolver=root_trust_resolver,
        database_factory=database_factory,
        user_sid_provider=user_sid_provider,
        redactor_factory_resolver=redactor_factory_resolver,
        adapter_factory=adapter_factory,
        api_factory=api_factory,
        broker_invocation_service_factory=broker_invocation_service_factory,
        inference_frame_handler_factory=inference_frame_handler_factory,
        inference_pipe_api_factory=inference_pipe_api_factory,
    )
    return run_supervisor_bootstrap(
        lifecycle_factory=factory,
        environ=environ,
        process_api=process_api,
        pipe_api=pipe_api,
    )

