import pytest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from core.orchestrator.database import DatabaseRuntime, DatabaseSettings
from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_supervisor_ack_outbox import PendingSupervisorAck
from integrations.windows_supervisor_ack_recovery import (
    WindowsSupervisorPendingAckRecovery,
    WindowsSupervisorLiveReconnectProvider,
    SupervisorLiveExecutionIdentity,
)
from integrations.windows_supervisor_composition import WindowsSupervisorRootTrust
from integrations.windows_supervisor_deployment import WindowsSupervisorDeploymentConfig


class _Outbox:
    def __init__(self, item):
        self.item = item
        self.acknowledged = []

    def list_pending(self, *, limit):
        return (self.item,)

    def is_task_attempt_terminal(self, item):
        return True

    def mark_acknowledged(self, execution_id):
        self.acknowledged.append(execution_id)
        return True


class _Handle:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _Adapter:
    def __init__(self):
        self.parent = _Handle()

    def open_directory(self, _path):
        return self.parent

    def handle_is_directory(self, _handle):
        return True

    def handle_is_reparse_point(self, _handle):
        return False

    def handle_identity(self, _handle):
        return WindowsDirectoryIdentity(1, 2)

    def read_handle_dacl_sddl(self, _handle):
        return "trusted-parent-dacl"


class _RootLease:
    def __init__(self):
        self.directory_handle = _Handle()
        self.closed = False

    def close(self):
        self.closed = True


def _item():
    return PendingSupervisorAck(
        execution_id="e" * 32,
        task_id="00000000-0000-0000-0000-000000000001",
        attempt_id="00000000-0000-0000-0000-000000000002",
        harness_id="hermes",
        root_id="root-1",
        endpoint_id="a" * 32,
        supervisor_pid=1234,
        state="pending",
        created_at=datetime.now(timezone.utc),
    )


def _deployment():
    trust = WindowsSupervisorRootTrust(
        root_id="root-1",
        parent_path=Path("C:/trusted"),
        root_path=Path("C:/trusted/supervision"),
        parent_identity=WindowsDirectoryIdentity(1, 2),
        parent_dacl_sddl="trusted-parent-dacl",
        attestation_file_dacl_sddl="trusted-file-dacl",
    )
    return WindowsSupervisorDeploymentConfig(
        config_root=Path("C:/trusted"), roots=(trust,),
    )


def _database():
    return DatabaseRuntime(
        DatabaseSettings("postgresql", "public", "pg0"),
        lambda _settings, *, purpose: None,
    )


def test_restart_recovery_reopens_trusted_root_and_acknowledges_existing_supervisor(monkeypatch):
    import integrations.windows_supervisor_ack_recovery as recovery

    adapter = _Adapter()
    root_lease = _RootLease()
    calls = []

    class AttestationStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, *_args):
            return SimpleNamespace(
                identity=WindowsDirectoryIdentity(3, 4),
                directory_dacl_sddl="root-dacl",
                file_dacl_sddl="file-dacl",
            )

    class RootProvisioner:
        def __init__(self, _adapter):
            pass

        def open_existing(self, **_kwargs):
            calls.append("open_existing")
            return root_lease

    class CapabilityStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, execution_id):
            calls.append(("load_capability", execution_id))
            return b"c" * 32

    class ManifestStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, execution_id, *, capability):
            assert capability == b"c" * 32
            return SimpleNamespace(
                execution_id=execution_id,
                endpoint_id="a" * 32,
                supervisor_pid=1234,
                supervisor_created_at_ns=10_000,
                task_id="00000000-0000-0000-0000-000000000001",
                attempt_id="00000000-0000-0000-0000-000000000002",
                harness_id="hermes",
            )

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["capability"] == b"c" * 32
            assert kwargs["endpoint_id"] == "a" * 32

        def acknowledge_terminal(self):
            calls.append("remote_ack")

    monkeypatch.setattr(recovery, "protected_dacl_sddl_matches", lambda *_args: True)
    monkeypatch.setattr(recovery, "WindowsSupervisionRootAttestationStore", AttestationStore)
    monkeypatch.setattr(recovery, "WindowsSupervisionRootProvisioner", RootProvisioner)
    monkeypatch.setattr(recovery, "WindowsReconnectCapabilityStore", CapabilityStore)
    monkeypatch.setattr(recovery, "WindowsSupervisorManifestStore", ManifestStore)
    monkeypatch.setattr(recovery, "WindowsSupervisorExecutionClient", Client)

    outbox = _Outbox(_item())
    inspector = SimpleNamespace(
        inspect=lambda pid: SimpleNamespace(pid=pid, creation_time_100ns=100),
    )
    service = WindowsSupervisorPendingAckRecovery(
        database=_database(),
        deployment=_deployment(),
        adapter_factory=lambda: adapter,
        process_inspector=inspector,
        outbox=outbox,
    )

    report = service.recover_pending()

    assert report.scanned == 1
    assert report.acknowledged == ("e" * 32,)
    assert report.deferred == ()
    assert calls[0] == "open_existing"
    assert "remote_ack" in calls
    assert outbox.acknowledged == ["e" * 32]
    assert root_lease.closed is True
    assert adapter.parent.closed is True


