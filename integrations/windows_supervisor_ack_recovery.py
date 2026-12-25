"""Restart-time recovery for durable detached-supervisor terminal ACK intents.

This component never launches a harness or supervisor. It reopens only an
installer-trusted root, retrieves the execution-bound DPAPI capability,
authenticates the existing supervisor endpoint, and acknowledges only after
rechecking that the task and current attempt are durably terminal.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Callable

from core.orchestrator.database import DatabaseRuntime
from integrations.windows_acl import protected_dacl_sddl_matches
from integrations.windows_acl_pywin32_handles import PyWin32WindowsHandleAclAdapter
from integrations.windows_process_identity import WindowsProcessIdentityInspector
from integrations.windows_process_supervision import (
    WindowsReconnectCapabilityStore,
    WindowsSupervisorManifestStore,
)
from integrations.windows_process_supervision_root import (
    WindowsSupervisionRootAttestationStore,
    WindowsSupervisionRootProvisioner,
)
from integrations.windows_supervisor_ack_outbox import (
    PendingSupervisorAck,
    PostgresSupervisorAckOutbox,
)
from integrations.windows_supervisor_client import WindowsSupervisorExecutionClient
from integrations.windows_supervisor_deployment import WindowsSupervisorDeploymentConfig
from integrations.windows_supervisor_reconciliation import PostgresSupervisorReconciliationStore


class SupervisorAckRecoveryError(RuntimeError):
    """A pending terminal ACK could not be safely recovered."""


@dataclass(frozen=True, slots=True)
class SupervisorAckRecoveryReport:
    scanned: int
    acknowledged: tuple[str, ...]
    deferred: tuple[str, ...]


class WindowsSupervisorPendingAckRecovery:
    """Recover pending ACKs using deployment-owned root trust and DPAPI.

    Each row is independently fail-closed: a missing process, changed root,
    invalid capability, mismatched manifest, nonterminal task, or IPC failure
    leaves the outbox row pending for later retry or operator investigation.
    """

    def __init__(
        self,
        *,
        database: DatabaseRuntime,
        deployment: WindowsSupervisorDeploymentConfig,
        api_factory: Callable[[], Any] | None = None,
        adapter_factory: Callable[[], Any] | None = None,
        process_inspector: Any | None = None,
        outbox: PostgresSupervisorAckOutbox | None = None,
    ) -> None:
        if not isinstance(database, DatabaseRuntime):
            raise TypeError("database must be a DatabaseRuntime")
        if not isinstance(deployment, WindowsSupervisorDeploymentConfig):
            raise TypeError("deployment must be a verified deployment config")
        if api_factory is not None and not callable(api_factory):
            raise TypeError("api_factory must be callable")
        if adapter_factory is not None and not callable(adapter_factory):
            raise TypeError("adapter_factory must be callable")
        self._database = database
        self._deployment = deployment
        self._api_factory = api_factory
        self._adapter_factory = adapter_factory or PyWin32WindowsHandleAclAdapter
        self._inspector = process_inspector or WindowsProcessIdentityInspector()
        self._outbox = outbox or PostgresSupervisorAckOutbox(database)
        self._reconciliation = PostgresSupervisorReconciliationStore(database)

    def recover_pending(self, *, limit: int = 100) -> SupervisorAckRecoveryReport:
        pending = self._outbox.list_pending(limit=limit)
        acknowledged: list[str] = []
        deferred: list[str] = []
        for item in pending:
            try:
                self._recover_one(item)
                acknowledged.append(item.execution_id)
            except Exception:
                # Keep the durable intent pending. Do not expose exception text,
                # capability material, or filesystem details in worker status.
                deferred.append(item.execution_id)
        return SupervisorAckRecoveryReport(
            scanned=len(pending),
            acknowledged=tuple(acknowledged),
            deferred=tuple(deferred),
        )

    def _recover_one(self, item: PendingSupervisorAck) -> None:
        if not self._outbox.is_task_attempt_terminal(item):
            raise SupervisorAckRecoveryError("Task/attempt is not durably terminal.")
        try:
            already_acknowledged = self._reconciliation.has_terminal_ack(
                execution_id=item.execution_id, task_id=item.task_id,
                attempt_id=item.attempt_id,
            )
        except Exception:
            # Evidence lookup is an optimization for lost responses. If it is
            # unavailable, continue with authenticated supervisor ACK rather
            # than deferring an otherwise recoverable pending outbox record.
            already_acknowledged = False
        if already_acknowledged:
            if not self._outbox.mark_acknowledged(item.execution_id):
                raise SupervisorAckRecoveryError("Durable ACK outbox update was not confirmed.")
            return
        trust = self._deployment.resolve_root(item.root_id)
        if trust is None or trust.root_id != item.root_id:
            raise SupervisorAckRecoveryError("Pending ACK references an unknown trusted root.")

        adapter = self._adapter_factory()
        parent_handle = None
        root_lease = None
        try:
            parent_handle = adapter.open_directory(trust.parent_path)
            if (not adapter.handle_is_directory(parent_handle)
                    or adapter.handle_is_reparse_point(parent_handle)
                    or adapter.handle_identity(parent_handle) != trust.parent_identity
                    or not protected_dacl_sddl_matches(
                        adapter.read_handle_dacl_sddl(parent_handle),
                        trust.parent_dacl_sddl,
                    )):
                raise SupervisorAckRecoveryError("Trusted supervision parent verification failed.")

            attestation_store = WindowsSupervisionRootAttestationStore(
                adapter,
                parent_handle,
                expected_parent_identity=trust.parent_identity,
                expected_parent_dacl_sddl=trust.parent_dacl_sddl,
                expected_file_dacl_sddl=trust.attestation_file_dacl_sddl,
            )
            attestation = attestation_store.load(trust.root_path.name, trust.root_path)
            root_lease = WindowsSupervisionRootProvisioner(adapter).open_existing(
                parent_handle=parent_handle,
                parent_identity=trust.parent_identity,
                root_name=trust.root_path.name,
                root_path=trust.root_path,
                attestation=attestation,
            )
            common = {
                "expected_directory_identity": attestation.identity,
                "expected_directory_dacl_sddl": attestation.directory_dacl_sddl,
                "expected_file_dacl_sddl": attestation.file_dacl_sddl,
            }
            capability = WindowsReconnectCapabilityStore(
                adapter, root_lease.directory_handle, **common,
            ).load(item.execution_id)
            manifest = WindowsSupervisorManifestStore(
                adapter, root_lease.directory_handle, **common,
            ).load(item.execution_id, capability=capability)

            if (
                manifest.execution_id != item.execution_id
                or manifest.endpoint_id != item.endpoint_id
                or manifest.supervisor_pid != item.supervisor_pid
                or manifest.task_id != item.task_id
                or manifest.attempt_id != item.attempt_id
                or manifest.harness_id != item.harness_id
            ):
                raise SupervisorAckRecoveryError("Authenticated manifest does not match the ACK intent.")

            process = self._inspector.inspect(item.supervisor_pid)
            if process.creation_time_100ns * 100 != manifest.supervisor_created_at_ns:
                raise SupervisorAckRecoveryError("Supervisor PID has been reused or changed.")

            client = WindowsSupervisorExecutionClient(
                endpoint_id=item.endpoint_id,
                execution_id=item.execution_id,
                capability=capability,
                api_factory=self._api_factory,
            )
            try:
                client.acknowledge_terminal()
            except Exception:
                try:
                    confirmed = self._reconciliation.has_terminal_ack(
                        execution_id=item.execution_id, task_id=item.task_id,
                        attempt_id=item.attempt_id,
                    )
                except Exception:
                    confirmed = False
                if not confirmed:
                    raise
            if not self._outbox.mark_acknowledged(item.execution_id):
                raise SupervisorAckRecoveryError("Durable ACK outbox update was not confirmed.")
        finally:
            try:
                if root_lease is not None:
                    root_lease.close()
            finally:
                if parent_handle is not None:
                    parent_handle.close()


@dataclass(frozen=True, slots=True)
class SupervisorLiveExecutionIdentity:
    """Minimal database identity required to reconnect to a running supervisor."""

    execution_id: str
    task_id: str
    attempt_id: str
    harness_id: str
    root_id: str
    endpoint_id: str
    supervisor_pid: int

    def __post_init__(self) -> None:
        if not all(isinstance(value, str) and value for value in (
            self.execution_id, self.task_id, self.attempt_id, self.harness_id,
            self.root_id, self.endpoint_id,
        )):
            raise ValueError("Live supervisor identity fields are required.")
        if not re.fullmatch(r"[0-9a-f]{32}", self.endpoint_id) or type(self.supervisor_pid) is not int or self.supervisor_pid <= 0:
            raise ValueError("Live supervisor endpoint or PID is invalid.")


@dataclass(frozen=True, slots=True)
class ReconnectedSupervisorExecution:
    """Authenticated connection to an already-running supervisor."""

    identity: SupervisorLiveExecutionIdentity
    client: WindowsSupervisorExecutionClient
    manifest: Any


class WindowsSupervisorLiveReconnectProvider:
    """Reopen an existing running supervisor using DB identity and installer trust.

    This provider never launches a process. It verifies the current running
    task/attempt, trusted root attestation, DPAPI capability, authenticated
    manifest, supervisor PID creation time, and live IPC state before returning
    a client. It deliberately does not advertise worker reattachment itself:
    callers must also restore their durable output cursor and persistence reader.
    """

    def __init__(
        self,
        *,
        database: DatabaseRuntime,
        deployment: WindowsSupervisorDeploymentConfig,
        api_factory: Callable[[], Any] | None = None,
        adapter_factory: Callable[[], Any] | None = None,
        process_inspector: Any | None = None,
        identity_loader: Callable[[str, str], SupervisorLiveExecutionIdentity] | None = None,
    ) -> None:
        if not isinstance(database, DatabaseRuntime):
            raise TypeError("database must be a DatabaseRuntime")
        if not isinstance(deployment, WindowsSupervisorDeploymentConfig):
            raise TypeError("deployment must be a verified deployment config")
        if api_factory is not None and not callable(api_factory):
            raise TypeError("api_factory must be callable")
        if identity_loader is not None and not callable(identity_loader):
            raise TypeError("identity_loader must be callable")
        self._database = database
        self._deployment = deployment
        self._api_factory = api_factory
        self._adapter_factory = adapter_factory or PyWin32WindowsHandleAclAdapter
        self._inspector = process_inspector or WindowsProcessIdentityInspector()
        self._identity_loader = identity_loader or self._load_running_identity

    def _load_running_identity(self, task_id: str, attempt_id: str) -> SupervisorLiveExecutionIdentity:
        schema = self._database.settings.schema
        if not isinstance(schema, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise SupervisorAckRecoveryError("Invalid database schema.")
        tasks = '"' + schema + '".frank_tasks'
        attempts = '"' + schema + '".frank_execution_attempts'
        with self._database.connect(purpose="supervisor.live_reconnect") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT t.status, t.current_attempt_id, a.status, a.harness_id, a.metadata
                        FROM {tasks} t JOIN {attempts} a ON a.task_id=t.id
                        WHERE t.id=%s AND a.id=%s""",
                    (task_id, attempt_id),
                )
                row = cursor.fetchone()
        if row is None or str(row[1]) != attempt_id or row[0] != "executing" or row[2] != "running":
            raise SupervisorAckRecoveryError("Task/attempt is not the current running execution.")
        metadata = row[4]
        if not isinstance(metadata, dict) or metadata.get("dispatch_state") != "started":
            raise SupervisorAckRecoveryError("Persisted dispatch identity is incomplete.")
        return SupervisorLiveExecutionIdentity(
            execution_id=metadata.get("harness_execution_id"),
            task_id=task_id,
            attempt_id=attempt_id,
            harness_id=row[3],
            # The adapter persists supervisor identity under the native_*
            # namespace. Accept the former names only for executions created
            # before that durable metadata contract was introduced.
            root_id=metadata.get("native_root_id", metadata.get("supervisor_root_id")),
            endpoint_id=metadata.get("native_endpoint_id", metadata.get("supervisor_endpoint_id")),
            supervisor_pid=int(metadata.get("native_process_id", metadata.get("supervisor_pid", 0))),
        )

    def reconnect(self, *, task_id: str, attempt_id: str) -> ReconnectedSupervisorExecution:
        identity = self._identity_loader(task_id, attempt_id)
        if not isinstance(identity, SupervisorLiveExecutionIdentity):
            raise SupervisorAckRecoveryError("Live execution identity loader returned an invalid record.")
        trust = self._deployment.resolve_root(identity.root_id)
        if trust is None or trust.root_id != identity.root_id:
            raise SupervisorAckRecoveryError("Running execution references an unknown trusted root.")

        adapter = self._adapter_factory()
        parent_handle = None
        root_lease = None
        try:
            parent_handle = adapter.open_directory(trust.parent_path)
            if (not adapter.handle_is_directory(parent_handle)
                    or adapter.handle_is_reparse_point(parent_handle)
                    or adapter.handle_identity(parent_handle) != trust.parent_identity
                    or not protected_dacl_sddl_matches(
                        adapter.read_handle_dacl_sddl(parent_handle), trust.parent_dacl_sddl
                    )):
                raise SupervisorAckRecoveryError("Trusted supervision parent verification failed.")
            attestation_store = WindowsSupervisionRootAttestationStore(
                adapter, parent_handle,
                expected_parent_identity=trust.parent_identity,
                expected_parent_dacl_sddl=trust.parent_dacl_sddl,
                expected_file_dacl_sddl=trust.attestation_file_dacl_sddl,
            )
            attestation = attestation_store.load(trust.root_path.name, trust.root_path)
            root_lease = WindowsSupervisionRootProvisioner(adapter).open_existing(
                parent_handle=parent_handle,
                parent_identity=trust.parent_identity,
                root_name=trust.root_path.name,
                root_path=trust.root_path,
                attestation=attestation,
            )
            common = {
                "expected_directory_identity": attestation.identity,
                "expected_directory_dacl_sddl": attestation.directory_dacl_sddl,
                "expected_file_dacl_sddl": attestation.file_dacl_sddl,
            }
            capability = WindowsReconnectCapabilityStore(
                adapter, root_lease.directory_handle, **common,
            ).load(identity.execution_id)
            manifest = WindowsSupervisorManifestStore(
                adapter, root_lease.directory_handle, **common,
            ).load(identity.execution_id, capability=capability)
            if (
                manifest.execution_id != identity.execution_id
                or manifest.endpoint_id != identity.endpoint_id
                or manifest.supervisor_pid != identity.supervisor_pid
                or manifest.task_id != identity.task_id
                or manifest.attempt_id != identity.attempt_id
                or manifest.harness_id != identity.harness_id
            ):
                raise SupervisorAckRecoveryError("Authenticated manifest does not match the running execution.")
            process = self._inspector.inspect(identity.supervisor_pid)
            if process.creation_time_100ns * 100 != manifest.supervisor_created_at_ns:
                raise SupervisorAckRecoveryError("Supervisor PID was reused or its creation identity changed.")
            client = WindowsSupervisorExecutionClient(
                endpoint_id=identity.endpoint_id,
                execution_id=identity.execution_id,
                capability=capability,
                api_factory=self._api_factory,
            )
            status = client.status()
            if status.state not in {"running", "output_draining", "terminal"}:
                raise SupervisorAckRecoveryError(
                    "Supervisor is not in a recoverable execution state."
                )
            # A detached supervisor deliberately remains alive after child exit
            # until terminal acknowledgement. A replacement worker must be able
            # to restore that terminal endpoint, drain the finalized spool, and
            # complete task finalization/ACK without launching another harness.
            return ReconnectedSupervisorExecution(identity, client, manifest)
        finally:
            try:
                if root_lease is not None:
                    root_lease.close()
            finally:
                if parent_handle is not None:
                    parent_handle.close()
