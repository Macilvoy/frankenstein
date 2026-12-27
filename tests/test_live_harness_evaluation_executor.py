from datetime import datetime, timezone

from core.evaluation.contracts import EvaluationWorkload
from core.evaluation.fixtures import EvaluationFixture, EvaluationFixtureRegistry
from core.evaluation.live_executor import EvaluationRoute, LiveHarnessEvaluationExecutor
from integrations.contracts import HarnessExecution, HarnessExecutionResult


class _Adapter:
    identifier = "hermes"
    recovery_capabilities = frozenset()

    def inspect(self):
        return None

    def start(self, request):
        self.request = request
        return HarnessExecution(
            execution_id="native-eval-1",
            harness_id="hermes",
            task_id=request.task_id,
            attempt_id=request.attempt_id,
            status="running",
        )

    def get_result(self, execution_id):
        assert execution_id == "native-eval-1"
        return HarnessExecutionResult(
            execution_id=execution_id,
            status="succeeded",
            output="Evaluation output",
            finished_at=datetime.now(timezone.utc),
        )

    def cancel(self, execution_id):
        return None


class _Registry:
    def __init__(self):
        self.adapter = _Adapter()

    def get_adapter(self, harness_id):
        assert harness_id == "hermes"
        return self.adapter


def test_live_harness_executor_runs_fixture_through_native_adapter_contract():
    workload = EvaluationWorkload(
        workload_id="smoke",
        dataset_version="v1",
        category="implementation",
        expected_outcome="A native adapter returns a result.",
        acceptance_criteria=("Produces a result",),
        evaluation_method="deterministic",
        privacy_classification="synthetic",
    )
    fixture = EvaluationFixture(
        fixture_id="fixture-1",
        workload_id="smoke",
        dataset_version="v1",
        prompt="Return a short evaluation result.",
        context_files=(("README.md", "Local fixture context."),),
    )
    fixtures = EvaluationFixtureRegistry((workload,), (fixture,))
    registry = _Registry()
    executor = LiveHarnessEvaluationExecutor(
        fixtures=fixtures,
        harness_registry=registry,
        routes={"baseline": EvaluationRoute("hermes", "local/model")},
        poll_interval_seconds=0.001,
        timeout_seconds=1,
    )

    result = executor(workload, "baseline", "paired-task", "run-1")

    assert result.metrics.outcome == "succeeded"
    assert result.metrics.harness_id == "hermes"
    assert result.metrics.model_id == "local/model"
    assert result.metrics.duration_ms is not None
    assert result.execution_result.output == "Evaluation output"
    assert registry.adapter.request.prompt == fixture.prompt
    assert registry.adapter.request.context == {"README.md": "Local fixture context."}
    assert "Local fixture context." in registry.adapter.request.render_prompt()
    delivered = registry.adapter.request.prepare_native_delivery()
    assert delivered.context == {}
    assert delivered.metadata["frank_request_delivery_mode"] == "prompt_embedded_json"
    assert delivered.metadata["frank_request_delivery_sha256"]
    assert registry.adapter.request.metadata["evaluation_fixture_id"] == "fixture-1"


def test_live_harness_executor_requires_exact_variant_routes():
    workload = EvaluationWorkload(
        workload_id="smoke", dataset_version="v1", category="implementation",
        expected_outcome="A native adapter returns a result.",
        acceptance_criteria=("Produces a result",),
        evaluation_method="deterministic", privacy_classification="synthetic",
    )
    fixtures = EvaluationFixtureRegistry(
        (workload,),
        (EvaluationFixture("fixture-1", "smoke", "v1", "Prompt"),),
    )
    executor = LiveHarnessEvaluationExecutor(
        fixtures=fixtures,
        harness_registry=_Registry(),
        routes={"baseline": EvaluationRoute("hermes", "local/model")},
    )
    from core.evaluation.contracts import EvaluationExperiment
    experiment = EvaluationExperiment(
        experiment_id="exp-smoke",
        objective="Verify native execution.",
        hypothesis="A selected adapter can run a pinned fixture.",
        baseline_variant="baseline",
        comparison_variants=("candidate",),
        variant_fingerprints=(
            ("baseline", "a" * 64),
            ("candidate", "b" * 64),
        ),
        variable_under_test="model",
        control_conditions=("Same fixture",),
        workload_versions=(("smoke", "v1"),),
        metric_names=("duration_ms",),
        success_criteria=("Execution succeeds",),
        regression_criteria=("No execution failure",),
        max_runs=10,
        rollback_strategy="Keep baseline route.",
        created_at=datetime.now(timezone.utc),
        fixture_fingerprints=fixtures.fingerprints,
    )
    try:
        executor.validate_experiment(experiment)
    except ValueError as exc:
        assert "exactly" in str(exc)
    else:
        raise AssertionError("An incomplete variant route map must be rejected.")



