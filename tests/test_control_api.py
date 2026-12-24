from __future__ import annotations

from datetime import datetime, timezone, tzinfo
from pathlib import Path, PurePosixPath, PureWindowsPath
from dataclasses import replace
from contextlib import contextmanager
from threading import Event, Lock, Thread
from types import SimpleNamespace

import pytest

from core.control.api import ControlApi
from core.environment.services import ServiceInspection, ServiceOperationResult
from core.control.store import ControlOperationConflict, ControlOperationNotFound, PostgresControlStore
from core.control.recovery import ControlOperationReconciler, ControlOperationResolution
from core.control.contracts import (
    ControlCommand,
    ControlError,
    ControlEvent,
    ControlOperation,
    ControlResult,
)


def _command(name: str, payload=None, *, actor="operator", confirmed=True) -> ControlCommand:
    return ControlCommand(
        command_id="command-1",
        name=name,
        actor=actor,
        payload=payload or {},
        confirmed=confirmed,
    )


def test_control_command_validates_and_snapshots_nested_mappings_in_one_pass():
    from collections.abc import Mapping

    class ChangingMapping(Mapping):
        def __init__(self):
            self.reads = 0

        def __iter__(self):
            return iter(("value",))

        def __len__(self):
            return 1

        def __getitem__(self, key):
            if key != "value":
                raise KeyError(key)
            return "safe"

        def items(self):
            self.reads += 1
            value = object() if self.reads == 1 else "safe"
            return (("value", value),)

    nested = ChangingMapping()
    with pytest.raises(TypeError, match="non-JSON"):
        _command("environment.inspect", {"nested": nested})
    assert nested.reads == 1


def test_control_command_freezes_and_validates_json_payload() -> None:
    payload = {"integrations": ["hindsight"]}
    command = _command("environment.plan_installation", payload)

    payload["integrations"].append("unexpected")

    assert command.payload["integrations"] == ("hindsight",)
    with pytest.raises(TypeError, match="non-JSON"):
        _command("environment.inspect", {"path": object()})


def test_control_operation_can_be_reconstructed_from_its_immutable_snapshot():
    original = ControlOperation(
        operation_id="op-snapshot-roundtrip",
        operation_type="integrations.install",
        state="running",
        submitted_at=datetime.now(timezone.utc),
        request_context={"integrations": ["hermes", "omp"]},
    )

    reconstructed = ControlOperation(
        operation_id=original.operation_id,
        operation_type=original.operation_type,
        state=original.state,
        submitted_at=original.submitted_at,
        progress_percent=original.progress_percent,
        result=original.result,
        error=original.error,
        version=original.version,
        request_context=original.request_context,
    )

    assert reconstructed.request_context["integrations"] == ("hermes", "omp")


def test_control_contracts_validate_event_sequence_and_operation_failure() -> None:
    now = datetime.now(timezone.utc)

    with pytest.raises(ValueError, match="positive integer"):
        ControlEvent("event-1", 0, "service.ready", now)

    with pytest.raises(ValueError, match="require a structured error"):
        ControlOperation("operation-1", "dependency.install", "failed", now)

    result = ControlResult(
        "command-1", False,
        error=ControlError("operation_failed", "Operation failed."),
    )
    assert result.success is False
    assert result.error.code == "operation_failed"


def test_control_api_dispatches_environment_inspection_without_domain_logic() -> None:
    from core.environment.manager import EnvironmentDiagnosticSnapshot

    snapshot = EnvironmentDiagnosticSnapshot(
        dependencies=(), integrations=(), services=(), closed=False,
    )

    class Application:
        def inspect_environment(self):
            return snapshot

    result = ControlApi(Application()).dispatch(_command("environment.inspect"))

    assert result.success is True
    assert result.data["closed"] is False
    assert result.data["dependencies"] == ()


def test_control_api_requires_authorization_for_mutating_commands() -> None:
    calls = []

    class Application:
        def start_managed_service(self, identifier):
            calls.append(identifier)
            return SimpleNamespace(success=True), SimpleNamespace(state="ready")

    result = ControlApi(Application()).dispatch(
        _command("services.start", {"identifier": "postgresql"})
    )

    assert result.success is False
    assert result.error.code == "forbidden"
    assert calls == []


def test_control_api_authorizes_and_delegates_service_start() -> None:
    calls = []

    class Application:
        def start_managed_service(self, identifier):
            calls.append(identifier)
            return (
                ServiceOperationResult(identifier, True, "ready"),
                ServiceInspection(identifier, "ready", healthy=True),
            )

    result = ControlApi(
        Application(),
        authorizer=lambda command: command.actor == "operator",
    ).dispatch(_command("services.start", {"identifier": "postgresql"}))

    assert result.success is True
    assert calls == ["postgresql"]
    assert result.data["service"]["healthy"] is True


def test_control_api_rejects_extra_fields_and_sanitizes_internal_errors() -> None:
    class Application:
        def inspect_managed_service(self, identifier):
            raise OSError("C:/private/secret.json")

    api = ControlApi(Application())
    invalid = api.dispatch(_command(
        "services.inspect",
        {"identifier": "postgresql", "include_secrets": True},
    ))
    failed = api.dispatch(_command(
        "services.inspect",
        {"identifier": "postgresql"},
    ))

    assert invalid.success is False
    assert invalid.error.code == "invalid_request"
    assert failed.success is False
    assert failed.error.code == "internal_error"
    assert "secret" not in failed.error.message


def test_control_api_propagates_domain_operation_failure_without_leaking_diagnostic() -> None:
    class Application:
        def start_managed_service(self, identifier):
            return (
                ServiceOperationResult(identifier, False, "failed", "C:/private/secret.txt"),
                ServiceInspection(identifier, "failed", healthy=False),
            )

    result = ControlApi(
        Application(), authorizer=lambda command: True,
    ).dispatch(_command("services.start", {"identifier": "postgresql"}))

    assert result.success is False
    assert result.error.code == "operation_failed"
    assert result.data["operation"]["success"] is False
    assert "secret" not in result.error.message
    assert "secret" not in result.data["operation"]["diagnostic"]


def test_control_api_rejects_duplicate_integration_selectors() -> None:
    result = ControlApi(SimpleNamespace()).dispatch(_command(
        "environment.plan_installation",
        {"integrations": ["hindsight", "Hindsight"]},
    ))

    assert result.success is False
    assert result.error.code == "invalid_request"


def test_control_api_redacts_path_objects_even_outside_known_path_fields() -> None:
    result = ControlApi._plain({
        "log_file": Path("C:/Users/operator/private/runtime.log"),
        "nested": [
            Path("C:/Users/operator/private/config.json"),
            PurePosixPath("/home/operator/private/state.json"),
            PureWindowsPath("C:/Users/operator/private/secrets.json"),
        ],
    })

    assert result == {
        "log_file": "[redacted]",
        "nested": ["[redacted]", "[redacted]", "[redacted]"],
    }