def test_restart_recovery_leaves_ack_pending_when_supervisor_pid_was_reused(monkeypatch):
    import integrations.windows_supervisor_ack_recovery as recovery

    class AttestationStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, *_args):
            return SimpleNamespace(
                identity=WindowsDirectoryIdentity(3, 4),
                directory_dacl_sddl="root-dacl",
                file_dacl_sddl="file-dacl",
            )

    root_lease = _RootLease()

    class RootProvisioner:
        def __init__(self, _adapter):
            pass

        def open_existing(self, **_kwargs):
            return root_lease

    class CapabilityStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, _execution_id):
            return b"c" * 32

    class ManifestStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, execution_id, *, capability):
            return SimpleNamespace(
                execution_id=execution_id, endpoint_id="a" * 32,
                supervisor_pid=1234, supervisor_created_at_ns=10_000,
                task_id="00000000-0000-0000-0000-000000000001",
                attempt_id="00000000-0000-0000-0000-000000000002",
                harness_id="hermes",
            )

    monkeypatch.setattr(recovery, "protected_dacl_sddl_matches", lambda *_args: True)
    monkeypatch.setattr(recovery, "WindowsSupervisionRootAttestationStore", AttestationStore)
    monkeypatch.setattr(recovery, "WindowsSupervisionRootProvisioner", RootProvisioner)
    monkeypatch.setattr(recovery, "WindowsReconnectCapabilityStore", CapabilityStore)
    monkeypatch.setattr(recovery, "WindowsSupervisorManifestStore", ManifestStore)

    outbox = _Outbox(_item())
    service = WindowsSupervisorPendingAckRecovery(
        database=_database(),
        deployment=_deployment(),
        adapter_factory=_Adapter,
        process_inspector=SimpleNamespace(
            inspect=lambda _pid: SimpleNamespace(creation_time_100ns=101),
        ),
        outbox=outbox,
    )

    report = service.recover_pending()

    assert report.acknowledged == ()
    assert report.deferred == ("e" * 32,)
    assert outbox.acknowledged == []
    assert root_lease.closed is True



def test_live_reconnect_identity_loader_reads_native_dispatch_metadata():
    from contextlib import contextmanager

    task_id = "00000000-0000-0000-0000-000000000001"
    attempt_id = "00000000-0000-0000-0000-000000000002"
    metadata = {
        "dispatch_state": "started",
        "harness_execution_id": "e" * 32,
        "native_root_id": "root-1",
        "native_endpoint_id": "a" * 32,
        "native_process_id": "1234",
    }

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _query, _params):
            pass

        def fetchone(self):
            return ("executing", attempt_id, "running", "hermes", metadata)

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            return Cursor()

    class Database:
        settings = SimpleNamespace(schema="public")

        @contextmanager
        def connect(self, *, purpose):
            assert purpose == "supervisor.live_reconnect"
            yield Connection()

    provider = WindowsSupervisorLiveReconnectProvider(
        database=_database(), deployment=_deployment(),
    )
    provider._database = Database()

    identity = provider._load_running_identity(task_id, attempt_id)

    assert identity == SupervisorLiveExecutionIdentity(
        execution_id="e" * 32,
        task_id=task_id,
        attempt_id=attempt_id,
        harness_id="hermes",
        root_id="root-1",
        endpoint_id="a" * 32,
        supervisor_pid=1234,
    )


