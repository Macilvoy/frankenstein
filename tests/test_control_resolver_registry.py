from datetime import datetime, timezone

import pytest

from core.control.contracts import ControlOperation, ControlError
from core.control.recovery import (
    ControlOperationResolution,
    ControlOperationResolverRegistry,
)


def _operation(operation_type: str = "services.start") -> ControlOperation:
    return ControlOperation(
        operation_id="op-123", operation_type=operation_type, state="running",
        submitted_at=datetime.now(timezone.utc),
    )


def _success(operation: ControlOperation) -> ControlOperationResolution:
    return ControlOperationResolution(
        state="succeeded", evidence_reference=f"service-inspection:{operation.operation_id}",
        result={"observed_state": "ready"},
    )


def test_registry_dispatches_only_to_exact_operation_type():
    registry = ControlOperationResolverRegistry({"services.start": _success})
    result = registry(_operation("services.start"))
    assert result.state == "succeeded"
    assert registry.operation_types == ("services.start",)


def test_registry_does_not_fall_back_for_unknown_operation_type():
    registry = ControlOperationResolverRegistry({"services.start": _success})
    with pytest.raises(RuntimeError, match="No authoritative outcome resolver"):
        registry(_operation("services.stop"))


def test_registry_rejects_duplicate_operation_type():
    registry = ControlOperationResolverRegistry({"services.start": _success})
    with pytest.raises(ValueError, match="already registered"):
        registry.register("services.start", _success)


def test_registry_rejects_invalid_operation_type_and_resolver():
    with pytest.raises(ValueError):
        ControlOperationResolverRegistry({" services.start": _success})
    with pytest.raises(TypeError):
        ControlOperationResolverRegistry({"services.start": None})


def test_registry_validates_operation_specific_resolution():
    registry = ControlOperationResolverRegistry({
        "services.start": lambda operation: {"state": "succeeded"},
    })
    with pytest.raises(TypeError, match="invalid resolution"):
        registry(_operation())


def test_registry_keeps_failure_as_explicit_domain_outcome():
    failure = ControlOperationResolution(
        state="failed", evidence_reference="service-inspection:postgresql",
        error=ControlError("service_unhealthy", "Service readiness was not confirmed."),
    )
    registry = ControlOperationResolverRegistry({"services.start": lambda operation: failure})
    assert registry(_operation()).state == "failed"