def test_control_api_redacts_local_dependency_paths() -> None:
    from core.environment.manager import EnvironmentDiagnosticSnapshot
    from core.environment.models import DependencyInspection

    snapshot = EnvironmentDiagnosticSnapshot(
        dependencies=(DependencyInspection(
            "dep", "ready", "C:/Users/operator/AppData/Local/Frankenstein/runtime",
            "C:/Users/operator/AppData/Local/Frankenstein/runtime/python.exe",
        ),),
        integrations=(), services=(), closed=False,
    )

    class Application:
        def inspect_environment(self):
            return snapshot

    result = ControlApi(Application()).dispatch(_command("environment.inspect"))

    assert result.success is True
    dependency = result.data["dependencies"][0]
    assert dependency["environment_path"] == "[redacted]"
    assert dependency["interpreter_path"] == "[redacted]"
    assert "C:/Users" not in str(result.data)


def test_control_api_exposes_authorized_operation_snapshot_and_event_replay() -> None:
    from datetime import datetime, timezone
    from core.control.contracts import ControlEvent, ControlOperation

    class Store(PostgresControlStore):
        def get_operation(self, operation_id):
            return ControlOperation(
                operation_id, "integrations.install", "running",
                datetime.now(timezone.utc), progress_percent=30,
            )

        def list_events(self, operation_id, *, after_sequence=0, limit=100):
            return (ControlEvent(
                "event-2", 2, "operation.progress",
                datetime.now(timezone.utc), {"progress_percent": 30},
            ),)

    api = ControlApi(
        SimpleNamespace(),
        authorizer=lambda command: command.actor == "operator",
        operation_store=Store.__new__(Store),
    )
    snapshot = api.dispatch(_command(
        "operations.get", {"operation_id": "operation-1"},
    ))
    replay = api.dispatch(_command(
        "operations.events",
        {"operation_id": "operation-1", "after_sequence": 1, "limit": 10},
    ))

    assert snapshot.success is True
    assert snapshot.data["operation"]["state"] == "running"
    assert snapshot.data["operation"]["submitted_at"].endswith("+00:00")
    assert replay.success is True
    assert replay.data["events"][0]["sequence"] == 2
    assert replay.data["events"][0]["occurred_at"].endswith("+00:00")


def test_control_api_requires_authorization_for_operation_recovery_queries() -> None:
    class Store(PostgresControlStore):
        def get_operation(self, operation_id):
            raise ControlOperationNotFound("not found")

    api = ControlApi(SimpleNamespace(), operation_store=Store.__new__(Store))
    result = api.dispatch(_command(
        "operations.get", {"operation_id": "operation-1"},
    ))

    assert result.success is False
    assert result.error.code == "forbidden"


def test_control_operation_contract_rejects_errors_outside_failed_state() -> None:
    from datetime import datetime, timezone
    from core.control.contracts import ControlOperation

    with pytest.raises(ValueError, match="Only failed operations"):
        ControlOperation(
            "operation-1", "environment.install", "running",
            datetime.now(timezone.utc),
            error=ControlError("operation_failed", "Operation failed."),
        )


def test_control_operation_contract_validates_version() -> None:
    with pytest.raises(ValueError, match="version must be a positive integer"):
        ControlOperation(
            "operation-2", "environment.install", "queued",
            datetime.now(timezone.utc), version=0,
        )


class MemoryControlStore(PostgresControlStore):
    def __init__(self):
        self.operations = {}
        self._reconcile_locks = {}

    @contextmanager
    def operation_exclusive_lock(self, operation_id):
        lock = self._reconcile_locks.setdefault(operation_id, Lock())
        if not lock.acquire(blocking=False):
            raise ControlOperationConflict("already executing or reconciling")
        try:
            yield
        finally:
            lock.release()

    def get_operation(self, operation_id):
        if operation_id not in self.operations:
            raise ControlOperationNotFound("missing")
        return self.operations[operation_id]

    def list_operations(self, *, state=None, limit=100):
        values = list(self.operations.values())
        if state is not None:
            values = [item for item in values if item.state == state]
        return tuple(values[:limit])

    def reconnect_operation(self, operation_id, *, after_sequence=0, limit=100):
        return (
            self.get_operation(operation_id),
            self.list_events(operation_id, after_sequence=after_sequence, limit=limit + 1),
        )

    def cancel_queued_operation(self, operation_id):
        with self.operation_exclusive_lock(operation_id):
            current = self.get_operation(operation_id)
            if current.state != "queued":
                raise ControlOperationConflict("Only queued operations can be cancelled")
            return self.transition_operation(
                operation_id, target_state="cancelled", event_id="evt-cancelled",
                expected_version=current.version,
                event_payload={"cancellation": "operator_requested"},
            )

    def create_operation(self, operation, *, event_id):
        if operation.operation_id in self.operations:
            raise ControlOperationConflict("duplicate")
        self.operations[operation.operation_id] = operation
        return operation

    def create_running_operation(self, operation, *, queued_event_id, running_event_id):
        if operation.operation_id in self.operations:
            raise ControlOperationConflict("duplicate")
        running = replace(operation, state="running", version=2)
        self.operations[operation.operation_id] = running
        return running

    def transition_operation(
        self, operation_id, *, target_state, event_id, progress_percent=None,
        result=None, error=None, expected_version=None, event_payload=None,
    ):
        current = self.get_operation(operation_id)
        if expected_version is not None and current.version != expected_version:
            raise ControlOperationConflict("version changed")
        progress = 100.0 if target_state == "succeeded" else (
            current.progress_percent if progress_percent is None else progress_percent
        )
        updated = replace(
            current, state=target_state, progress_percent=progress,
            result=result or {}, error=error, version=current.version + 1,
        )
        self.operations[operation_id] = updated
        return updated


def test_control_api_tracked_dispatch_persists_success_and_prevents_duplicate_execution() -> None:
    calls = []

    class Application:
        def start_managed_service(self, identifier):
            calls.append(identifier)
            return (
                ServiceOperationResult(identifier, True, "ready"),
                ServiceInspection(identifier, "ready", healthy=True),
            )

    store = MemoryControlStore()
    api = ControlApi(
        Application(), authorizer=lambda command: command.actor == "operator",
        operation_store=store,
    )
    command = _command("services.start", {"identifier": "postgresql"})

    result = api.dispatch_tracked(command, operation_id="op-tracked-1")
    duplicate = api.dispatch_tracked(command, operation_id="op-tracked-1")

    assert result.success is True
    assert result.data["operation"]["state"] == "succeeded"
    assert result.data["operation"]["version"] == 3
    assert result.data["operation"]["request_context"] == {"identifier": "postgresql"}
    assert store.get_operation("op-tracked-1").request_context == {"identifier": "postgresql"}
    assert duplicate.success is False
    assert duplicate.error.code == "operation_conflict"
    assert calls == ["postgresql"]


def test_control_api_tracked_dispatch_persists_domain_failure() -> None:
    class Application:
        def start_managed_service(self, identifier):
            return (
                ServiceOperationResult(identifier, False, "failed"),
                ServiceInspection(identifier, "failed", healthy=False),
            )

    store = MemoryControlStore()
    api = ControlApi(
        Application(), authorizer=lambda command: True, operation_store=store,
    )
    result = api.dispatch_tracked(
        _command("services.start", {"identifier": "postgresql"}),
        operation_id="op-tracked-2",
    )

    assert result.success is False
    assert result.error.code == "operation_failed"
    assert result.data["operation"]["state"] == "failed"
    assert store.get_operation("op-tracked-2").error.code == "operation_failed"