def test_live_reconnect_provider_authenticates_existing_running_supervisor(monkeypatch):
    import integrations.windows_supervisor_ack_recovery as recovery

    adapter = _Adapter()
    root_lease = _RootLease()
    calls = []

    class AttestationStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, *_args):
            return SimpleNamespace(
                identity=WindowsDirectoryIdentity(3, 4),
                directory_dacl_sddl="root-dacl",
                file_dacl_sddl="file-dacl",
            )

    class RootProvisioner:
        def __init__(self, _adapter):
            pass

        def open_existing(self, **_kwargs):
            calls.append("open_existing")
            return root_lease

    class CapabilityStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, execution_id):
            assert execution_id == "e" * 32
            calls.append("load_capability")
            return b"c" * 32

    class ManifestStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, execution_id, *, capability):
            assert capability == b"c" * 32
            return SimpleNamespace(
                execution_id=execution_id, endpoint_id="a" * 32,
                supervisor_pid=1234, supervisor_created_at_ns=10_000,
                task_id="00000000-0000-0000-0000-000000000001",
                attempt_id="00000000-0000-0000-0000-000000000002",
                harness_id="hermes",
            )

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["capability"] == b"c" * 32
            self.endpoint_id = kwargs["endpoint_id"]

        def status(self):
            calls.append("status")
            return SimpleNamespace(state="running")

    monkeypatch.setattr(recovery, "protected_dacl_sddl_matches", lambda *_args: True)
    monkeypatch.setattr(recovery, "WindowsSupervisionRootAttestationStore", AttestationStore)
    monkeypatch.setattr(recovery, "WindowsSupervisionRootProvisioner", RootProvisioner)
    monkeypatch.setattr(recovery, "WindowsReconnectCapabilityStore", CapabilityStore)
    monkeypatch.setattr(recovery, "WindowsSupervisorManifestStore", ManifestStore)
    monkeypatch.setattr(recovery, "WindowsSupervisorExecutionClient", Client)

    identity = SupervisorLiveExecutionIdentity(
        execution_id="e" * 32,
        task_id="00000000-0000-0000-0000-000000000001",
        attempt_id="00000000-0000-0000-0000-000000000002",
        harness_id="hermes", root_id="root-1", endpoint_id="a" * 32,
        supervisor_pid=1234,
    )
    provider = WindowsSupervisorLiveReconnectProvider(
        database=_database(), deployment=_deployment(),
        adapter_factory=lambda: adapter,
        process_inspector=SimpleNamespace(
            inspect=lambda pid: SimpleNamespace(pid=pid, creation_time_100ns=100),
        ),
        identity_loader=lambda task_id, attempt_id: identity,
    )

    recovered = provider.reconnect(task_id=identity.task_id, attempt_id=identity.attempt_id)

    assert recovered.identity == identity
    assert recovered.client.endpoint_id == identity.endpoint_id
    assert recovered.manifest.execution_id == identity.execution_id
    assert calls == ["open_existing", "load_capability", "status"]
    assert root_lease.closed is True
    assert adapter.parent.closed is True