def test_live_harness_executor_blocks_private_private_local_fixtures_on_cloud_routes():
    workload = EvaluationWorkload(
        workload_id="private-smoke", dataset_version="v1",
        category="implementation", expected_outcome="A native adapter returns a result.",
        acceptance_criteria=("Produces a result",),
        evaluation_method="human_review", privacy_classification="local_repository_metadata",
    )
    fixtures = EvaluationFixtureRegistry(
        (workload,),
        (EvaluationFixture("fixture-private", "private-smoke", "v1", "Private prompt"),),
    )
    executor = LiveHarnessEvaluationExecutor(
        fixtures=fixtures,
        harness_registry=_Registry(),
        routes={"baseline": EvaluationRoute("hermes", "local/model", "cloud")},
    )
    try:
        executor(workload, "baseline", "task-private", "run-private")
    except ValueError as exc:
        assert "only be sent to a local" in str(exc)
    else:
        raise AssertionError("Private local repository fixtures must not be sent to cloud routes.")



def test_live_harness_executor_rejects_route_configuration_drift():
    from core.evaluation.contracts import EvaluationExperiment

    workload = EvaluationWorkload(
        workload_id="smoke", dataset_version="v1", category="implementation",
        expected_outcome="A native adapter returns a result.",
        acceptance_criteria=("Produces a result",),
        evaluation_method="deterministic", privacy_classification="synthetic",
    )
    fixtures = EvaluationFixtureRegistry(
        (workload,),
        (EvaluationFixture("fixture-1", "smoke", "v1", "Prompt"),),
    )
    baseline = EvaluationRoute("hermes", "local/model")
    candidate = EvaluationRoute("omp", "local/other-model")
    executor = LiveHarnessEvaluationExecutor(
        fixtures=fixtures,
        harness_registry=_Registry(),
        routes={"baseline": baseline, "candidate": candidate},
    )
    experiment = EvaluationExperiment(
        experiment_id="exp-route-drift",
        objective="Verify route pinning.",
        hypothesis="Only the pinned native route can run.",
        baseline_variant="baseline",
        comparison_variants=("candidate",),
        variant_fingerprints=(
            ("baseline", baseline.fingerprint),
            ("candidate", "b" * 64),
        ),
        variable_under_test="model",
        control_conditions=("Same fixture",),
        workload_versions=(("smoke", "v1"),),
        metric_names=("duration_ms",),
        success_criteria=("Execution succeeds",),
        regression_criteria=("No execution failure",),
        max_runs=10,
        rollback_strategy="Keep the baseline route.",
        created_at=datetime.now(timezone.utc),
        fixture_fingerprints=fixtures.fingerprints,
    )
    try:
        executor.validate_experiment(experiment)
    except ValueError as exc:
        assert "route fingerprints" in str(exc)
    else:
        raise AssertionError("A route that differs from the experiment pin must be rejected.")



def test_live_harness_executor_preserves_ambiguous_native_dispatch_for_operator_reconciliation():
    from core.evaluation.service import NativeEvaluationUnresolvedError

    class AmbiguousAdapter(_Adapter):
        def start(self, request):
            raise RuntimeError("Native launch acknowledgement was lost.")

    class AmbiguousRegistry:
        def __init__(self):
            self.adapter = AmbiguousAdapter()

        def get_adapter(self, harness_id):
            return self.adapter

    workload = EvaluationWorkload(
        workload_id="ambiguous-smoke", dataset_version="v1",
        category="implementation", expected_outcome="A native adapter returns a result.",
        acceptance_criteria=("Produces a result",),
        evaluation_method="deterministic", privacy_classification="synthetic",
    )
    fixtures = EvaluationFixtureRegistry(
        (workload,),
        (EvaluationFixture("fixture-ambiguous", "ambiguous-smoke", "v1", "Prompt"),),
    )
    executor = LiveHarnessEvaluationExecutor(
        fixtures=fixtures,
        harness_registry=AmbiguousRegistry(),
        routes={"baseline": EvaluationRoute("hermes", "local/model")},
    )
    try:
        executor(workload, "baseline", "task-ambiguous", "run-ambiguous")
    except NativeEvaluationUnresolvedError as exc:
        assert "outcome is uncertain" in str(exc)
    else:
        raise AssertionError("Ambiguous native dispatch must remain unresolved, not be marked safely failed.")



def test_native_route_fingerprint_includes_explicit_cost_estimate():
    import pytest

    without_cost = EvaluationRoute("hermes", "local/model")
    with_cost = EvaluationRoute(
        "hermes", "local/model", estimated_cost_usd_per_run=0.0025,
    )
    assert without_cost.fingerprint != with_cost.fingerprint
    with pytest.raises(ValueError, match="finite and non-negative"):
        EvaluationRoute("hermes", "local/model", estimated_cost_usd_per_run=-0.01)