def test_control_api_tracked_integration_context_excludes_local_paths_and_flags():
    class Application:
        def ensure_integrations(self, *args, **kwargs):
            return ()

    store = MemoryControlStore()
    api = ControlApi(Application(), authorizer=lambda command: True, operation_store=store)
    result = api.dispatch_tracked(
        _command("integrations.install", {
            "integrations": ["hindsight"], "offline": True,
            "wheelhouse": "C:/private/wheelhouse",
        }),
        operation_id="op-install-context",
    )
    assert result.success is True
    assert store.get_operation("op-install-context").request_context == {
        "integrations": ("hindsight",),
    }
    assert "wheelhouse" not in str(store.get_operation("op-install-context").request_context)


def test_control_api_tracked_dispatch_fails_closed_before_creating_operation() -> None:
    store = MemoryControlStore()
    api = ControlApi(SimpleNamespace(), operation_store=store)
    result = api.dispatch_tracked(
        _command("services.stop", {"identifier": "postgresql"}),
        operation_id="op-tracked-3",
    )

    assert result.success is False
    assert result.error.code == "forbidden"
    assert store.operations == {}


def test_control_api_lists_durable_operations_only_after_authorization() -> None:
    store = MemoryControlStore()
    store.create_operation(
        ControlOperation(
            "op-listed", "services.start", "queued",
            datetime.now(timezone.utc),
        ),
        event_id="event-listed",
    )
    api = ControlApi(
        SimpleNamespace(), authorizer=lambda command: command.actor == "operator",
        operation_store=store,
    )

    result = api.dispatch(_command(
        "operations.list", {"state": "queued", "limit": 5},
    ))

    assert result.success is True
    assert result.data["operations"][0]["operation_id"] == "op-listed"
    assert result.data["operations"][0]["submitted_at"].endswith("+00:00")


def test_control_api_reconciles_running_operation_only_through_authorized_resolver() -> None:
    store = MemoryControlStore()
    store.create_operation(
        ControlOperation(
            "op-reconcile", "services.start", "queued",
            datetime.now(timezone.utc),
        ),
        event_id="event-queued",
    )
    store.transition_operation(
        "op-reconcile", target_state="running", event_id="event-running",
        expected_version=1,
    )
    resolver_calls = []
    reconciler = ControlOperationReconciler(
        store,
        outcome_resolver=lambda operation: resolver_calls.append(operation.operation_id)
        or ControlOperationResolution(
            state="succeeded",
            evidence_reference="service-inspection:postgresql:healthy",
            result={"service_state": "running"},
        ),
    )
    api = ControlApi(
        SimpleNamespace(),
        authorizer=lambda command: command.actor == "operator",
        operation_store=store,
        operation_reconciler=reconciler,
    )

    denied = api.dispatch(_command(
        "operations.reconcile", {"operation_id": "op-reconcile"}, actor="intruder",
    ))
    result = api.dispatch(_command(
        "operations.reconcile", {"operation_id": "op-reconcile"},
    ))

    assert denied.success is False
    assert denied.error.code == "forbidden"
    assert result.success is True
    assert result.data["operation"]["state"] == "succeeded"
    assert resolver_calls == ["op-reconcile"]


def test_control_api_does_not_reconcile_without_explicit_resolver() -> None:
    store = MemoryControlStore()
    api = ControlApi(
        SimpleNamespace(), authorizer=lambda command: True, operation_store=store,
    )

    result = api.dispatch(_command(
        "operations.reconcile", {"operation_id": "op-unknown"},
    ))

    assert result.success is False
    assert result.error.code == "operation_failed"


def test_tracked_request_context_rejects_path_like_service_and_integration_selectors():
    store = MemoryControlStore()
    api = ControlApi(SimpleNamespace(), authorizer=lambda command: True, operation_store=store)
    service = api.dispatch_tracked(
        _command("services.start", {"identifier": "C:/private/service"}),
        operation_id="op-invalid-service-selector",
    )
    integration = api.dispatch_tracked(
        _command("integrations.install", {"integrations": ["../private"]}),
        operation_id="op-invalid-integration-selector",
    )
    empty_integration_set = api.dispatch_tracked(
        _command("integrations.install", {"integrations": []}),
        operation_id="op-empty-integration-set",
    )
    assert service.success is False and service.error.code == "invalid_request"
    assert integration.success is False and integration.error.code == "invalid_request"
    assert empty_integration_set.success is False
    assert empty_integration_set.error.code == "invalid_request"
    assert store.operations == {}


def test_control_operation_freezes_and_validates_request_context():
    context = {"identifier": "postgresql", "options": ["safe"]}
    operation = ControlOperation(
        "op-context", "services.start", "queued", datetime.now(timezone.utc),
        request_context=context,
    )
    context["options"].append("mutated")
    assert operation.request_context["options"] == ("safe",)
    with pytest.raises(ValueError, match="non-finite"):
        ControlOperation(
            "op-context-invalid", "services.start", "queued",
            datetime.now(timezone.utc), request_context={"value": float("nan")},
        )


def test_control_api_reconnect_returns_snapshot_and_events_after_client_cursor():
    from core.control.contracts import ControlEvent

    class ReconnectStore(MemoryControlStore):
        def list_events(self, operation_id, *, after_sequence=0, limit=100):
            return tuple(
                event for event in (
                    ControlEvent("evt-1", 1, "operation.queued", datetime.now(timezone.utc), {}),
                    ControlEvent("evt-2", 2, "operation.running", datetime.now(timezone.utc), {}),
                    ControlEvent("evt-3", 3, "operation.progress", datetime.now(timezone.utc), {"progress_percent": 40}),
                    ControlEvent("evt-4", 4, "operation.progress", datetime.now(timezone.utc), {"progress_percent": 60}),
                )
                if event.sequence > after_sequence
            )[:limit]

    store = ReconnectStore()
    store.create_operation(
        ControlOperation(
            "op-reconnect", "services.start", "running",
            datetime.now(timezone.utc), progress_percent=40,
        ),
        event_id="evt-created",
    )
    api = ControlApi(
        SimpleNamespace(), authorizer=lambda command: command.actor == "operator",
        operation_store=store,
    )
    result = api.dispatch(_command(
        "operations.reconnect",
        {"operation_id": "op-reconnect", "after_sequence": 1, "limit": 2},
    ))
    assert result.success is True
    assert result.data["operation"]["state"] == "running"
    assert [event["sequence"] for event in result.data["events"]] == [2, 3]
    assert result.data["next_sequence"] == 3
    assert result.data["has_more"] is True

    final_page = api.dispatch(_command(
        "operations.reconnect",
        {"operation_id": "op-reconnect", "after_sequence": 3, "limit": 2},
    ))
    assert [event["sequence"] for event in final_page.data["events"]] == [4]
    assert final_page.data["next_sequence"] == 4
    assert final_page.data["has_more"] is False

    exactly_full_final_page = api.dispatch(_command(
        "operations.reconnect",
        {"operation_id": "op-reconnect", "after_sequence": 2, "limit": 2},
    ))
    assert [event["sequence"] for event in exactly_full_final_page.data["events"]] == [3, 4]
    assert exactly_full_final_page.data["next_sequence"] == 4
    assert exactly_full_final_page.data["has_more"] is False