def test_live_reconnect_provider_accepts_terminal_supervisor_for_output_drain(monkeypatch):
    import integrations.windows_supervisor_ack_recovery as recovery

    class AttestationStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, *_args):
            return SimpleNamespace(
                identity=WindowsDirectoryIdentity(3, 4),
                directory_dacl_sddl="root-dacl",
                file_dacl_sddl="file-dacl",
            )

    class RootProvisioner:
        def __init__(self, _adapter):
            pass

        def open_existing(self, **_kwargs):
            return _RootLease()

    class CapabilityStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, _execution_id):
            return b"c" * 32

    class ManifestStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, execution_id, *, capability):
            return SimpleNamespace(
                execution_id=execution_id, endpoint_id="a" * 32,
                supervisor_pid=1234, supervisor_created_at_ns=10_000,
                task_id="00000000-0000-0000-0000-000000000001",
                attempt_id="00000000-0000-0000-0000-000000000002",
                harness_id="hermes",
            )

    class Client:
        def __init__(self, **_kwargs):
            pass

        def status(self):
            return SimpleNamespace(state="terminal")

    monkeypatch.setattr(recovery, "protected_dacl_sddl_matches", lambda *_args: True)
    monkeypatch.setattr(recovery, "WindowsSupervisionRootAttestationStore", AttestationStore)
    monkeypatch.setattr(recovery, "WindowsSupervisionRootProvisioner", RootProvisioner)
    monkeypatch.setattr(recovery, "WindowsReconnectCapabilityStore", CapabilityStore)
    monkeypatch.setattr(recovery, "WindowsSupervisorManifestStore", ManifestStore)
    monkeypatch.setattr(recovery, "WindowsSupervisorExecutionClient", Client)

    identity = SupervisorLiveExecutionIdentity(
        execution_id="e" * 32,
        task_id="00000000-0000-0000-0000-000000000001",
        attempt_id="00000000-0000-0000-0000-000000000002",
        harness_id="hermes", root_id="root-1", endpoint_id="a" * 32,
        supervisor_pid=1234,
    )
    provider = WindowsSupervisorLiveReconnectProvider(
        database=_database(), deployment=_deployment(), adapter_factory=_Adapter,
        process_inspector=SimpleNamespace(
            inspect=lambda pid: SimpleNamespace(pid=pid, creation_time_100ns=100),
        ),
        identity_loader=lambda _task, _attempt: identity,
    )

    recovered = provider.reconnect(
        task_id=identity.task_id, attempt_id=identity.attempt_id,
    )

    assert recovered.identity == identity
    assert recovered.client is not None
    assert recovered.manifest.execution_id == identity.execution_id


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("execution_id", "f" * 32),
        ("endpoint_id", "b" * 32),
        ("supervisor_pid", 4321),
        ("task_id", "00000000-0000-0000-0000-000000000003"),
        ("attempt_id", "00000000-0000-0000-0000-000000000004"),
        ("harness_id", "omp"),
    ),
)
def test_live_reconnect_rejects_manifest_identity_mismatch(monkeypatch, field, value):
    import integrations.windows_supervisor_ack_recovery as recovery

    class AttestationStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, *_args):
            return SimpleNamespace(
                identity=WindowsDirectoryIdentity(3, 4),
                directory_dacl_sddl="root-dacl",
                file_dacl_sddl="file-dacl",
            )

    class RootProvisioner:
        def __init__(self, _adapter):
            pass

        def open_existing(self, **_kwargs):
            return _RootLease()

    class CapabilityStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, _execution_id):
            return b"c" * 32

    class ManifestStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, execution_id, *, capability):
            manifest = {
                "execution_id": execution_id,
                "endpoint_id": "a" * 32,
                "supervisor_pid": 1234,
                "supervisor_created_at_ns": 10_000,
                "task_id": "00000000-0000-0000-0000-000000000001",
                "attempt_id": "00000000-0000-0000-0000-000000000002",
                "harness_id": "hermes",
            }
            manifest[field] = value
            return SimpleNamespace(**manifest)

    monkeypatch.setattr(recovery, "protected_dacl_sddl_matches", lambda *_args: True)
    monkeypatch.setattr(recovery, "WindowsSupervisionRootAttestationStore", AttestationStore)
    monkeypatch.setattr(recovery, "WindowsSupervisionRootProvisioner", RootProvisioner)
    monkeypatch.setattr(recovery, "WindowsReconnectCapabilityStore", CapabilityStore)
    monkeypatch.setattr(recovery, "WindowsSupervisorManifestStore", ManifestStore)
    monkeypatch.setattr(
        recovery,
        "WindowsSupervisorExecutionClient",
        lambda **_kwargs: pytest.fail("IPC client must not be created for a mismatched manifest."),
    )

    identity = SupervisorLiveExecutionIdentity(
        execution_id="e" * 32,
        task_id="00000000-0000-0000-0000-000000000001",
        attempt_id="00000000-0000-0000-0000-000000000002",
        harness_id="hermes",
        root_id="root-1",
        endpoint_id="a" * 32,
        supervisor_pid=1234,
    )
    provider = WindowsSupervisorLiveReconnectProvider(
        database=_database(),
        deployment=_deployment(),
        adapter_factory=_Adapter,
        process_inspector=SimpleNamespace(
            inspect=lambda _pid: pytest.fail("Process inspection must follow manifest binding.")
        ),
        identity_loader=lambda _task, _attempt: identity,
    )

    with pytest.raises(
        recovery.SupervisorAckRecoveryError,
        match="Authenticated manifest does not match",
    ):
        provider.reconnect(task_id=identity.task_id, attempt_id=identity.attempt_id)


