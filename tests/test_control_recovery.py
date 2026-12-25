from __future__ import annotations

from dataclasses import replace
from contextlib import contextmanager
from threading import Event, Lock, Thread
from datetime import datetime, timedelta, timezone, tzinfo

import pytest

from core.control.contracts import ControlError, ControlOperation
from core.control.recovery import (
    ControlOperationReconciler,
    ControlOperationResolution,
)
from core.control.store import ControlOperationConflict, ControlOperationNotFound, PostgresControlStore


class MemoryOperationStore(PostgresControlStore):
    def __init__(self, operation):
        self.operation = operation
        self.transition_calls = []
        self._reconcile_lock = Lock()

    @contextmanager
    def operation_exclusive_lock(self, operation_id):
        if not self._reconcile_lock.acquire(blocking=False):
            raise ControlOperationConflict("already reconciling")
        try:
            yield
        finally:
            self._reconcile_lock.release()

    def get_operation(self, operation_id):
        if self.operation.operation_id != operation_id:
            raise ControlOperationNotFound("missing")
        return self.operation

    def transition_operation(
        self, operation_id, *, target_state, event_id, progress_percent=None,
        result=None, error=None, expected_version=None, event_payload=None,
    ):
        if expected_version != self.operation.version:
            raise ControlOperationConflict("stale")
        self.transition_calls.append({
            "target_state": target_state,
            "event_payload": event_payload,
            "expected_version": expected_version,
        })
        self.operation = replace(
            self.operation,
            state=target_state,
            progress_percent=100.0 if target_state == "succeeded" else self.operation.progress_percent,
            result=result or {},
            error=error,
            version=self.operation.version + 1,
        )
        return self.operation


def running_operation():
    return ControlOperation(
        operation_id="op-interrupted",
        operation_type="services.start",
        state="running",
        submitted_at=datetime.now(timezone.utc),
        progress_percent=25,
        version=4,
    )


def test_reconciler_commits_authoritatively_confirmed_success_with_evidence():
    store = MemoryOperationStore(running_operation())
    resolver_calls = []

    def resolver(operation):
        resolver_calls.append(operation)
        return ControlOperationResolution(
            state="succeeded",
            evidence_reference="service-inspection:postgresql:healthy",
            result={"service_state": "running"},
        )

    reconciler = ControlOperationReconciler(store, outcome_resolver=resolver)
    result = reconciler.reconcile("op-interrupted")

    assert result.state == "succeeded"
    assert result.version == 5
    assert result.progress_percent == 100.0
    assert len(resolver_calls) == 1
    assert store.transition_calls[0]["expected_version"] == 4
    assert store.transition_calls[0]["event_payload"]["reconciled"] is True
    assert store.transition_calls[0]["event_payload"]["evidence_reference"] == (
        "service-inspection:postgresql:healthy"
    )


def test_reconciler_records_confirmed_failure_without_retrying_command():
    store = MemoryOperationStore(running_operation())
    calls = []

    def resolver(operation):
        calls.append(operation.operation_id)
        return ControlOperationResolution(
            state="failed",
            evidence_reference="installer-ledger:attempt-17",
            error=ControlError("service_start_failed", "Service did not reach a healthy state."),
        )

    result = ControlOperationReconciler(
        store, outcome_resolver=resolver,
    ).reconcile("op-interrupted")

    assert result.state == "failed"
    assert result.error.code == "service_start_failed"
    assert calls == ["op-interrupted"]
    assert store.transition_calls[0]["event_payload"]["evidence_reference"] == (
        "installer-ledger:attempt-17"
    )


def test_reconciler_does_not_resolve_queued_or_terminal_operations():
    queued = replace(running_operation(), state="queued", progress_percent=None)
    store = MemoryOperationStore(queued)
    calls = []
    reconciler = ControlOperationReconciler(
        store, outcome_resolver=lambda operation: calls.append(operation) or None,
    )

    with pytest.raises(ControlOperationConflict, match="Only running"):
        reconciler.reconcile("op-interrupted")

    assert calls == []
    assert store.transition_calls == []