def test_control_api_reconnect_requires_authorization_and_valid_cursor():
    store = MemoryControlStore()
    api = ControlApi(
        SimpleNamespace(), authorizer=lambda command: command.actor == "operator",
        operation_store=store,
    )
    denied = api.dispatch(_command(
        "operations.reconnect", {"operation_id": "op-reconnect"},
        actor="intruder",
    ))
    invalid = api.dispatch(_command(
        "operations.reconnect",
        {"operation_id": "op-reconnect", "after_sequence": -1},
    ))
    assert denied.success is False and denied.error.code == "forbidden"
    assert invalid.success is False and invalid.error.code == "invalid_request"


def test_tracked_execution_excludes_concurrent_reconciliation_until_command_finishes():
    entered = Event()
    release = Event()
    store = MemoryControlStore()

    class Application:
        def start_managed_service(self, identifier):
            entered.set()
            assert release.wait(timeout=5)
            return (
                ServiceOperationResult(identifier, True, "ready"),
                ServiceInspection(identifier, "ready", healthy=True),
            )

    api = ControlApi(
        Application(), authorizer=lambda command: True, operation_store=store,
    )
    reconciler = ControlOperationReconciler(
        store,
        outcome_resolver=lambda operation: ControlOperationResolution(
            state="succeeded",
            evidence_reference="service-inspection:postgresql:healthy",
            result={"healthy": True},
        ),
    )
    results = []
    worker = Thread(target=lambda: results.append(api.dispatch_tracked(
        _command("services.start", {"identifier": "postgresql"}),
        operation_id="op-exclusive",
    )))
    worker.start()
    assert entered.wait(timeout=5)
    duplicate = api.dispatch_tracked(
        _command("services.start", {"identifier": "postgresql"}),
        operation_id="op-exclusive",
    )
    assert duplicate.success is False
    assert duplicate.error.code == "operation_conflict"
    with pytest.raises(ControlOperationConflict, match="already executing or reconciling"):
        reconciler.reconcile("op-exclusive")
    release.set()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert results[0].success is True
    assert store.get_operation("op-exclusive").state == "succeeded"


def test_tracked_dispatch_terminal_write_failure_leaves_recoverable_running_operation():
    class TerminalWriteFailureStore(MemoryControlStore):
        def __init__(self):
            super().__init__()
            self.fail_terminal_once = True

        def transition_operation(self, operation_id, **kwargs):
            if kwargs.get("target_state") in {"succeeded", "failed"} and self.fail_terminal_once:
                self.fail_terminal_once = False
                raise RuntimeError("simulated process loss before terminal persistence")
            return super().transition_operation(operation_id, **kwargs)

    side_effects = []

    class Application:
        def start_managed_service(self, identifier):
            side_effects.append(identifier)
            return (
                ServiceOperationResult(identifier, True, "ready"),
                ServiceInspection(identifier, "ready", healthy=True),
            )

    store = TerminalWriteFailureStore()
    api = ControlApi(
        Application(), authorizer=lambda command: True, operation_store=store,
    )
    dispatched = api.dispatch_tracked(
        _command("services.start", {"identifier": "postgresql"}),
        operation_id="op-crash-window",
    )
    assert dispatched.success is False
    assert store.get_operation("op-crash-window").state == "running"
    assert side_effects == ["postgresql"]

    reconciler = ControlOperationReconciler(
        store,
        outcome_resolver=lambda operation: ControlOperationResolution(
            state="succeeded",
            evidence_reference="service-inspection:postgresql:healthy",
            result={"identifier": "postgresql", "healthy": True},
        ),
    )
    recovered = reconciler.reconcile("op-crash-window")
    assert recovered.state == "succeeded"
    assert recovered.version == 3
    assert side_effects == ["postgresql"]


def test_tracked_dispatch_does_not_start_side_effect_when_running_record_cannot_commit():
    class CreationFailureStore(MemoryControlStore):
        def create_running_operation(self, operation, *, queued_event_id, running_event_id):
            raise RuntimeError("simulated database failure before dispatch")

    side_effects = []

    class Application:
        def start_managed_service(self, identifier):
            side_effects.append(identifier)
            return (
                ServiceOperationResult(identifier, True, "ready"),
                ServiceInspection(identifier, "ready", healthy=True),
            )

    api = ControlApi(
        Application(), authorizer=lambda command: True,
        operation_store=CreationFailureStore(),
    )
    result = api.dispatch_tracked(
        _command("services.start", {"identifier": "postgresql"}),
        operation_id="op-no-record-no-side-effect",
    )
    assert result.success is False
    assert result.error.code == "operation_failed"
    assert side_effects == []


def test_control_api_cancels_queued_operation_only_after_authorization():
    store = MemoryControlStore()
    store.create_operation(
        ControlOperation(
            "op-cancel-queued", "services.start", "queued", datetime.now(timezone.utc),
        ),
        event_id="event-queued",
    )
    api = ControlApi(
        SimpleNamespace(), authorizer=lambda command: command.actor == "operator",
        operation_store=store,
    )

    denied = api.dispatch(_command(
        "operations.cancel", {"operation_id": "op-cancel-queued"}, actor="intruder",
    ))
    cancelled = api.dispatch(_command(
        "operations.cancel", {"operation_id": "op-cancel-queued"},
    ))

    assert denied.success is False and denied.error.code == "forbidden"
    assert cancelled.success is True
    assert cancelled.data["operation"]["state"] == "cancelled"


def test_control_api_does_not_claim_to_cancel_running_operation():
    store = MemoryControlStore()
    store.create_operation(
        ControlOperation(
            "op-cancel-running", "services.start", "running", datetime.now(timezone.utc),
            version=2,
        ),
        event_id="event-running",
    )
    api = ControlApi(SimpleNamespace(), authorizer=lambda command: True, operation_store=store)

    result = api.dispatch(_command(
        "operations.cancel", {"operation_id": "op-cancel-running"},
    ))

    assert result.success is False
    assert result.error.code == "operation_conflict"
    assert store.get_operation("op-cancel-running").state == "running"


def test_control_api_event_replay_reports_unknown_operation_as_not_found():
    store = MemoryControlStore()
    api = ControlApi(
        SimpleNamespace(), authorizer=lambda command: True, operation_store=store,
    )
    result = api.dispatch(_command(
        "operations.events",
        {"operation_id": "op-does-not-exist", "after_sequence": 0, "limit": 10},
    ))
    assert result.success is False
    assert result.error.code == "not_found"