def test_live_reconnect_rejects_supervisor_pid_reuse_before_creating_client(monkeypatch):
    import integrations.windows_supervisor_ack_recovery as recovery

    class AttestationStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, *_args):
            return SimpleNamespace(
                identity=WindowsDirectoryIdentity(3, 4),
                directory_dacl_sddl="root-dacl",
                file_dacl_sddl="file-dacl",
            )

    class RootProvisioner:
        def __init__(self, _adapter):
            pass

        def open_existing(self, **_kwargs):
            return _RootLease()

    class CapabilityStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, _execution_id):
            return b"c" * 32

    class ManifestStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self, execution_id, *, capability):
            return SimpleNamespace(
                execution_id=execution_id,
                endpoint_id="a" * 32,
                supervisor_pid=1234,
                supervisor_created_at_ns=10_000,
                task_id="00000000-0000-0000-0000-000000000001",
                attempt_id="00000000-0000-0000-0000-000000000002",
                harness_id="hermes",
            )

    monkeypatch.setattr(recovery, "protected_dacl_sddl_matches", lambda *_args: True)
    monkeypatch.setattr(recovery, "WindowsSupervisionRootAttestationStore", AttestationStore)
    monkeypatch.setattr(recovery, "WindowsSupervisionRootProvisioner", RootProvisioner)
    monkeypatch.setattr(recovery, "WindowsReconnectCapabilityStore", CapabilityStore)
    monkeypatch.setattr(recovery, "WindowsSupervisorManifestStore", ManifestStore)
    monkeypatch.setattr(
        recovery,
        "WindowsSupervisorExecutionClient",
        lambda **_kwargs: pytest.fail("IPC client must not be created for a reused PID."),
    )

    identity = SupervisorLiveExecutionIdentity(
        execution_id="e" * 32,
        task_id="00000000-0000-0000-0000-000000000001",
        attempt_id="00000000-0000-0000-0000-000000000002",
        harness_id="hermes",
        root_id="root-1",
        endpoint_id="a" * 32,
        supervisor_pid=1234,
    )
    provider = WindowsSupervisorLiveReconnectProvider(
        database=_database(),
        deployment=_deployment(),
        adapter_factory=_Adapter,
        process_inspector=SimpleNamespace(
            inspect=lambda pid: SimpleNamespace(pid=pid, creation_time_100ns=101),
        ),
        identity_loader=lambda _task, _attempt: identity,
    )

    with pytest.raises(recovery.SupervisorAckRecoveryError, match="PID was reused"):
        provider.reconnect(task_id=identity.task_id, attempt_id=identity.attempt_id)
