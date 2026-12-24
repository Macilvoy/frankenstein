"""Direct native-harness evaluation execution through the shared adapter contract.

This executor is intentionally explicit: it runs a pinned local fixture against
an operator-selected Hermes/OMP route, without creating background workers,
changing production routing, or persisting prompts and raw output.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from datetime import datetime, timezone
import time
from math import isfinite
from types import MappingProxyType
from typing import Mapping

from core.evaluation.contracts import EvaluationExperiment, EvaluationWorkload, TaskEvaluationMetrics
from core.evaluation.fixtures import EvaluationFixtureRegistry
from core.evaluation.service import EvaluationExecutionOutput
from core.orchestrator.models import AttemptStatus, ExecutionAttempt
from integrations.contracts import HarnessExecutionRequest
from integrations.execution import HarnessExecutionCoordinator


@dataclass(frozen=True, slots=True)
class EvaluationRoute:
    harness_id: str
    model_id: str
    execution_mode: str = "local"

    def __post_init__(self) -> None:
        if not isinstance(self.harness_id, str) or self.harness_id not in {"hermes", "omp"}:
            raise ValueError("Evaluation routes support only configured Hermes or OMP adapters.")
        if (
            not isinstance(self.model_id, str) or not self.model_id.strip()
            or self.model_id != self.model_id.strip()
            or len(self.model_id) > 256
            or any(ord(char) < 32 or ord(char) == 127 for char in self.model_id)
        ):
            raise ValueError("model_id must be a trimmed, control-free identifier of at most 256 characters.")
        if not isinstance(self.execution_mode, str) or self.execution_mode not in {"local", "cloud", "mixed"}:
            raise ValueError("execution_mode must be local, cloud, or mixed.")


    @property
    def fingerprint(self) -> str:
        payload = {
            "harness_id": self.harness_id,
            "model_id": self.model_id,
            "execution_mode": self.execution_mode,
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")
        return sha256(encoded).hexdigest()



class _EvaluationAttemptRepository:
    """Ephemeral attempt state for one foreground evaluation invocation."""

    def __init__(self, attempt: ExecutionAttempt) -> None:
        self._attempt = attempt
        self.output = ""

    def get_attempts(self, task_id: str):
        return (self._attempt,) if task_id == self._attempt.task_id else ()

    def update_attempt(self, attempt, *, expected_status, actor="evaluation"):
        if attempt.id != self._attempt.id or attempt.task_id != self._attempt.task_id:
            raise RuntimeError("Evaluation attempt identity changed.")
        if self._attempt.status != expected_status:
            raise RuntimeError("Evaluation attempt status changed concurrently.")
        self._attempt = attempt

    def save_execution_result(self, task_id, attempt_id, output, *, status):
        if task_id != self._attempt.task_id or attempt_id != self._attempt.id:
            raise RuntimeError("Evaluation output identity mismatch.")
        if not isinstance(output, str) or len(output) > 1_000_000:
            raise ValueError("Evaluation output exceeds the bounded result limit.")
        self.output = output


class LiveHarnessEvaluationExecutor:
    """Execute real native harnesses through HarnessExecutionCoordinator.

    Routes are supplied explicitly per experiment variant. No routing policy is
    mutated and no automatic retry is attempted. Every run has a fresh ephemeral
    attempt identity and is bounded by a hard wall-clock timeout.
    """

    def __init__(
        self,
        *,
        fixtures: EvaluationFixtureRegistry,
        harness_registry,
        routes: Mapping[str, EvaluationRoute],
        poll_interval_seconds: float = 1.0,
        timeout_seconds: float = 1800.0,
        cancellation_grace_seconds: float = 30.0,
    ) -> None:
        if not isinstance(fixtures, EvaluationFixtureRegistry):
            raise TypeError("fixtures must be an EvaluationFixtureRegistry.")
        if not callable(getattr(harness_registry, "get_adapter", None)):
            raise TypeError("harness_registry must provide get_adapter().")
        if not isinstance(routes, Mapping) or not routes:
            raise ValueError("Explicit routes are required for every experiment variant.")
        if any(
            not isinstance(key, str) or not key.strip() or key != key.strip()
            or len(key) > 128 or any(ord(char) < 32 or ord(char) == 127 for char in key)
            or not isinstance(value, EvaluationRoute)
            for key, value in routes.items()
        ):
            raise ValueError("routes must map variant names to EvaluationRoute values.")
        if (
            isinstance(poll_interval_seconds, bool)
            or not isinstance(poll_interval_seconds, (int, float))
            or not isfinite(poll_interval_seconds) or poll_interval_seconds <= 0
        ):
            raise ValueError("poll_interval_seconds must be finite and positive.")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not isfinite(timeout_seconds) or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be finite and positive.")
        if (
            isinstance(cancellation_grace_seconds, bool)
            or not isinstance(cancellation_grace_seconds, (int, float))
            or not isfinite(cancellation_grace_seconds) or cancellation_grace_seconds <= 0
        ):
            raise ValueError("cancellation_grace_seconds must be finite and positive.")
        self._fixtures = fixtures
        self._registry = harness_registry
        self._routes = MappingProxyType(dict(routes))
        self._poll_interval = float(poll_interval_seconds)
        self._timeout = float(timeout_seconds)
        self._cancellation_grace = float(cancellation_grace_seconds)

    def validate_experiment(self, experiment: EvaluationExperiment) -> None:
        expected = {experiment.baseline_variant, *experiment.comparison_variants}
        if set(self._routes) != expected:
            raise ValueError("Configured native routes must cover exactly the experiment variants.")
        if tuple(sorted(self._fixtures.fingerprints)) != tuple(sorted(experiment.fixture_fingerprints)):
            raise ValueError("Local executable fixture fingerprints do not match the pinned experiment.")
        pinned_routes = dict(experiment.variant_fingerprints)
        actual_routes = {variant: route.fingerprint for variant, route in self._routes.items()}
        if pinned_routes != actual_routes:
            raise ValueError("Native route fingerprints do not match the experiment's pinned variant configurations.")
        if tuple(sorted(self._fixtures.workload_versions)) != tuple(sorted(experiment.workload_versions)):
            raise ValueError("Local fixture workload versions do not match the experiment.")

    def validate_workloads(self, workloads) -> None:
        """Preflight every workload/route privacy pairing before dispatch begins."""
        allowed_local_classes = {
            "synthetic", "public", "local_repository_metadata",
            "test_metadata_only", "documentation_metadata_only",
            "local_operational_metadata",
        }
        for workload in workloads:
            if workload.privacy_classification not in allowed_local_classes:
                raise ValueError("A workload privacy classification is not approved for native evaluation.")
            # This also confirms the exact workload object/version is pinned by
            # the fixture registry and that at least one fixture is available.
            self._fixtures.select(workload, "evaluation-preflight")
            if any(
                route.execution_mode != "local"
                for route in self._routes.values()
            ) and workload.privacy_classification not in {"synthetic", "public"}:
                raise ValueError("Private/local TrendScope fixtures require local-only routes for every variant.")

    def _cancel_and_wait(self, coordinator, task_id: str, attempt_id: str):
        try:
            coordinator.cancel(task_id, attempt_id)
        except Exception as exc:
            raise RuntimeError("Native evaluation cancellation could not be confirmed.") from exc
        deadline = time.monotonic() + self._cancellation_grace
        terminal = {
            "succeeded", "success", "completed", "failed", "error",
            "cancelled", "canceled", "interrupted",
        }
        while time.monotonic() < deadline:
            result = coordinator.poll(task_id, attempt_id, actor="evaluation")
            if str(getattr(result, "status", "")).lower() in terminal:
                return result
            time.sleep(min(self._poll_interval, max(0.0, deadline - time.monotonic())))
        raise RuntimeError(
            "Native evaluation cancellation was requested but execution remains unresolved. Inspect the native harness before retrying."
        )

    def __call__(
        self, workload: EvaluationWorkload, variant: str, task_id: str, run_id: str,
    ) -> EvaluationExecutionOutput:
        route = self._routes.get(variant)
        if route is None:
            raise ValueError("No explicit native harness route exists for this variant.")
        allowed_local_classes = {
            "synthetic", "public", "local_repository_metadata",
            "test_metadata_only", "documentation_metadata_only",
            "local_operational_metadata",
        }
        if workload.privacy_classification not in allowed_local_classes:
            raise ValueError("The workload privacy classification is not approved for native evaluation.")
        if route.execution_mode != "local" and workload.privacy_classification not in {"synthetic", "public"}:
            raise ValueError("Private/local TrendScope fixtures may only be sent to a local native harness.")
        fixture = self._fixtures.select(workload, task_id)
        attempt_id = f"eval-{run_id}"
        attempt = ExecutionAttempt(
            task_id=task_id,
            id=attempt_id,
            status=AttemptStatus.QUEUED,
            role_id="evaluation",
            harness_id=route.harness_id,
            model_id=route.model_id,
            metadata={},
        )
        repository = _EvaluationAttemptRepository(attempt)
        coordinator = HarnessExecutionCoordinator(
            repository=repository,
            registry=self._registry,
        )
        request = HarnessExecutionRequest(
            task_id=task_id,
            attempt_id=attempt_id,
            role_id="evaluation",
            prompt=fixture.prompt,
            context={name: text for name, text in fixture.context_files},
            model_id=route.model_id,
            metadata={"harness_id": route.harness_id, "evaluation_fixture_id": fixture.fixture_id},
        )
        started = time.monotonic()
        coordinator.start(request, actor="evaluation")
        deadline = started + self._timeout
        result = None
        terminal = {
            "succeeded", "success", "completed", "failed", "error",
            "cancelled", "canceled", "interrupted",
        }
        try:
            while time.monotonic() < deadline:
                result = coordinator.poll(task_id, attempt_id, actor="evaluation")
                if str(getattr(result, "status", "")).lower() in terminal:
                    break
                time.sleep(min(self._poll_interval, max(0.0, deadline - time.monotonic())))
        except KeyboardInterrupt:
            self._cancel_and_wait(coordinator, task_id, attempt_id)
            raise
        if result is None or str(getattr(result, "status", "")).lower() not in terminal:
            self._cancel_and_wait(coordinator, task_id, attempt_id)
            raise TimeoutError("Native evaluation exceeded its wall-clock budget and was cancelled.")
        elapsed_ms = (time.monotonic() - started) * 1000.0
        output = getattr(result, "output", "")
        if not isinstance(output, str) or len(output) > 1_000_000:
            raise ValueError("Native evaluation output must be text within the 1 MiB quality-evaluation limit.")
        raw_status = str(getattr(result, "status", "")).lower()
        if raw_status in {"succeeded", "success", "completed"}:
            outcome, failure = "succeeded", None
        elif raw_status in {"failed", "error"}:
            outcome = "failed"
            failure = "harness_execution_failed"
        elif raw_status in {"interrupted", "partial"}:
            outcome, failure = "partial", None
        else:
            outcome, failure = "cancelled", None
        metrics = TaskEvaluationMetrics(
            task_id=task_id,
            run_id=run_id,
            workload_id=workload.workload_id,
            dataset_version=workload.dataset_version,
            variant=variant,
            outcome=outcome,
            measured_at=datetime.now(timezone.utc),
            execution_mode=route.execution_mode,
            model_id=route.model_id,
            harness_id=route.harness_id,
            duration_ms=elapsed_ms,
            failure_category=failure,
        )
        # Raw result remains ephemeral and is available only to an explicitly
        # configured quality evaluator; the store receives metrics alone.
        return EvaluationExecutionOutput(metrics=metrics, execution_result=result)