def test_tracked_default_integration_targets_are_snapshotted_before_dispatch():
    initial_specs = [
        SimpleNamespace(identifier="hermes", default_install=True),
        SimpleNamespace(identifier="omp", default_install=True),
        SimpleNamespace(identifier="optional", default_install=False),
    ]
    changed_specs = [SimpleNamespace(identifier="different", default_install=True)]
    catalog_reads = []
    dispatched = []

    class Environment:
        def list_integrations(self):
            catalog_reads.append("read")
            return tuple(initial_specs if len(catalog_reads) == 1 else changed_specs)

    class Application:
        environment = Environment()

        def ensure_integrations(self, identifiers, *, wheelhouse=None, offline=False):
            if identifiers is None:
                identifiers = tuple(
                    spec.identifier for spec in self.environment.list_integrations()
                    if spec.default_install
                )
            dispatched.append(tuple(identifiers))
            return tuple(
                {"integration": identifier, "success": True}
                for identifier in identifiers
            )

    store = MemoryControlStore()
    api = ControlApi(
        Application(), authorizer=lambda command: True, operation_store=store,
    )
    result = api.dispatch_tracked(
        _command("integrations.install", {}),
        operation_id="op-default-integrations",
    )

    assert result.success is True
    assert catalog_reads == ["read"]
    assert dispatched == [("hermes", "omp")]
    assert store.get_operation("op-default-integrations").request_context == {
        "integrations": ("hermes", "omp"),
    }


def test_tracked_dispatch_authorizes_before_inspecting_default_integration_catalog():
    calls = []

    class Environment:
        def list_integrations(self):
            calls.append("list_integrations")
            raise AssertionError("unauthorized requests must not inspect the registry")

    class Application:
        environment = Environment()

    api = ControlApi(
        Application(), authorizer=lambda command: False,
        operation_store=MemoryControlStore(),
    )
    result = api.dispatch_tracked(
        _command("integrations.install", {}),
        operation_id="op-unauthorized-defaults",
    )
    assert result.success is False
    assert result.error.code == "forbidden"
    assert calls == []



class _NoOffsetTimezone(tzinfo):
    def utcoffset(self, dt):
        return None


@pytest.mark.parametrize(
    "factory",
    [
        lambda timestamp: ControlCommand(
            command_id="cmd-naive", name="environment.inspect", actor="operator",
            submitted_at=timestamp,
        ),
        lambda timestamp: ControlResult(
            command_id="cmd-naive-result", success=True, completed_at=timestamp,
        ),
        lambda timestamp: ControlEvent(
            event_id="evt-naive", sequence=1, event_type="operation.output",
            occurred_at=timestamp,
        ),
        lambda timestamp: ControlOperation(
            operation_id="op-naive", operation_type="services.start",
            state="queued", submitted_at=timestamp,
        ),
    ],
)
def test_control_contracts_reject_tzinfo_without_utc_offset(factory):
    with pytest.raises(ValueError, match="timezone-aware"):
        factory(datetime(2026, 12, 24, 1, 0, tzinfo=_NoOffsetTimezone()))


@pytest.mark.parametrize("progress", [None, 0, 99.9])
def test_succeeded_control_operation_requires_complete_progress(progress):
    with pytest.raises(ValueError, match="100 percent"):
        ControlOperation(
            "operation-succeeded", "environment.install", "succeeded",
            datetime.now(timezone.utc), progress_percent=progress,
            result={"installed": True}, version=3,
        )


def test_succeeded_control_operation_accepts_complete_progress():
    operation = ControlOperation(
        "operation-succeeded", "environment.install", "succeeded",
        datetime.now(timezone.utc), progress_percent=100,
        result={"installed": True}, version=3,
    )
    assert operation.progress_percent == 100


@pytest.mark.parametrize(
    "progress",
    [float("nan"), float("inf"), float("-inf"), 10 ** 5000],
    ids=["nan", "positive-inf", "negative-inf", "oversized-int"],
)
def test_control_operation_rejects_nonfinite_progress(progress):
    with pytest.raises(ValueError, match="progress"):
        ControlOperation(
            operation_id="op-invalid-progress",
            operation_type="services.start",
            state="running",
            submitted_at=datetime.now(timezone.utc),
            progress_percent=progress,
        )


@pytest.mark.parametrize("state", ["queued", "running", "failed", "cancelled"])
def test_control_operation_rejects_result_data_outside_succeeded_state(state):
    error = (
        ControlError("operation_failed", "Operation failed.")
        if state == "failed" else None
    )
    with pytest.raises(ValueError, match="Only succeeded operations"):
        ControlOperation(
            operation_id=f"op-result-{state}",
            operation_type="services.start",
            state=state,
            submitted_at=datetime.now(timezone.utc),
            result={"unexpected": True},
            error=error,
        )


def test_control_operation_allows_empty_result_for_non_success_terminal_states():
    failed = ControlOperation(
        operation_id="op-failed-empty-result",
        operation_type="services.start",
        state="failed",
        submitted_at=datetime.now(timezone.utc),
        error=ControlError("operation_failed", "Operation failed."),
    )
    cancelled = ControlOperation(
        operation_id="op-cancelled-empty-result",
        operation_type="services.start",
        state="cancelled",
        submitted_at=datetime.now(timezone.utc),
    )
    assert failed.result == {}
    assert cancelled.result == {}


def test_control_api_redacts_sensitive_fields_recursively_from_domain_results():
    class Application:
        def inspect_environment(self):
            return {
                "status": "ready",
                "api_key": "top-secret",
                "nested": {
                    "client-secret": "also-secret",
                    "credential_value": "credential-secret",
                    "safe_label": "visible",
                },
                "items": [{"Authorization": "Bearer secret", "name": "service"}],
            }

    api = ControlApi(Application(), authorizer=lambda command: True)
    result = api.dispatch(_command("environment.inspect", {}))

    assert result.success is True
    assert result.data["api_key"] == "[redacted]"
    assert result.data["nested"]["client-secret"] == "[redacted]"
    assert result.data["nested"]["credential_value"] == "[redacted]"
    assert result.data["nested"]["safe_label"] == "visible"
    assert result.data["items"][0]["Authorization"] == "[redacted]"
    assert result.data["items"][0]["name"] == "service"


def test_control_api_redacts_sensitive_values_without_changing_nulls():
    class Application:
        def inspect_environment(self):
            return {"token": None, "password": "", "state": "ready"}

    result = ControlApi(
        Application(), authorizer=lambda command: True,
    ).dispatch(_command("environment.inspect", {}))

    assert result.success is True
    assert result.data == {"token": None, "password": "[redacted]", "state": "ready"}


def test_control_api_redacts_namespaced_credentials_from_nested_results():
    class Application:
        def inspect_environment(self):
            return {
                "openai_api_key": "secret-a",
                "database": {"postgres-password": "secret-b"},
                "oauth.refresh_token": "secret-c",
                "service_name": "postgresql",
                "service_state": "ready",
            }

    result = ControlApi(
        Application(), authorizer=lambda command: True,
    ).dispatch(_command("environment.inspect", {}))

    assert result.success is True
    assert result.data == {
        "openai_api_key": "[redacted]",
        "database": {"postgres-password": "[redacted]"},
        "oauth.refresh_token": "[redacted]",
        "service_name": "postgresql",
        "service_state": "ready",
    }