def test_reconciler_leaves_operation_running_when_outcome_is_unknown():
    store = MemoryOperationStore(running_operation())

    def resolver(operation):
        raise RuntimeError("External state is inconclusive")

    reconciler = ControlOperationReconciler(store, outcome_resolver=resolver)
    with pytest.raises(RuntimeError, match="inconclusive"):
        reconciler.reconcile("op-interrupted")

    assert store.operation.state == "running"
    assert store.transition_calls == []
    # An inconclusive resolver releases the exclusive lock for a later attempt.
    with pytest.raises(RuntimeError, match="inconclusive"):
        reconciler.reconcile("op-interrupted")


def test_reconciliation_resolution_requires_conclusive_evidence_and_valid_outcome():
    with pytest.raises(ValueError, match="evidence reference"):
        ControlOperationResolution(state="succeeded", evidence_reference=" ")
    with pytest.raises(ValueError, match="succeeded or failed"):
        ControlOperationResolution(state="running", evidence_reference="evidence")
    with pytest.raises(ValueError, match="structured error"):
        ControlOperationResolution(state="failed", evidence_reference="evidence")
    with pytest.raises(ValueError, match="JSON-safe"):
        ControlOperationResolution(
            state="succeeded", evidence_reference="evidence",
            result={"unsupported": object()},
        )
    with pytest.raises(ValueError, match="success result data"):
        ControlOperationResolution(
            state="failed", evidence_reference="evidence",
            result={"should_not_be_accepted": True},
            error=ControlError("failed", "Confirmed failure."),
        )


def test_concurrent_reconciliation_is_single_flight_per_operation():
    store = MemoryOperationStore(running_operation())
    resolver_entered = Event()
    release_resolver = Event()
    calls = []
    results = []

    def resolver(operation):
        calls.append(operation.operation_id)
        resolver_entered.set()
        assert release_resolver.wait(timeout=5)
        return ControlOperationResolution(
            state="succeeded",
            evidence_reference="service-inspection:postgresql:healthy",
            result={"healthy": True},
        )

    reconciler = ControlOperationReconciler(store, outcome_resolver=resolver)

    def first_attempt():
        results.append(reconciler.reconcile("op-interrupted"))

    worker = Thread(target=first_attempt)
    worker.start()
    assert resolver_entered.wait(timeout=5)
    with pytest.raises(ControlOperationConflict, match="already reconciling"):
        reconciler.reconcile("op-interrupted")
    release_resolver.set()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert len(results) == 1
    assert results[0].state == "succeeded"
    assert calls == ["op-interrupted"]



def test_reconciliation_resolution_rejects_non_string_result_keys():
    with pytest.raises(TypeError, match="keys must be strings"):
        ControlOperationResolution(
            state="succeeded",
            evidence_reference="inspection:authoritative",
            result={1: "invalid"},
        )


def test_reconciliation_success_resolution_satisfies_completed_operation_contract():
    resolution = ControlOperationResolution(
        state="succeeded",
        evidence_reference="inspection:authoritative",
        result={"service": {"ready": True}},
    )

    assert resolution.state == "succeeded"
    assert resolution.result["service"]["ready"] is True


def test_reconciliation_resolution_freezes_nested_result_data():
    source = {"service": {"ready": True}}
    resolution = ControlOperationResolution(
        state="succeeded",
        evidence_reference="inspection:authoritative",
        result=source,
    )
    source["service"]["ready"] = False
    assert resolution.result["service"]["ready"] is True
    with pytest.raises(TypeError):
        resolution.result["service"]["ready"] = False


class _NoOffsetResolutionTimezone(tzinfo):
    def utcoffset(self, dt):
        return None


def test_reconciliation_resolution_normalizes_observation_time_to_utc():
    resolution = ControlOperationResolution(
        state="succeeded",
        evidence_reference="inspection:authoritative",
        observed_at=datetime(2026, 12, 24, 3, 0, tzinfo=timezone(timedelta(hours=2))),
    )

    assert resolution.observed_at == datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc)


def test_reconciliation_resolution_rejects_timezone_without_offset():
    with pytest.raises(ValueError, match="timezone-aware"):
        ControlOperationResolution(
            state="succeeded",
            evidence_reference="inspection:authoritative",
            observed_at=datetime(2026, 12, 24, 1, 0, tzinfo=_NoOffsetResolutionTimezone()),
        )



def test_reconciliation_resolution_rejects_delete_control_in_evidence_reference():
    with pytest.raises(ValueError, match="evidence reference"):
        ControlOperationResolution(
            state="succeeded",
            evidence_reference="inspection:authoritative\x7f",
        )



