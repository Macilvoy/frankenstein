"""Restart-time recovery for durable detached-supervisor terminal ACK intents.

This component never launches a harness or supervisor. It reopens only an
installer-trusted root, retrieves the execution-bound DPAPI capability,
authenticates the existing supervisor endpoint, and acknowledges only after
rechecking that the task and current attempt are durably terminal.
"""
from __future__ import annotations

from dataclasses import dataclass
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
            client.acknowledge_terminal()
            if not self._outbox.mark_acknowledged(item.execution_id):
                raise SupervisorAckRecoveryError("Durable ACK outbox update was not confirmed.")
        finally:
            try:
                if root_lease is not None:
                    root_lease.close()
            finally:
                if parent_handle is not None:
                    parent_handle.close()