def test_control_api_preserves_token_metrics_and_environment_status_metadata():
    class Application:
        def inspect_environment(self):
            return {
                "token_count": 42,
                "token_countdown_label": "refresh window",
                "environment_status_code": "ready",
            }

    result = ControlApi(
        Application(), authorizer=lambda command: True,
    ).dispatch(_command("environment.inspect", {}))

    assert result.success is True
    assert result.data == {
        "token_count": 42,
        "token_countdown_label": "refresh window",
        "environment_status_code": "ready",
    }



def test_control_api_redacts_path_fields_with_dot_and_hyphen_namespaces():
    class Application:
        def inspect_environment(self):
            return {
                "environment.path": "C:/private/environment",
                "data-path": "C:/private/data",
                "nested": {
                    "interpreter.path": "C:/private/python.exe",
                    "executable-path": "C:/private/frank.exe",
                    "wheelhouse.path": "C:/private/wheels",
                    "service.name": "postgresql",
                },
            }

    result = ControlApi(
        Application(), authorizer=lambda command: True,
    ).dispatch(_command("environment.inspect", {}))

    assert result.success is True
    assert result.data == {
        "environment.path": "[redacted]",
        "data-path": "[redacted]",
        "nested": {
            "interpreter.path": "[redacted]",
            "executable-path": "[redacted]",
            "wheelhouse.path": "[redacted]",
            "service.name": "postgresql",
        },
    }



def test_control_api_redacts_generic_path_and_directory_string_fields():
    class Application:
        def inspect_environment(self):
            return {
                "path": "C:/private/runtime",
                "project_path": "C:/private/project",
                "working_directory": "C:/private/work",
                "cache-directory": "C:/private/cache",
                "nested": {
                    "root_dir": "C:/private/root",
                    "cwd": "C:/private/current",
                    "service_directory_count": 3,
                },
            }

    result = ControlApi(
        Application(), authorizer=lambda command: True,
    ).dispatch(_command("environment.inspect", {}))

    assert result.success is True
    assert result.data == {
        "path": "[redacted]",
        "project_path": "[redacted]",
        "working_directory": "[redacted]",
        "cache-directory": "[redacted]",
        "nested": {
            "root_dir": "[redacted]",
            "cwd": "[redacted]",
            "service_directory_count": 3,
        },
    }


def test_control_api_freezes_authorization_dependencies_and_handler_routing():
    application = SimpleNamespace()
    authorizer = lambda command: False
    api = ControlApi(application, authorizer=authorizer)

    with pytest.raises(AttributeError, match="configuration is immutable"):
        api.authorizer = lambda command: True
    with pytest.raises(AttributeError, match="configuration is immutable"):
        api.application = SimpleNamespace()
    with pytest.raises(AttributeError, match="configuration is immutable"):
        api.operation_store = object()
    with pytest.raises(TypeError):
        api._handlers["services.start"] = lambda payload: {"success": True}
    with pytest.raises(AttributeError, match="configuration is immutable"):
        api._handlers = {}
    assert api.authorizer is authorizer



def test_control_api_requires_explicit_confirmation_before_authorizing_mutations():
    store = MemoryControlStore()
    store.create_operation(
        ControlOperation(
            "op-confirmation", "services.start", "queued", datetime.now(timezone.utc),
        ),
        event_id="event-confirmation",
    )
    api = ControlApi(
        SimpleNamespace(), authorizer=lambda command: True, operation_store=store,
    )
    result = api.dispatch(_command(
        "operations.cancel", {"operation_id": "op-confirmation"}, confirmed=False,
    ))
    assert result.success is False
    assert result.error.code == "confirmation_required"
    assert store.get_operation("op-confirmation").state == "queued"



def test_control_api_exposes_authorized_task_and_project_read_models():
    task_calls = []
    project_calls = []
    task = {"task_id": "task-1", "status": "ready"}

    class Orchestration:
        def get_task(self, task_id):
            task_calls.append(("get", task_id))
            return task

        def get_task_progress(self, task_id, *, event_limit):
            task_calls.append(("progress", task_id, event_limit))
            return {"task_id": task_id, "events": ()}

        def list_task_events(self, task_id, *, after_sequence, limit):
            task_calls.append(("events", task_id, after_sequence, limit))
            return ()

    class Projects:
        def list_projects(self):
            project_calls.append("list")
            return ()

        def get(self, project_id):
            project_calls.append(project_id)
            return {"project_id": project_id}

    api = ControlApi(SimpleNamespace(
        orchestration=Orchestration(),
        location_registry=Projects(),
    ))
    task_result = api.dispatch(_command("tasks.get", {"task_id": "task-1"}))
    progress = api.dispatch(_command("tasks.progress", {"task_id": "task-1"}))
    events = api.dispatch(_command("tasks.events", {"task_id": "task-1"}))
    projects = api.dispatch(_command("projects.list"))
    project = api.dispatch(_command("projects.get", {"project_id": "trendscope"}))

    assert task_result.success is True
    assert task_result.data["task"]["task_id"] == "task-1"
    assert progress.success is True
    assert events.success is True
    assert projects.data["projects"] == ()
    assert project.data["project"]["project_id"] == "trendscope"
    assert task_calls[0] == ("get", "task-1")
    assert project_calls == ["list", "trendscope"]


def test_control_api_rejects_invalid_task_history_bounds():
    class Orchestration:
        def get_task_progress(self, task_id, *, event_limit):
            raise AssertionError("must not dispatch invalid limit")

    api = ControlApi(SimpleNamespace(orchestration=Orchestration()))
    result = api.dispatch(_command("tasks.progress", {"task_id": "task-1", "event_limit": 1000}))
    assert result.success is False
    assert result.error.code == "invalid_request"



def test_control_api_uses_injected_worker_status_provider():
    calls = []
    api = ControlApi(
        SimpleNamespace(),
        worker_status_provider=lambda worker_id: calls.append(worker_id) or {
            "worker_id": worker_id, "process_alive": True,
        },
    )
    result = api.dispatch(_command("workers.status", {"worker_id": "worker-local"}))
    assert result.success is True
    assert result.data["worker"]["process_alive"] is True
    assert calls == ["worker-local"]


def test_control_api_rejects_worker_status_without_provider():
    result = ControlApi(SimpleNamespace()).dispatch(
        _command("workers.status", {"worker_id": "worker-local"}),
    )
    assert result.success is False
    assert result.error.code == "operation_failed"



def test_control_api_authorizes_read_commands_when_trusted_authorizer_is_configured():
    calls = []
    class Orchestration:
        def get_task(self, task_id):
            calls.append(task_id)
            return SimpleNamespace(id=task_id)

    api = ControlApi(
        SimpleNamespace(orchestration=Orchestration()),
        authorizer=lambda command: False,
    )
    result = api.dispatch(_command("tasks.get", {"task_id": "task-1"}))
    assert result.success is False
    assert result.error.code == "forbidden"
    assert calls == []