def test_control_operation_reconciler_freezes_store_and_outcome_resolver():
    from dataclasses import FrozenInstanceError

    store = MemoryOperationStore(running_operation())
    resolver = lambda operation: ControlOperationResolution(
        state="succeeded",
        evidence_reference="inspection:authoritative",
        result={"ready": True},
    )
    reconciler = ControlOperationReconciler(store, outcome_resolver=resolver)

    with pytest.raises(FrozenInstanceError):
        reconciler.store = MemoryOperationStore(running_operation())
    with pytest.raises(FrozenInstanceError):
        reconciler.outcome_resolver = lambda operation: pytest.fail("resolver replaced")

    assert reconciler.store is store
    assert reconciler.outcome_resolver is resolver


@pytest.mark.parametrize("character", ["\x85", "\x9f", "\u202e", "\u2066"])
def test_reconciliation_resolution_rejects_unicode_control_and_format_characters(character):
    with pytest.raises(ValueError, match="evidence reference"):
        ControlOperationResolution(
            state="succeeded",
            evidence_reference=f"inspection:authoritative{character}",
        )


def test_reconciler_freezes_resolver_registry_at_authority_composition():
    from core.control.recovery import ControlOperationResolverRegistry

    resolver = lambda operation: pytest.fail("unexpected resolution")
    registry = ControlOperationResolverRegistry({"services.start": resolver})
    registry.register("services.stop", resolver)
    store = MemoryOperationStore(running_operation())

    ControlOperationReconciler(store, outcome_resolver=registry)

    with pytest.raises(RuntimeError, match="registry is frozen"):
        registry.register("services.recover", resolver)
    with pytest.raises(TypeError):
        registry._resolvers["services.recover"] = resolver
    assert registry.operation_types == ("services.start", "services.stop")


def test_managed_recovery_resolvers_freeze_their_domain_manager_reference():
    from dataclasses import FrozenInstanceError
    from core.control.recovery import (
        ManagedIntegrationInstallOutcomeResolver,
        ManagedServiceOutcomeResolver,
    )

    class ServiceManager:
        def inspect(self, identifier):
            return None

        def health_check(self, identifier):
            return None

    class EnvironmentManager:
        def inspect_integration(self, identifier):
            return None

    services = ManagedServiceOutcomeResolver(ServiceManager())
    integrations = ManagedIntegrationInstallOutcomeResolver(EnvironmentManager())

    with pytest.raises(FrozenInstanceError):
        services.service_manager = ServiceManager()
    with pytest.raises(FrozenInstanceError):
        integrations.environment_manager = EnvironmentManager()


@pytest.mark.parametrize(
    "operation_type",
    ["", " services.start", "services.start ", "Services.start", "services.start\\u202e", "x" * 129],
)
def test_resolver_registry_rejects_noncanonical_operation_types(operation_type):
    from core.control.recovery import ControlOperationResolverRegistry

    with pytest.raises(ValueError, match="operation type"):
        ControlOperationResolverRegistry({operation_type: lambda operation: None})


def test_frozen_resolver_registry_rejects_direct_internal_replacement():
    from core.control.recovery import ControlOperationResolverRegistry

    resolver = lambda operation: None
    registry = ControlOperationResolverRegistry({"services.start": resolver}).freeze()

    with pytest.raises(AttributeError, match="registry is frozen"):
        registry._frozen = False
    with pytest.raises(AttributeError, match="registry is frozen"):
        registry._resolvers = {}
    with pytest.raises(AttributeError, match="registry is frozen"):
        registry.extra = "mutable"
    with pytest.raises(RuntimeError, match="registry is frozen"):
        registry.register("services.stop", resolver)


def test_registry_freeze_always_seals_mapping_even_if_flag_was_set_early():
    from core.control.recovery import ControlOperationResolverRegistry

    resolver = lambda operation: None
    registry = ControlOperationResolverRegistry({"services.start": resolver})
    # The composition flag is not itself the immutability mechanism.
    registry._frozen = True
    registry.freeze()

    with pytest.raises(TypeError):
        registry._resolvers["services.stop"] = resolver
    with pytest.raises(AttributeError, match="registry is frozen"):
        registry._resolvers = {}