def test_control_approval_decision_uses_authenticated_command_actor():
    calls = []

    class Orchestration:
        def approve_task(self, task_id, **kwargs):
            calls.append((task_id, kwargs))
            return {"id": task_id, "status": "ready"}

    api = ControlApi(
        SimpleNamespace(orchestration=Orchestration()),
        authorizer=lambda command: command.actor == "trusted-operator",
    )
    result = api.dispatch(_command(
        "tasks.approve",
        {
            "task_id": "task-1",
            "expected_version": 7,
            "requirements_covered": ["No secrets"],
            "policy_reference": "local-policy-v2",
            "policy_context_fingerprint": "a" * 64,
            "expected_policy_context_fingerprint": "a" * 64,
            "reason": "Evidence reviewed.",
        },
        actor="trusted-operator",
        confirmed=True,
    ))
    assert result.success is True
    assert calls[0][0] == "task-1"
    assert calls[0][1]["approver_id"] == "trusted-operator"
    assert calls[0][1]["expected_version"] == 7


def test_control_approval_decision_requires_explicit_confirmation():
    calls = []

    class Orchestration:
        def approve_task(self, task_id, **kwargs):
            calls.append(task_id)
            return {"id": task_id}

    api = ControlApi(
        SimpleNamespace(orchestration=Orchestration()),
        authorizer=lambda command: True,
    )
    result = api.dispatch(_command(
        "tasks.approve",
        {
            "task_id": "task-1",
            "expected_version": 7,
            "requirements_covered": ["No secrets"],
            "policy_reference": "local-policy-v2",
            "policy_context_fingerprint": "a" * 64,
        },
        confirmed=False,
    ))
    assert result.success is False
    assert result.error.code == "confirmation_required"
    assert calls == []



def test_control_api_lists_only_the_bounded_pending_approval_queue():
    calls = []

    class Orchestration:
        def list_pending_approvals(self, *, limit):
            calls.append(limit)
            return ({"id": "task-pending", "status": "waiting_for_approval"},)

    api = ControlApi(
        SimpleNamespace(orchestration=Orchestration()),
        authorizer=lambda command: command.actor == "trusted-operator",
    )
    result = api.dispatch(_command(
        "tasks.approvals.list", {"limit": 25}, actor="trusted-operator",
    ))
    assert result.success is True
    assert result.data["approvals"][0]["id"] == "task-pending"
    assert calls == [25]



def test_control_api_requires_trusted_authorization_for_approval_queue():
    calls = []

    class Orchestration:
        def list_pending_approvals(self, *, limit):
            calls.append(limit)
            return ()

    result = ControlApi(
        SimpleNamespace(orchestration=Orchestration()),
    ).dispatch(_command("tasks.approvals.list", {"limit": 10}))
    assert result.success is False
    assert result.error.code == "forbidden"
    assert calls == []


def test_control_api_lists_and_filters_tasks_through_authorized_orchestration():
    from core.orchestrator.models import TaskStatus

    calls = []
    class Orchestration:
        def list_tasks(self, *, limit, status):
            calls.append((limit, status))
            return ({"id": "task-1", "status": "created"},)

    api = ControlApi(
        SimpleNamespace(orchestration=Orchestration()),
        authorizer=lambda command: command.actor == "trusted-operator",
    )
    result = api.dispatch(_command(
        "tasks.list", {"limit": 25, "status": "created"},
        actor="trusted-operator",
    ))
    assert result.success is True
    assert result.data["tasks"][0]["id"] == "task-1"
    assert calls == [(25, TaskStatus.CREATED)]


def test_control_api_task_list_rejects_untrusted_and_invalid_filters():
    calls = []
    class Orchestration:
        def list_tasks(self, **kwargs):
            calls.append(kwargs)
            return ()

    api = ControlApi(
        SimpleNamespace(orchestration=Orchestration()),
        authorizer=lambda command: command.actor == "trusted-operator",
    )
    denied = api.dispatch(_command("tasks.list", {"limit": 10}, actor="attacker"))
    invalid = api.dispatch(_command("tasks.list", {"status": "made_up"}, actor="trusted-operator"))
    oversized = api.dispatch(_command("tasks.list", {"limit": 501}, actor="trusted-operator"))
    assert denied.error.code == "forbidden"
    assert invalid.error.code == "invalid_request"
    assert oversized.error.code == "invalid_request"
    assert calls == []


def test_control_api_task_submission_uses_shared_service_and_requires_confirmation():
    from core.orchestrator.models import TaskRequest

    calls = []
    task = {"id": "task-created", "status": "created"}
    class Orchestration:
        def create_task(self, request):
            calls.append(request)
            return task

    api = ControlApi(
        SimpleNamespace(orchestration=Orchestration()),
        authorizer=lambda command: command.actor == "trusted-operator",
    )
    payload = {
        "request": "Implement an operator workflow",
        "intended_outcome": "A verified local task",
        "explicit_requirements": ["No external services"],
        "acceptance_criteria": ["Durable task record"],
        "user_constraints": ["Do not dispatch automatically"],
        "authorization_requirements": ["code.modify"],
    }
    denied = api.dispatch(_command(
        "tasks.submit", payload, actor="trusted-operator", confirmed=False,
    ))
    assert denied.error.code == "confirmation_required"
    assert calls == []
    result = api.dispatch(_command(
        "tasks.submit", payload, actor="trusted-operator", confirmed=True,
    ))
    assert result.success is True
    assert result.data["task"]["id"] == "task-created"
    assert result.data["dispatched"] is False
    assert len(calls) == 1
    assert isinstance(calls[0], TaskRequest)
    assert calls[0].request == payload["request"]
    assert calls[0].authorization_requirements == ("code.modify",)


def test_control_api_task_cancel_uses_expected_version_and_authenticated_actor():
    from core.orchestrator.models import TaskStatus

    calls = []
    class Orchestration:
        def transition_task(self, task_id, target, **kwargs):
            calls.append((task_id, target, kwargs))
            return {"id": task_id, "status": "cancelled"}

    api = ControlApi(
        SimpleNamespace(orchestration=Orchestration()),
        authorizer=lambda command: command.actor == "trusted-operator",
    )
    result = api.dispatch(_command(
        "tasks.cancel",
        {"task_id": "task-1", "expected_version": 9, "reason": "Operator cancelled"},
        actor="trusted-operator", confirmed=True,
    ))
    assert result.success is True
    assert calls == [(
        "task-1", TaskStatus.CANCELLED,
        {"expected_version": 9, "reason": "Operator cancelled", "actor": "trusted-operator"},
    )]
    stale = api.dispatch(_command(
        "tasks.cancel",
        {"task_id": "task-1", "expected_version": -1, "reason": "stale"},
        actor="trusted-operator", confirmed=True,
    ))
    assert stale.success is False
    assert calls.__len__() == 1


def test_control_api_task_preparation_reuses_shared_preparation_coordinator(monkeypatch):
    from core.control import api as api_module
    from core.orchestrator.models import TaskStatus

    task = SimpleNamespace(id="task-1", status=TaskStatus.CREATED, version=4)
    calls = []
    class Coordinator:
        def analyze(self, task_id, *, expected_version, actor):
            calls.append(("analyze", task_id, expected_version, actor))
            return SimpleNamespace(task=SimpleNamespace(version=5), analysis="analysis")
        def approve(self, task_id, analysis, **kwargs):
            calls.append(("approve", task_id, analysis, kwargs))
            return SimpleNamespace(task=SimpleNamespace(version=6), approval="approval")
        def prepare(self, task_id, analysis, approval, **kwargs):
            calls.append(("prepare", task_id, analysis, approval, kwargs))
            return SimpleNamespace(task={"id": task_id, "status": "ready"}, plan={"route": "verified"})
    class Orchestration:
        def get_task(self, task_id):
            return task
    class Application:
        orchestration = Orchestration()
        def create_task_preparation_coordinator(self, **kwargs):
            calls.append(("coordinator", kwargs))
            return Coordinator()

    monkeypatch.setattr(api_module, "load_planning_configuration", lambda path: (("role",), ("profile",), 0))
    api = ControlApi(
        Application(),
        authorizer=lambda command: command.actor == "trusted-operator",
    )
    result = api.dispatch(_command(
        "tasks.prepare",
        {"task_id": "task-1", "expected_version": 4, "task_type": "implementation",
         "required_capabilities": ["code.modify"], "acceptance_criteria": ["Tests pass"]},
        actor="trusted-operator", confirmed=True,
    ))
    assert result.success is True
    assert result.data["dispatched"] is False
    assert result.data["task"]["status"] == "ready"
    assert [item[0] for item in calls] == ["coordinator", "analyze", "approve", "prepare"]
    assert calls[1] == ("analyze", "task-1", 4, "trusted-operator")
    assert calls[2][3]["approved_by"] == "trusted-operator"


def test_control_api_task_cancel_reports_stale_version_as_conflict():
    class Orchestration:
        def transition_task(self, task_id, target, **kwargs):
            raise RuntimeError("Task version changed: expected 4, found 5")

    api = ControlApi(
        SimpleNamespace(orchestration=Orchestration()),
        authorizer=lambda command: True,
    )
    result = api.dispatch(_command(
        "tasks.cancel",
        {"task_id": "task-1", "expected_version": 4, "reason": "Operator cancelled"},
        confirmed=True,
    ))
    assert result.success is False
    assert result.error.code == "task_conflict"
    assert "Refresh it" in result.error.message


def test_control_api_exposes_authorized_results_and_artifact_metadata():
    calls = []
    class Orchestration:
        def get_task_results(self, task_id):
            calls.append(("results", task_id))
            return ({"attempt_id": "attempt-1", "output": "verified result"},)
        def list_task_artifacts(self, task_id, attempt_id):
            calls.append(("artifacts", task_id, attempt_id))
            return ({"artifact_id": "artifact-1", "media_type": "text/plain"},)

    api = ControlApi(
        SimpleNamespace(orchestration=Orchestration()),
        authorizer=lambda command: command.actor == "trusted-operator",
    )
    results = api.dispatch(_command(
        "tasks.results", {"task_id": "task-1"}, actor="trusted-operator",
    ))
    artifacts = api.dispatch(_command(
        "tasks.artifacts.list", {"task_id": "task-1", "attempt_id": "attempt-1"},
        actor="trusted-operator",
    ))
    assert results.success is True
    assert results.data["results"][0]["output"] == "verified result"
    assert artifacts.success is True
    assert artifacts.data["artifacts"][0]["artifact_id"] == "artifact-1"
    assert calls == [("results", "task-1"), ("artifacts", "task-1", "attempt-1")]


def test_control_api_exposes_verified_capability_inventory():
    calls = []
    class Application:
        def discover_capabilities(self):
            calls.append("discover")
            return {"targets": [{"harness": "hermes", "model": "verified-model"}], "diagnostics": []}

    api = ControlApi(
        Application(),
        authorizer=lambda command: command.actor == "trusted-operator",
    )
    result = api.dispatch(_command(
        "capabilities.discover", {}, actor="trusted-operator",
    ))
    assert result.success is True
    assert result.data["inventory"]["targets"][0]["model"] == "verified-model"
    assert calls == ["discover"]


def test_control_api_exposes_read_only_evaluation_evidence(monkeypatch):
    from datetime import datetime, timezone
    from core.control import api as api_module
    from core.evaluation.contracts import EvaluationExperiment

    experiment = EvaluationExperiment(
        experiment_id="dashboard-experiment",
        objective="Validate measured quality",
        hypothesis="Candidate is no worse than baseline",
        baseline_variant="baseline",
        comparison_variants=("candidate",),
        variant_fingerprints=(("baseline", "a" * 64), ("candidate", "b" * 64)),
        variable_under_test="routing",
        control_conditions=("same workload",),
        workload_versions=(("workload-a", "v1"),),
        metric_names=("quality_score",),
        success_criteria=("quality improves",),
        regression_criteria=("success rate does not regress",),
        max_runs=4,
        rollback_strategy="restore baseline",
        created_at=datetime.now(timezone.utc),
    )
    calls = []
    class Store:
        def __init__(self, database):
            calls.append(("init", database))
        def list_experiments(self, *, limit):
            calls.append(("list", limit))
            return (experiment,)
        def get_experiment(self, experiment_id):
            calls.append(("get", experiment_id))
            return experiment
        def list_samples(self, experiment_id, *, limit):
            calls.append(("samples", experiment_id, limit))
            return ()
        def compare_variants(self, experiment_id, *, comparison_variant, limit):
            return {"paired_sample_count": 0, "comparison_variant": comparison_variant}
        def list_runs(self, experiment_id, *, limit):
            return ()
        def list_quality_reviews(self, experiment_id, *, limit):
            return ()
        def list_decisions(self, experiment_id, *, limit):
            return ({"decision_id": "decision-1", "status": "insufficient_data"},)
        def list_promotions(self, experiment_id, *, limit):
            return ()

    monkeypatch.setattr("core.evaluation.store.PostgresEvaluationStore", Store)
    api = ControlApi(
        SimpleNamespace(database_runtime="database"),
        authorizer=lambda command: command.actor == "trusted-operator",
    )
    listed = api.dispatch(_command(
        "evaluation.experiments.list", {"limit": 20}, actor="trusted-operator",
    ))
    detail = api.dispatch(_command(
        "evaluation.experiments.get", {"experiment_id": experiment.experiment_id, "limit": 300},
        actor="trusted-operator",
    ))
    assert listed.success is True
    assert listed.data["experiments"][0]["experiment_id"] == experiment.experiment_id
    assert detail.success is True
    assert detail.data["experiment"]["baseline_variant"] == "baseline"
    assert detail.data["comparisons"][0]["comparison"]["paired_sample_count"] == 0
    assert detail.data["uncertainty"][0]["report"]["paired_task_count"] == 0
    assert detail.data["decisions"][0]["status"] == "insufficient_data"
    assert ("samples", experiment.experiment_id, 300) in calls


def test_control_api_plain_normalizes_frozen_capability_sets():
    assert ControlApi._plain(frozenset({"verified_text", "verified_code"})) == [
        "verified_code", "verified_text",
    ]


def test_control_api_plain_normalizes_registered_project_location_uuids():
    from uuid import uuid4
    identifier = uuid4()
    assert ControlApi._plain({"active_location_id": identifier}) == {
        "active_location_id": str(identifier),
    }
