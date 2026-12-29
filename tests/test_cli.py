from __future__ import annotations
from pathlib import Path
import hashlib

from datetime import datetime, timezone
from types import SimpleNamespace

from core.cli import _build_parser, _dispatch, _write_artifact_export, main
from core.orchestrator.models import TaskRecord, TaskRequest, TaskStatus
from core.orchestrator.capabilities import CapabilityInventory, DiscoveredExecutionTarget
from core.orchestrator.service import TaskSubmission
from integrations.worker_host import WorkerHostResult
from integrations.contracts import (
    AvailabilityStatus, CapabilityEvidence, EvidenceStatus,
    ExecutionCompatibility, HarnessDescriptor, HarnessInspection, ModelDescriptor,
)


class StubServices:
    def __init__(self):
        self.started = []
        self.stopped = []

    def list_services(self):
        return (SimpleNamespace(identifier="postgresql"),)

    def inspect(self, identifier):
        return SimpleNamespace(
            identifier=identifier,
            state="stopped",
            ownership="frankenstein_managed",
            healthy=False,
            diagnostic="cluster stopped",
        )

    def health_check(self, identifier):
        return self.inspect(identifier)

    def start(self, identifier):
        self.started.append(identifier)
        return SimpleNamespace(
            identifier=identifier,
            success=True,
            state="ready",
            diagnostic="started",
        )

    def stop(self, identifier):
        self.stopped.append(identifier)
        return SimpleNamespace(
            identifier=identifier,
            success=True,
            state="stopped",
            diagnostic="stopped",
        )


def test_worker_run_defaults_to_on_demand_idle_exit():
    args = _build_parser().parse_args(["worker", "run", "--worker-id", "worker-test"])
    assert args.idle_timeout == 10.0
    assert args.persistent is False


def test_worker_run_can_explicitly_request_persistent_mode():
    args = _build_parser().parse_args([
        "worker", "run", "--worker-id", "worker-test", "--persistent",
    ])
    assert args.persistent is True


def test_cli_parses_project_create_command(tmp_path):
    args = _build_parser().parse_args([
        "project", "create", str(tmp_path / "demo"),
        "--id", "demo-project", "--name", "Demo Project",
        "--type", "python", "--harness", "hermes",
    ])
    assert args.command == "project"
    assert args.project_action == "create"
    assert args.project_id == "demo-project"
    assert args.project_type == "python"
    assert args.harness == "hermes"


def test_project_create_writes_metadata_and_registers_without_application_bootstrap(
    monkeypatch, tmp_path, capsys
):
    from core import cli

    calls = []
    class StubRegistry:
        def create_project(self, path, *, manifest, roles, resource_lock):
            calls.append((Path(path), manifest, roles, resource_lock))
            return SimpleNamespace(
                display_path=Path(path),
                location_id="location-123",
            )

    monkeypatch.setattr(cli, "ProjectLocationRegistry", StubRegistry)
    monkeypatch.setattr(
        cli, "_create_cli_application",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("project create must not start the application runtime")
        ),
    )

    checkout = tmp_path / "new-project"
    assert main([
        "project", "create", str(checkout),
        "--id", "new-project", "--name", "New Project",
        "--type", "generic", "--harness", "hermes",
    ]) == 0

    assert checkout.is_dir()
    assert len(calls) == 1
    path, manifest, roles, resource_lock = calls[0]
    assert path == checkout
    assert manifest["id"] == "new-project"
    assert manifest["name"] == "New Project"
    assert roles["roles"]["executor"]["harnesses"][0]["name"] == "hermes"
    assert resource_lock["resources"][0]["id"] == "core.safety-baseline"
    output = capsys.readouterr().out
    assert "Project created and checkout registered." in output
    assert "Location ID: location-123" in output


def test_project_create_preserves_existing_directory_contents_on_failure(
    monkeypatch, tmp_path
):
    from core import cli
    from core.projects.location_registry import ProjectLocationRegistryError

    class FailingRegistry:
        def create_project(self, *args, **kwargs):
            raise ProjectLocationRegistryError("registration rejected")

    monkeypatch.setattr(cli, "ProjectLocationRegistry", FailingRegistry)
    checkout = tmp_path / "existing"
    checkout.mkdir()
    existing_file = checkout / "README.md"
    existing_file.write_text("keep", encoding="utf-8")

    assert main([
        "project", "create", str(checkout), "--id", "demo-project",
    ]) == 1
    assert existing_file.read_text(encoding="utf-8") == "keep"


def test_cli_parses_service_start_command():
    args = _build_parser().parse_args(["services", "start", "postgresql"])
    assert args.command == "services"
    assert args.service_action == "start"
    assert args.identifier == "postgresql"


def test_cli_service_start_uses_environment_service_manager(capsys):
    services = StubServices()
    environment = SimpleNamespace(services=services)
    args = _build_parser().parse_args(["services", "start", "postgresql"])

    assert _dispatch(args, environment) == 0
    assert services.started == ["postgresql"]
    assert "postgresql: ready" in capsys.readouterr().out


def test_cli_status_reports_registered_service(capsys):
    environment = SimpleNamespace(services=StubServices())
    args = _build_parser().parse_args(["status"])

    assert _dispatch(args, environment) == 0
    output = capsys.readouterr().out
    assert "postgresql: stopped" in output
    assert "cluster stopped" in output


def test_cli_parses_task_submission_and_optional_project_scope():
    args = _build_parser().parse_args([
        "task", "submit", "Implement", "feature", "--project", "trendscope",
        "--checkout", "00000000-0000-0000-0000-000000000001",
    ])
    assert args.command == "task"
    assert args.task_action == "submit"
    assert args.request == ["Implement", "feature"]
    assert args.project_id == "trendscope"
    assert args.checkout_id == "00000000-0000-0000-0000-000000000001"


def test_cli_task_submission_persists_through_orchestration_service(capsys):
    created = []

    class StubOrchestration:
        def create_task(self, request):
            created.append(request)
            return TaskRecord(request=request)

    environment = SimpleNamespace(services=StubServices())
    args = _build_parser().parse_args([
        "task", "submit", "Build", "the", "dashboard",
        "--project", "trendscope",
    ])

    assert _dispatch(args, environment, StubOrchestration()) == 0
    output = capsys.readouterr().out
    assert "Task created:" in output
    assert "Status: created" in output
    assert "execution has not been dispatched" in output
    assert len(created) == 1
    assert created[0] == TaskRequest(
        request="Build the dashboard",
        project_id="trendscope",
    )


def test_cli_task_show_reads_authoritative_task_snapshot(capsys):
    task = TaskRecord(
        request=TaskRequest(request="Inspect current task"),
        status=TaskStatus.READY,
        created_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
        updated_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
    )

    class StubOrchestration:
        def get_task(self, task_id):
            assert task_id == task.id
            return task

    environment = SimpleNamespace(services=StubServices())
    args = _build_parser().parse_args(["task", "show", task.id])

    assert _dispatch(args, environment, StubOrchestration()) == 0
    output = capsys.readouterr().out
    assert f"Task: {task.id}" in output
    assert "Status: ready" in output
    assert "Request: Inspect current task" in output


def test_cli_task_progress_uses_authorized_orchestration_snapshot(capsys):
    task = TaskRecord(
        request=TaskRequest(request="Inspect task progress"),
        status=TaskStatus.EXECUTING,
        created_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
        updated_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
    )
    attempt = SimpleNamespace(
        id="attempt-1", status=SimpleNamespace(value="running"),
        harness_id="codex", model_id="qwen",
    )
    event = SimpleNamespace(
        sequence=4, event_type="execution.started",
        occurred_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
    )
    snapshot = SimpleNamespace(
        task=task, attempts=(attempt,), recent_events=(event,),
        succeeded_attempts=0, failed_attempts=0, running_attempts=1,
        queued_attempts=0, last_activity_at=event.occurred_at,
        latest_event_sequence=4,
    )
    calls = []

    class StubOrchestration:
        def get_task_progress(self, task_id, *, event_limit):
            calls.append((task_id, event_limit))
            return snapshot

    args = _build_parser().parse_args([
        "task", "progress", task.id, "--event-limit", "10",
    ])
    assert _dispatch(args, SimpleNamespace(services=StubServices()), StubOrchestration()) == 0
    output = capsys.readouterr().out
    assert calls == [(task.id, 10)]
    assert "Status: executing" in output
    assert "running=1" in output
    assert "harness=codex" in output
    assert "execution.started" in output


def test_cli_task_result_shows_only_persisted_safe_metadata(capsys):
    task = TaskRecord(
        request=TaskRequest(request="Inspect completed result"),
        status=TaskStatus.COMPLETED,
        created_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
        updated_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
    )
    attempt = SimpleNamespace(
        id="attempt-result", status=SimpleNamespace(value="succeeded"),
        harness_id="codex", model_id="qwen",
        started_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
        finished_at=datetime(2026, 12, 20, 0, 5, tzinfo=timezone.utc),
        failure_category=None,
        metadata={"native_output_path": "C:\\\\private\\\\secret.txt", "output": "must not leak"},
    )
    result = SimpleNamespace(attempt_id="attempt-result", output="safe redacted output")
    snapshot = SimpleNamespace(task=task, attempts=(attempt,), results=(result,))
    calls = []

    class StubOrchestration:
        def get_task_progress(self, task_id, *, event_limit):
            calls.append((task_id, event_limit))
            return snapshot

        def get_task_results(self, task_id):
            assert task_id == task.id
            return (result,)

    args = _build_parser().parse_args(["task", "result", task.id])
    assert _dispatch(args, SimpleNamespace(services=StubServices()), StubOrchestration()) == 0
    output = capsys.readouterr().out
    assert calls == [(task.id, 1)]
    assert "Outcome: completed" in output
    assert "Status: succeeded" in output
    assert "Harness: codex" in output
    assert "safe redacted output" in output
    assert "task artifacts TASK_ID ATTEMPT_ID" in output
    assert "private" not in output
    assert "must not leak" not in output


def test_cli_task_cancel_uses_versioned_audited_transition(capsys):
    task = TaskRecord(
        request=TaskRequest(request="Cancel stale validation task"),
        status=TaskStatus.READY,
        created_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
        updated_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
    )
    calls = []

    class StubOrchestration:
        def get_task(self, task_id):
            assert task_id == task.id
            return task

        def transition_task(self, task_id, target, *, expected_version, reason, actor):
            calls.append((task_id, target, expected_version, reason, actor))
            return TaskRecord(
                request=task.request,
                id=task.id,
                status=target,
                created_at=task.created_at,
                updated_at=task.updated_at,
                version=task.version + 1,
            )

    environment = SimpleNamespace(services=StubServices())
    args = _build_parser().parse_args([
        "task", "cancel", task.id, "--cancelled-by", "operator",
        "--reason", "Stale task lacks durable task-analysis approval evidence",
    ])

    assert _dispatch(args, environment, StubOrchestration()) == 0
    assert calls == [(
        task.id, TaskStatus.CANCELLED, task.version,
        "Stale task lacks durable task-analysis approval evidence", "operator",
    )]
    assert f"Task {task.id}: cancelled" in capsys.readouterr().out


def test_cli_task_ready_inspects_next_dispatch_candidate(capsys):
    task = TaskRecord(
        request=TaskRequest(request="Inspect queued task"),
        status=TaskStatus.READY,
        created_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
        updated_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
    )

    class StubOrchestration:
        def find_ready_task(self):
            return task

    environment = SimpleNamespace(services=StubServices())
    args = _build_parser().parse_args(["task", "ready"])

    assert _dispatch(args, environment, StubOrchestration()) == 0
    output = capsys.readouterr().out
    assert f"Task: {task.id}" in output
    assert "Status: ready" in output
    assert "Request: Inspect queued task" in output


def test_cli_task_commands_fail_closed_without_orchestration(capsys):
    environment = SimpleNamespace(services=StubServices())
    args = _build_parser().parse_args(["task", "submit", "Do", "work"])

    try:
        _dispatch(args, environment)
    except RuntimeError as exc:
        assert "persistent orchestration database" in str(exc)
    else:
        raise AssertionError("task submission must require configured orchestration")


def test_main_returns_service_failure(monkeypatch, capsys):
    class BrokenServices(StubServices):
        def start(self, identifier):
            return SimpleNamespace(
                identifier=identifier,
                success=False,
                state="degraded",
                diagnostic="startup failed",
            )

    class StubEnvironment:
        def __init__(self):
            self.services = BrokenServices()

    application = SimpleNamespace(
        environment=StubEnvironment(),
        diagnostics=[],
        close=lambda: None,
    )
    monkeypatch.setattr("core.cli._create_cli_application", lambda: application)
    assert main(["services", "start", "postgresql"]) == 1
    assert "startup failed" in capsys.readouterr().out


def test_cli_parses_explicit_task_preparation_options():
    args = _build_parser().parse_args([
        "task", "prepare", "task-123", "--approved-by", "reviewer",
        "--task-type", "implementation", "--require-capability", "coding",
        "--acceptance-criteria", "Tests pass",
    ])
    assert args.task_action == "prepare"
    assert args.task_id == "task-123"
    assert args.approved_by == "reviewer"
    assert args.require_capability == ["coding"]
    assert args.acceptance_criteria == ["Tests pass"]


def test_task_targets_are_discoverable_without_database(capsys):
    harness = HarnessInspection(
        descriptor=HarnessDescriptor(
            identifier="codex", display_name="Codex",
            availability=AvailabilityStatus.AVAILABLE,
            capabilities=(
                CapabilityEvidence(
                    "request_context_delivery", EvidenceStatus.VERIFIED,
                    source="frankenstein_native_request_renderer",
                ),
                CapabilityEvidence(
                    "native_tool_inventory", EvidenceStatus.UNKNOWN,
                    source="native_harness",
                ),
            ),
        ),
        availability=AvailabilityStatus.AVAILABLE,
    )
    model = ModelDescriptor(
        identifier="model-a", provider="local", context_window=8192,
    )
    target = DiscoveredExecutionTarget(
        harness=harness,
        model=model,
        compatibility=ExecutionCompatibility(
            harness_id="codex", model_id="model-a",
            provider_id="local", compatible=True,
        ),
        verified_capabilities=frozenset({"coding"}),
    )
    application = SimpleNamespace(
        discover_capabilities=lambda: CapabilityInventory(
            targets=(target,), harness_inspections=(harness,)
        )
    )
    args = _build_parser().parse_args(["task", "targets"])

    assert _dispatch(args, SimpleNamespace(services=StubServices()), application=application) == 0
    output = capsys.readouterr().out
    assert "codex/model-a" in output
    assert "coding" in output
    assert "adapter capability request_context_delivery: verified" in output
    assert "adapter capability native_tool_inventory: unknown" in output


def test_task_prepare_uses_explicit_approval_and_only_queues(tmp_path, capsys):
    task = TaskRecord(request=TaskRequest("Implement a feature"))
    harness = HarnessInspection(
        descriptor=HarnessDescriptor(
            identifier="codex", display_name="Codex",
            availability=AvailabilityStatus.AVAILABLE,
        ),
        availability=AvailabilityStatus.AVAILABLE,
    )
    model = ModelDescriptor(
        identifier="model-a", provider="local", context_window=8192,
    )
    inventory = CapabilityInventory(targets=(DiscoveredExecutionTarget(
        harness=harness,
        model=model,
        compatibility=ExecutionCompatibility(
            harness_id="codex", model_id="model-a",
            provider_id="local", compatible=True,
        ),
        verified_capabilities=frozenset({"coding"}),
    ),))
    config = tmp_path / "planning.json"
    config.write_text(
        '{"schema_version":1,"roles":[{"id":"coder","capabilities":["coding"]}],'
        '"routing_profiles":[{"harness_id":"codex","model_id":"model-a",'
        '"quality_score":0.8,"latency_seconds":2.0,"estimated_cost":0.0,"local":true}]}',
        encoding="utf-8",
    )

    calls = []
    class Coordinator:
        def analyze(self, task_id, *, expected_version, actor):
            calls.append(("analyze", task_id, expected_version, actor))
            return SimpleNamespace(task=SimpleNamespace(version=3), analysis=object())

        def approve(self, task_id, analysis, *, expected_version, approved_by,
                    task_type, required_capabilities, acceptance_criteria):
            calls.append(("approve", approved_by, task_type, required_capabilities, acceptance_criteria))
            return SimpleNamespace(task=SimpleNamespace(version=4), approval=object())

        def prepare(self, task_id, analysis, approval, *, expected_version, actor):
            calls.append(("prepare", expected_version, actor))
            return TaskSubmission(
                task=SimpleNamespace(id=task_id, status=TaskStatus.READY),
                plan=SimpleNamespace(
                    role=SimpleNamespace(role_id="coder"),
                    route=SimpleNamespace(selected=SimpleNamespace(
                        harness_id="codex", model_id="model-a",
                    )),
                ),
            )

    class Orchestration:
        def get_task(self, task_id):
            assert task_id == task.id
            return task

    class Application:
        def discover_capabilities(self):
            return inventory

        def create_task_preparation_coordinator(self, **kwargs):
            assert kwargs["analyzer"].__class__.__name__ == "ExplicitTaskAnalyzer"
            assert kwargs["routing_profiles"]
            assert kwargs["roles"]
            return Coordinator()

    args = _build_parser().parse_args([
        "task", "prepare", task.id, "--approved-by", "reviewer",
        "--task-type", "implementation", "--require-capability", "coding",
        "--acceptance-criteria", "Tests pass", "--config", str(config),
    ])
    assert _dispatch(
        args, SimpleNamespace(services=StubServices()),
        Orchestration(), Application(),
    ) == 0
    output = capsys.readouterr().out
    assert "Status: ready" in output
    assert "codex/model-a" in output
    assert "no harness has been dispatched" in output
    assert calls == [
        ("analyze", task.id, task.version, "reviewer"),
        ("approve", "reviewer", "implementation", ("coding",), ("Tests pass",)),
        ("prepare", 4, "reviewer"),
    ]


def test_cli_task_submission_preserves_structured_user_intent():
    created = []

    class StubOrchestration:
        def create_task(self, request):
            created.append(request)
            return TaskRecord(request=request)

    args = _build_parser().parse_args([
        "task", "submit", "Build", "the", "service",
        "--outcome", "A tested service",
        "--requirement", "Use PostgreSQL",
        "--criterion", "Tests pass",
        "--constraint", "Keep execution local",
        "--authorization-requirement", "project.read",
    ])

    assert _dispatch(
        args, SimpleNamespace(services=StubServices()), StubOrchestration(),
    ) == 0
    assert created[0] == TaskRequest(
        request="Build the service",
        intended_outcome="A tested service",
        explicit_requirements=("Use PostgreSQL",),
        acceptance_criteria=("Tests pass",),
        user_constraints=("Keep execution local",),
        authorization_requirements=("project.read",),
    )



def test_cli_parses_foreground_worker_options():
    args = _build_parser().parse_args([
        "worker", "run", "--worker-id", "frank-worker-01",
        "--poll-interval", "2.5", "--max-active-executions", "3",
        "--max-recoveries-per-cycle", "4",
        "--authorization-policy", "D:/deployment/task-policy.json",
        "--shutdown-timeout", "45",
    ])

    assert args.command == "worker"
    assert args.worker_action == "run"
    assert args.worker_id == "frank-worker-01"
    assert args.poll_interval == 2.5
    assert args.max_active_executions == 3
    assert args.max_recoveries_per_cycle == 4
    assert args.authorization_policy == Path("D:/deployment/task-policy.json")
    assert args.shutdown_timeout == 45.0


def test_cli_worker_run_uses_application_service_and_host(monkeypatch, capsys):
    service = object()
    calls = []

    class StubApplication:
        def create_worker_service(self, **kwargs):
            calls.append(kwargs)
            return service

    class StubHostResult:
        exit_code = 0
        snapshot = {"state": "stopped", "can_exit": True}
        shutdown_requested = True
        error = None

    class StubHost:
        def __init__(self, received):
            assert received is service

        def run(self, *, on_ready, on_status, should_stop, on_shutdown_overdue, shutdown_timeout_seconds):
            assert callable(on_status)
            assert callable(should_stop)
            assert callable(on_shutdown_overdue)
            assert shutdown_timeout_seconds == 60.0
            on_ready({"state": "running", "ready": True})
            return WorkerHostResult(
                exit_code=0,
                snapshot={"state": "stopped", "can_exit": True},
                shutdown_requested=True,
            )

    class StubPolicy:
        def policy_context(self, task, attempt, context_result):
            return {"deployment_worker": {"worker_id": "worker-test"}}

    monkeypatch.setattr(
        "core.cli.JsonTaskAuthorizationPolicy.from_file",
        lambda path, *, expected_worker_id: StubPolicy(),
    )
    monkeypatch.setattr("core.cli.WorkerHost", StubHost)
    args = _build_parser().parse_args([
        "worker", "run", "--worker-id", "worker-test",
        "--poll-interval", "2",
    ])

    result = _dispatch(
        args,
        SimpleNamespace(services=StubServices()),
        application=StubApplication(),
    )

    output = capsys.readouterr().out
    assert isinstance(result, WorkerHostResult)
    assert result.exit_code == 0
    assert calls == [{
        "worker_id": "worker-test",
        "poll_interval_seconds": 2.0,
        "max_active_executions": 1,
        "max_recoveries_per_cycle": 2,
        "max_consecutive_failures": 5,
        "maximum_backoff_seconds": 30.0,
        "idle_timeout_seconds": 10.0,
        "startup_recovery": None,
        "recover_before_ready": False,
    }]
    assert "On-demand mode: worker will exit after 10 idle seconds." in output
    assert "Worker ready:" in output
    assert "Worker stopped:" in output



def test_main_does_not_close_runtime_when_worker_did_not_drain(monkeypatch):
    closed = []

    class StubApplication:
        environment = SimpleNamespace(services=StubServices())
        diagnostics = []

        def create_worker_service(self, **kwargs):
            return object()

        def close(self):
            closed.append(True)

    class StubHost:
        def __init__(self, service):
            pass

        def run(self, *, on_ready, on_status, should_stop, on_shutdown_overdue, shutdown_timeout_seconds):
            assert callable(on_status)
            assert callable(should_stop)
            return WorkerHostResult(
                exit_code=1,
                snapshot={
                    "state": "failed",
                    "active_execution_count": 1,
                    "can_exit": False,
                },
                shutdown_requested=False,
                error="RuntimeError",
            )

    class StubPolicy:
        def policy_context(self, task, attempt, context_result):
            return {"deployment_worker": {"worker_id": "worker-test"}}

    monkeypatch.setattr("core.cli._create_cli_application", lambda _args=None: StubApplication())
    monkeypatch.setattr(
        "core.cli.JsonTaskAuthorizationPolicy.from_file",
        lambda path, *, expected_worker_id: StubPolicy(),
    )
    monkeypatch.setattr("core.cli.WorkerHost", StubHost)

    result = main(["worker", "run", "--worker-id", "worker-test"])

    assert result == 1
    assert closed == []



def test_cli_worker_rejects_invalid_policy_before_service_construction(monkeypatch):
    from core.policies.task_authorization import TaskAuthorizationPolicyError

    class StubApplication:
        authorization_evaluator = None
        policy_context_provider = None

        def create_worker_service(self, **kwargs):
            raise AssertionError("worker service must not be constructed")

    def reject_policy(path, *, expected_worker_id):
        raise TaskAuthorizationPolicyError("policy identity mismatch")

    monkeypatch.setattr(
        "core.cli.JsonTaskAuthorizationPolicy.from_file", reject_policy
    )
    args = _build_parser().parse_args([
        "worker", "run", "--worker-id", "worker-test",
        "--authorization-policy", "missing-policy.json",
    ])

    try:
        _dispatch(
            args,
            SimpleNamespace(services=StubServices()),
            application=StubApplication(),
        )
    except TaskAuthorizationPolicyError as exc:
        assert "identity mismatch" in str(exc)
    else:
        raise AssertionError("invalid authorization policy must block startup")


def test_cli_parses_durable_authorization_commands():
    approve = _build_parser().parse_args([
        "task", "authorize", "approve", "task-123", "--approved-by", "operator",
    ])
    reject = _build_parser().parse_args([
        "task", "authorize", "reject", "task-123",
        "--rejected-by", "operator", "--reason", "Not permitted",
    ])
    revoke = _build_parser().parse_args([
        "task", "authorize", "revoke", "task-123",
        "--revoked-by", "operator", "--reason", "Scope changed",
    ])
    assert (approve.authorization_action, approve.task_id) == ("approve", "task-123")
    assert (reject.authorization_action, reject.reason) == ("reject", "Not permitted")
    assert (revoke.authorization_action, revoke.reason) == ("revoke", "Scope changed")


def test_cli_authorization_approval_uses_pending_durable_request(capsys):
    from core.orchestrator.models import TaskEvent

    task = TaskRecord(
        request=TaskRequest(
            request="Publish release",
            authorization_requirements=("project.read", "external.publish"),
        ),
        status=TaskStatus.WAITING_FOR_APPROVAL,
        version=4,
    )
    request_event = TaskEvent(
        task_id=task.id,
        sequence=2,
        event_type="authorization.approval_requested",
        actor="worker",
        payload={
            "outcome": "requires_human_approval",
            "requirements": ["project.read", "external.publish"],
            "approval_required_requirements": ["external.publish"],
            "policy_reference": "deployment-policy-v1",
            "policy_context_fingerprint": "fingerprint-123",
        },
    )
    calls = []

    class StubOrchestration:
        def get_task(self, task_id):
            assert task_id == task.id
            return task

        def list_task_events(self, task_id, *, after_sequence=0, limit=100):
            return (request_event,)

        def approve_task(self, task_id, **kwargs):
            calls.append((task_id, kwargs))
            return task

    args = _build_parser().parse_args([
        "task", "authorize", "approve", task.id,
        "--approved-by", "human-reviewer", "--reason", "Reviewed",
    ])
    assert _dispatch(
        args, SimpleNamespace(services=StubServices()), StubOrchestration(),
    ) == 0
    assert calls == [(
        task.id,
        {
            "expected_version": 4,
            "approver_id": "human-reviewer",
            "requirements_covered": ("project.read", "external.publish"),
            "policy_reference": "deployment-policy-v1",
            "policy_context_fingerprint": "fingerprint-123",
            "reason": "Reviewed",
        },
    )]
    output = capsys.readouterr().out
    assert "Execution authorization approved" in output
    assert "worker revalidation" in output


def test_cli_authorization_rejects_without_pending_request(capsys):
    task = TaskRecord(
        request=TaskRequest(request="No pending approval"),
        status=TaskStatus.READY,
    )

    class StubOrchestration:
        def get_task(self, task_id):
            return task

        def list_task_events(self, task_id, *, after_sequence=0, limit=100):
            return ()

    args = _build_parser().parse_args([
        "task", "authorize", "reject", task.id,
        "--rejected-by", "reviewer", "--reason", "Not approved",
    ])
    try:
        _dispatch(args, SimpleNamespace(services=StubServices()), StubOrchestration())
    except ValueError as exc:
        assert "No durable execution-authorization request" in str(exc)
    else:
        raise AssertionError("rejection without a pending request must fail closed")


def test_cli_authorization_revocation_records_actor_and_reason(capsys):
    task = TaskRecord(request=TaskRequest(request="Revoke access"), version=2)
    calls = []

    class StubOrchestration:
        def get_task(self, task_id):
            return task

        def revoke_authorization(self, task_id, **kwargs):
            calls.append((task_id, kwargs))
            return task

    args = _build_parser().parse_args([
        "task", "authorize", "revoke", task.id,
        "--revoked-by", "security-operator", "--reason", "Policy changed",
    ])
    assert _dispatch(
        args, SimpleNamespace(services=StubServices()), StubOrchestration(),
    ) == 0
    assert calls == [(
        task.id,
        {
            "expected_version": 2,
            "actor": "security-operator",
            "reason": "Policy changed",
        },
    )]
    assert "authorization revoked" in capsys.readouterr().out



def test_cli_parses_worker_status():
    args = _build_parser().parse_args(["worker", "status", "--worker-id", "worker-a"])
    assert args.command == "worker"
    assert args.worker_action == "status"
    assert args.worker_id == "worker-a"
    diagnostic_args = _build_parser().parse_args([
        "worker", "diagnose", "--worker-id", "worker-a", "--json",
    ])
    assert diagnostic_args.worker_action == "diagnose"
    assert diagnostic_args.json is True


def test_worker_status_is_read_without_starting_application(monkeypatch, capsys):
    from integrations.worker_status import WorkerStatusStore

    monkeypatch.setattr(
        WorkerStatusStore,
        "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "worker_id": worker_id,
            "pid": 123,
            "heartbeat_age_seconds": 0.5,
            "heartbeat_stale": False,
            "process_alive": True,
            "service": {
                "state": "running", "ready": True,
                "last_recovery_outcome": "reattached",
                "deferred_recoveries": 1,
            },
            "health": {"worker": {"health": "available", "active_sessions": []}},
        }),
    )
    monkeypatch.setattr(
        "core.cli._create_cli_application",
        lambda: (_ for _ in ()).throw(AssertionError("application must not start")),
    )

    assert main(["worker", "status", "--worker-id", "worker-a"]) == 0
    output = capsys.readouterr().out
    assert "Status: running (healthy)" in output
    assert "PID: 123" in output
    assert "Recovery: reattached" in output
    assert "Recommended action:" in output


def test_worker_status_reports_cleanly_stopped_worker(monkeypatch, capsys):
    from integrations.worker_status import WorkerStatusStore

    monkeypatch.setattr(
        WorkerStatusStore,
        "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "worker_id": worker_id,
            "pid": 123,
            "heartbeat_age_seconds": 18.9,
            "heartbeat_stale": True,
            "process_alive": False,
            "service": {"state": "stopped"},
            "health": None,
        }),
    )
    assert main(["worker", "status", "--worker-id", "worker-a"]) == 0
    assert "Status: stopped" in capsys.readouterr().out


def test_worker_status_returns_failure_for_stale_record(monkeypatch, capsys):
    from integrations.worker_status import WorkerStatusStore

    monkeypatch.setattr(
        WorkerStatusStore,
        "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "worker_id": worker_id,
            "pid": 123,
            "heartbeat_age_seconds": 30.0,
            "heartbeat_stale": True,
            "process_alive": False,
            "service": {"state": "running"},
            "health": None,
        }),
    )
    assert main(["worker", "status", "--worker-id", "worker-a"]) == 1
    assert "Status: stale" in capsys.readouterr().out



def test_cli_parses_worker_stop_command():
    args = _build_parser().parse_args([
        "worker", "stop", "--worker-id", "worker-main",
    ])
    assert args.command == "worker"
    assert args.worker_action == "stop"
    assert args.worker_id == "worker-main"


def test_worker_stop_requests_graceful_shutdown_without_starting_runtime(monkeypatch, capsys):
    from integrations.worker_control import WorkerControlStore
    from integrations.worker_status import WorkerStatusStore

    requested = []
    monkeypatch.setattr(
        WorkerStatusStore,
        "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "service": {"state": "running"},
            "process_alive": True,
            "heartbeat_stale": False,
        }),
    )
    monkeypatch.setattr(
        WorkerControlStore,
        "request_stop",
        lambda self: requested.append(self.worker_id),
    )
    monkeypatch.setattr(
        "core.cli._create_cli_application",
        lambda: (_ for _ in ()).throw(AssertionError("runtime must not start")),
    )

    assert main(["worker", "stop", "--worker-id", "worker-main"]) == 0
    assert requested == ["worker-main"]
    assert "graceful shutdown requested" in capsys.readouterr().out


def test_cli_parses_worker_stop_wait_options():
    args = _build_parser().parse_args([
        "worker", "stop", "--worker-id", "worker-main",
        "--wait", "--timeout", "25", "--poll-interval", "0.2",
    ])
    assert args.wait is True
    assert args.timeout == 25
    assert args.poll_interval == 0.2


def test_worker_stop_validates_wait_bounds_before_requesting_stop(monkeypatch, capsys):
    from integrations.worker_control import WorkerControlStore
    from integrations.worker_status import WorkerStatusStore

    requested = []
    monkeypatch.setattr(
        WorkerStatusStore,
        "read",
        classmethod(lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("status must not be read before argument validation")
        )),
    )
    monkeypatch.setattr(
        WorkerControlStore,
        "request_stop",
        lambda self: requested.append(self.worker_id),
    )

    assert main([
        "worker", "stop", "--worker-id", "worker-main",
        "--wait", "--timeout", "0",
    ]) == 1
    assert requested == []
    assert "--timeout must be positive and finite" in capsys.readouterr().err


def test_worker_stop_wait_reports_confirmed_completion_without_runtime(monkeypatch, capsys):
    from integrations.worker_control import WorkerControlStore
    from integrations.worker_lifecycle import WorkerStopWaitResult
    from integrations.worker_status import WorkerStatusStore

    requested = []
    waited = []
    monkeypatch.setattr(
        WorkerStatusStore,
        "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "service": {"state": "running"},
            "process_alive": True,
            "heartbeat_stale": False,
        }),
    )
    monkeypatch.setattr(
        WorkerControlStore,
        "request_stop",
        lambda self: requested.append(self.worker_id),
    )
    monkeypatch.setattr(
        "integrations.windows_task_scheduler.WindowsTaskScheduler.disable",
        lambda self: None,
    )
    def wait(worker_id, *, timeout_seconds, poll_interval_seconds):
        waited.append((worker_id, timeout_seconds, poll_interval_seconds))
        return WorkerStopWaitResult("stopped", 1.25, "stopped")
    monkeypatch.setattr("integrations.worker_lifecycle.wait_for_worker_stop", wait)
    monkeypatch.setattr(
        "core.cli._create_cli_application",
        lambda: (_ for _ in ()).throw(AssertionError("runtime must not start")),
    )

    assert main([
        "worker", "stop", "--worker-id", "worker-main",
        "--wait", "--timeout", "25", "--poll-interval", "0.2",
    ]) == 0
    assert requested == ["worker-main"]
    assert waited == [("worker-main", 25.0, 0.2)]
    assert "stopped cleanly after 1.2s" in capsys.readouterr().out


def test_worker_stop_wait_returns_failure_when_shutdown_is_uncertain(monkeypatch, capsys):
    from integrations.worker_control import WorkerControlStore
    from integrations.worker_lifecycle import WorkerStopWaitResult
    from integrations.worker_status import WorkerStatusStore

    monkeypatch.setattr(
        WorkerStatusStore,
        "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "service": {"state": "running"},
            "process_alive": True,
            "heartbeat_stale": False,
        }),
    )
    monkeypatch.setattr(WorkerControlStore, "request_stop", lambda self: None)
    monkeypatch.setattr(
        "integrations.windows_task_scheduler.WindowsTaskScheduler.disable",
        lambda self: None,
    )
    monkeypatch.setattr(
        "integrations.worker_lifecycle.wait_for_worker_stop",
        lambda *args, **kwargs: WorkerStopWaitResult("timed_out", 60.0, "draining"),
    )

    assert main([
        "worker", "stop", "--worker-id", "worker-main", "--wait",
    ]) == 1
    captured = capsys.readouterr()
    assert "timed_out" in captured.err
    assert "no process was terminated" in captured.err


def test_worker_stop_refuses_stale_worker_without_control_request(monkeypatch, capsys):
    from integrations.worker_control import WorkerControlStore
    from integrations.worker_status import WorkerStatusStore

    requested = []
    monkeypatch.setattr(
        WorkerStatusStore,
        "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "service": {"state": "running"},
            "process_alive": True,
            "heartbeat_stale": True,
        }),
    )
    monkeypatch.setattr(
        WorkerControlStore,
        "request_stop",
        lambda self: requested.append(self.worker_id),
    )

    assert main(["worker", "stop", "--worker-id", "worker-main"]) == 1
    assert requested == []
    assert "stale heartbeat" in capsys.readouterr().err



def test_cli_parses_worker_start_wait_options():
    args = _build_parser().parse_args([
        "worker", "start", "--worker-id", "worker-a",
        "--wait", "--timeout", "25", "--poll-interval", "0.2",
    ])
    assert args.wait is True
    assert args.timeout == 25
    assert args.poll_interval == 0.2


def test_worker_start_wait_confirms_ready_without_runtime(monkeypatch, capsys):
    from integrations.worker_startup import WorkerStartWaitResult
    from integrations.windows_task_scheduler import WindowsTaskScheduler

    starts = []
    waited = []
    monkeypatch.setattr(WindowsTaskScheduler, "start", lambda self: starts.append(self.worker_id))
    def wait(
        worker_id, *, timeout_seconds, poll_interval_seconds,
        previous_pid=None, previous_started_at=None,
    ):
        waited.append((
            worker_id, timeout_seconds, poll_interval_seconds,
            previous_pid, previous_started_at,
        ))
        return WorkerStartWaitResult("ready", 1.25, "running")
    monkeypatch.setattr("integrations.worker_startup.wait_for_worker_ready", wait)
    monkeypatch.setattr(
        "core.cli._create_cli_application",
        lambda: (_ for _ in ()).throw(AssertionError("runtime must not start")),
    )

    assert main([
        "worker", "start", "--worker-id", "worker-a",
        "--wait", "--timeout", "25", "--poll-interval", "0.2",
    ]) == 0
    assert starts == ["worker-a"]
    assert waited == [("worker-a", 25.0, 0.2, None, None)]
    assert "ready after 1.2s" in capsys.readouterr().out


def test_worker_start_wait_captures_previous_worker_generation(monkeypatch, capsys):
    from integrations.worker_startup import WorkerStartWaitResult
    from integrations.worker_status import WorkerStatusStore
    from integrations.windows_task_scheduler import WindowsTaskScheduler

    observed = []
    monkeypatch.setattr(
        WorkerStatusStore, "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "pid": 4321, "started_at": "2026-12-25T17:00:00+00:00",
        }),
    )
    monkeypatch.setattr(WindowsTaskScheduler, "start", lambda self: None)
    def wait(worker_id, **kwargs):
        observed.append(kwargs)
        return WorkerStartWaitResult("ready", 0.1, "running")
    monkeypatch.setattr("integrations.worker_startup.wait_for_worker_ready", wait)

    assert main(["worker", "start", "--worker-id", "worker-a", "--wait"]) == 0
    assert observed == [{
        "timeout_seconds": 60.0,
        "poll_interval_seconds": 0.5,
        "previous_pid": 4321,
        "previous_started_at": "2026-12-25T17:00:00+00:00",
    }]
    capsys.readouterr()


def test_worker_start_wait_reports_timeout_without_stopping_scheduled_worker(monkeypatch, capsys):
    from integrations.worker_startup import WorkerStartWaitResult
    from integrations.windows_task_scheduler import WindowsTaskScheduler

    starts = []
    monkeypatch.setattr(WindowsTaskScheduler, "start", lambda self: starts.append(self.worker_id))
    monkeypatch.setattr(
        "integrations.worker_startup.wait_for_worker_ready",
        lambda *args, **kwargs: WorkerStartWaitResult("timed_out", 60.0, "starting"),
    )
    monkeypatch.setattr(
        "core.cli._create_cli_application",
        lambda: (_ for _ in ()).throw(AssertionError("runtime must not start")),
    )

    assert main(["worker", "start", "--worker-id", "worker-a", "--wait"]) == 1
    assert starts == ["worker-a"]
    captured = capsys.readouterr()
    assert "timed_out" in captured.err
    assert "not force-stopped" in captured.err


def test_worker_start_validates_wait_bounds_before_scheduler_action(monkeypatch, capsys):
    from integrations.windows_task_scheduler import WindowsTaskScheduler

    starts = []
    monkeypatch.setattr(WindowsTaskScheduler, "start", lambda self: starts.append(self.worker_id))
    assert main([
        "worker", "start", "--worker-id", "worker-a",
        "--wait", "--timeout", "0",
    ]) == 1
    assert starts == []
    assert "--timeout must be positive and finite" in capsys.readouterr().err


def test_cli_parses_scheduled_worker_lifecycle_commands():
    install = _build_parser().parse_args([
        "worker", "install", "--worker-id", "worker-a",
        "--authorization-policy", "D:/policy.json",
    ])
    start = _build_parser().parse_args(["worker", "start", "--worker-id", "worker-a"])
    status = _build_parser().parse_args([
        "worker", "scheduled-status", "--worker-id", "worker-a",
    ])
    uninstall = _build_parser().parse_args([
        "worker", "uninstall", "--worker-id", "worker-a",
    ])
    assert install.worker_action == "install"
    assert install.authorization_policy == Path("D:/policy.json")
    assert start.worker_action == "start"
    assert status.worker_action == "scheduled-status"
    assert uninstall.worker_action == "uninstall"


def test_worker_install_uses_scheduler_without_starting_application(monkeypatch, tmp_path, capsys):
    policy = tmp_path / "policy.json"
    policy.write_text("{}", encoding="utf-8")
    calls = []

    class StubScheduler:
        def __init__(self, worker_id, **kwargs):
            calls.append(("init", worker_id, kwargs))

        def install(self):
            calls.append(("install",))

    monkeypatch.setattr("integrations.windows_task_scheduler.WindowsTaskScheduler", StubScheduler)
    monkeypatch.setattr(
        "integrations.windows_supervisor_deployment.load_trusted_deployment_config",
        lambda path, **kwargs: SimpleNamespace(resolve_root=lambda root_id: object()),
    )
    monkeypatch.setattr(
        "core.cli._create_cli_application",
        lambda: (_ for _ in ()).throw(AssertionError("runtime must not start")),
    )
    assert main([
        "worker", "install", "--worker-id", "worker-a",
        "--authorization-policy", str(policy),
        "--supervisor-deployment-config", str(tmp_path / "supervisor.json"),
        "--supervisor-root-id", "root-a",
        "--supervisor-trusted-directory-volume-serial", "123",
        "--supervisor-trusted-directory-file-index", "456",
        "--supervisor-trusted-directory-dacl-sddl", "D:P(A;;FA;;;SY)",
        "--supervisor-trusted-file-dacl-sddl", "D:P(A;;FA;;;SY)",
    ]) == 0
    assert calls[0][0:2] == ("init", "worker-a")
    assert "--supervisor-deployment-config" in calls[0][2]["supervisor_options"]
    assert calls[-1] == ("install",)
    assert "no password is stored" in capsys.readouterr().out.casefold()



def test_cli_lists_task_artifacts_through_authorized_service(capsys):
    from integrations.artifacts import HarnessArtifact

    content = b"verified deliverable"
    artifact = HarnessArtifact.identify(
        "report.txt", "text/plain", len(content),
        hashlib.sha256(content).hexdigest(),
    )
    calls = []

    class Orchestration:
        def list_task_artifacts(self, task_id, attempt_id):
            calls.append((task_id, attempt_id))
            return (artifact,)

    args = _build_parser().parse_args([
        "task", "artifacts", "task-a", "attempt-a",
    ])
    assert _dispatch(
        args, SimpleNamespace(services=StubServices()), Orchestration(),
    ) == 0
    output = capsys.readouterr().out
    assert calls == [("task-a", "attempt-a")]
    assert artifact.artifact_id in output
    assert "report.txt" in output
    assert "text/plain" in output
    assert "native" not in output.lower()


def test_cli_exports_task_artifact_to_explicit_new_destination(tmp_path, capsys):
    from integrations.artifacts import HarnessArtifact

    content = b"verified deliverable"
    artifact = HarnessArtifact.identify(
        "report.txt", "text/plain", len(content),
        hashlib.sha256(content).hexdigest(),
    )
    destination = tmp_path / "exported-report.txt"
    calls = []

    class Orchestration:
        def get_task_artifact(self, task_id, attempt_id, artifact_id):
            calls.append((task_id, attempt_id, artifact_id))
            return artifact, content

    args = _build_parser().parse_args([
        "task", "artifact", "task-a", "attempt-a", artifact.artifact_id,
        "--output", str(destination),
    ])
    assert _dispatch(
        args, SimpleNamespace(services=StubServices()), Orchestration(),
    ) == 0
    assert calls == [("task-a", "attempt-a", artifact.artifact_id)]
    assert destination.read_bytes() == content
    assert "Exported report.txt" in capsys.readouterr().out


def test_artifact_export_refuses_to_overwrite_existing_file(tmp_path):
    destination = tmp_path / "existing.txt"
    destination.write_bytes(b"keep me")
    try:
        _write_artifact_export(destination, b"replacement")
    except ValueError as exc:
        assert "already exists" in str(exc)
    else:
        raise AssertionError("artifact export must not overwrite an existing file")
    assert destination.read_bytes() == b"keep me"


def test_artifact_export_rejects_symlinked_parent_directory(tmp_path):
    real_parent = tmp_path / "real"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked"
    try:
        linked_parent.symlink_to(real_parent, target_is_directory=True)
    except (OSError, NotImplementedError):
        return
    try:
        _write_artifact_export(linked_parent / "artifact.txt", b"data")
    except ValueError as exc:
        assert "symlinked" in str(exc)
    else:
        raise AssertionError("artifact export must reject a symlinked parent")
    assert not (real_parent / "artifact.txt").exists()


def test_cli_parses_task_artifact_commands():
    listing = _build_parser().parse_args([
        "task", "artifacts", "task-a", "attempt-a",
    ])
    export = _build_parser().parse_args([
        "task", "artifact", "task-a", "attempt-a", "artifact-a",
        "--output", "D:/exports/report.txt",
    ])
    assert (listing.task_action, listing.task_id, listing.attempt_id) == (
        "artifacts", "task-a", "attempt-a",
    )
    assert (export.task_action, export.artifact_id) == ("artifact", "artifact-a")
    assert export.output == Path("D:/exports/report.txt")

def test_worker_run_parses_and_serializes_installer_supervisor_trust():
    from core.cli import _supervisor_deployment_cli_options

    args = _build_parser().parse_args([
        "worker", "run", "--worker-id", "worker-a",
        "--supervisor-deployment-config", str(Path("C:/ProgramData/Frankenstein/supervisor.json")),
        "--supervisor-root-id", "root-a",
        "--supervisor-trusted-directory-volume-serial", "123",
        "--supervisor-trusted-directory-file-index", "456",
        "--supervisor-trusted-directory-dacl-sddl", "D:P(A;;FA;;;SY)",
        "--supervisor-trusted-file-dacl-sddl", "D:P(A;;FA;;;SY)",
    ])

    options = _supervisor_deployment_cli_options(args)
    assert options == (
        "--supervisor-deployment-config", str(Path("C:/ProgramData/Frankenstein/supervisor.json")),
        "--supervisor-root-id", "root-a",
        "--supervisor-trusted-directory-volume-serial", "123",
        "--supervisor-trusted-directory-file-index", "456",
        "--supervisor-trusted-directory-dacl-sddl", "D:P(A;;FA;;;SY)",
        "--supervisor-trusted-file-dacl-sddl", "D:P(A;;FA;;;SY)",
    )


def test_worker_run_rejects_partial_supervisor_trust_configuration():
    import pytest
    from core.cli import _supervisor_deployment_cli_options

    args = _build_parser().parse_args([
        "worker", "run", "--worker-id", "worker-a",
        "--supervisor-deployment-config", "C:/ProgramData/Frankenstein/supervisor.json",
    ])
    with pytest.raises(ValueError, match="all installer trust anchors"):
        _supervisor_deployment_cli_options(args)

def test_cli_application_composes_installed_supervisors_before_execution_coordinator(monkeypatch):
    from integrations.registry import build_default_harness_registry
    import core.cli as cli

    args = _build_parser().parse_args([
        "worker", "run", "--worker-id", "worker-a",
        "--supervisor-deployment-config", "C:/ProgramData/Frankenstein/supervisor.json",
        "--supervisor-root-id", "root-a",
        "--supervisor-trusted-directory-volume-serial", "123",
        "--supervisor-trusted-directory-file-index", "456",
        "--supervisor-trusted-directory-dacl-sddl", "D:P(A;;FA;;;SY)",
        "--supervisor-trusted-file-dacl-sddl", "D:P(A;;FA;;;SY)",
    ])
    database = object()
    registry = build_default_harness_registry()
    recovery = lambda: "recovered"
    captured = {}

    class Application:
        diagnostics = []

        def start_required_services(self):
            captured["services_started"] = True

        def close(self):
            pass

    def compose(**kwargs):
        captured["composition_kwargs"] = kwargs
        return SimpleNamespace(
            harness_registry=registry,
            startup_recovery=recovery,
        )

    monkeypatch.setattr(
        "integrations.windows_supervisor_deployment.load_trusted_deployment_config",
        lambda path, **kwargs: captured.setdefault("deployment", object()),
    )
    monkeypatch.setattr(
        "integrations.windows_supervisor_worker_composition.build_installed_windows_supervisor_worker_composition",
        compose,
    )

    def create_app(**kwargs):
        captured["application_kwargs"] = kwargs
        if kwargs["harness_registry_factory"] is not None:
            assert kwargs["harness_registry_factory"](database) is registry
        return Application()

    monkeypatch.setattr(cli, "create_application", create_app)
    application = cli._create_cli_application(args)

    assert application._windows_supervisor_startup_recovery is recovery
    assert application._windows_supervisor_recover_before_ready is True
    assert captured["composition_kwargs"]["database"] is database
    assert captured["composition_kwargs"]["worker_id"] == "worker-a"
    assert captured["composition_kwargs"]["root_id"] == "root-a"
    assert captured["services_started"] is True
def test_cli_application_passes_configured_global_resource_root(monkeypatch):
    import core.cli as cli

    configured_root = Path("C:/Frankenstein/global-resource-store")
    monkeypatch.setenv("FRANKENSTEIN_GLOBAL_RESOURCE_ROOT", str(configured_root))
    captured = {}

    class Application:
        diagnostics = []

        def start_required_services(self):
            pass

        def close(self):
            pass

    def create_app(**kwargs):
        captured.update(kwargs)
        return Application()

    monkeypatch.setattr(cli, "create_application", create_app)
    cli._create_cli_application()

    assert captured["global_resource_root"] == configured_root


def test_default_global_resource_root_uses_platform_data_location(monkeypatch):
    import core.cli as cli

    monkeypatch.delenv("FRANKENSTEIN_GLOBAL_RESOURCE_ROOT", raising=False)
    if cli.os.name == "nt":
        monkeypatch.setenv("LOCALAPPDATA", "C:/Users/test/AppData/Local")
        expected = Path("C:/Users/test/AppData/Local/Frankenstein/resources/global")
    else:
        monkeypatch.setenv("XDG_DATA_HOME", "/tmp/test-xdg-data")
        expected = Path("/tmp/test-xdg-data/Frankenstein/resources/global")

    assert cli._default_global_resource_root() == expected


def test_worker_provision_supervisor_parses_explicit_root_id():
    args = _build_parser().parse_args([
        "worker", "provision-supervisor", "--root-id", "frankenstein-worker-01",
    ])
    assert args.command == "worker"
    assert args.worker_action == "provision-supervisor"
    assert args.root_id == "frankenstein-worker-01"


def test_cli_parses_environment_inspection_and_installation_commands():
    parser = _build_parser()
    inspect = parser.parse_args(["environment", "inspect"])
    plan = parser.parse_args(["environment", "plan", "hindsight"])
    install = parser.parse_args([
        "environment", "install", "hindsight", "--offline",
        "--wheelhouse", "C:/packages/wheels",
    ])

    assert (inspect.command, inspect.environment_action) == ("environment", "inspect")
    assert plan.integrations == ["hindsight"]
    assert install.integrations == ["hindsight"]
    assert install.offline is True
    assert install.wheelhouse == Path("C:/packages/wheels")


def test_cli_environment_inspect_uses_application_snapshot(capsys):
    snapshot = SimpleNamespace(
        dependencies=(), integrations=(), services=(), closed=False,
    )
    calls = []

    class Application:
        def inspect_environment(self):
            calls.append("inspect")
            return snapshot

    args = _build_parser().parse_args(["environment", "inspect"])
    environment = SimpleNamespace(diagnose_environment=lambda: None)

    assert _dispatch(args, environment, application=Application()) == 0
    assert calls == ["inspect"]
    assert '"closed": false' in capsys.readouterr().out


def test_cli_environment_plan_is_read_only(capsys):
    calls = []

    class Environment:
        def plan_installation(self, identifiers):
            calls.append(("plan", identifiers))
            return ({"integration": "hindsight", "action": "reuse"},)

        def ensure_integrations(self, *args, **kwargs):
            raise AssertionError("planning must not install dependencies")

    args = _build_parser().parse_args(["environment", "plan", "hindsight"])
    assert _dispatch(args, Environment()) == 0
    assert calls == [("plan", ["hindsight"])]
    assert '"action": "reuse"' in capsys.readouterr().out


def test_cli_environment_install_returns_failure_for_partial_installation(capsys):
    calls = []

    class Environment:
        def ensure_integrations(self, identifiers, *, wheelhouse, offline):
            calls.append((identifiers, wheelhouse, offline))
            return ({"integration": "hindsight", "success": False, "status": "failed"},)

    args = _build_parser().parse_args([
        "environment", "install", "hindsight", "--offline",
    ])
    assert _dispatch(args, Environment()) == 1
    assert calls == [(["hindsight"], None, True)]
    assert '"status": "failed"' in capsys.readouterr().out


def test_cli_service_start_uses_application_boundary(capsys):
    calls = []
    result = SimpleNamespace(identifier="postgresql", success=True, state="ready", diagnostic="started")
    inspection = SimpleNamespace(state="ready", diagnostic="healthy")

    class Application:
        def start_managed_service(self, identifier):
            calls.append(identifier)
            return result, inspection

    args = _build_parser().parse_args(["services", "start", "postgresql"])
    assert _dispatch(args, SimpleNamespace(services=StubServices()), application=Application()) == 0
    assert calls == ["postgresql"]
    output = capsys.readouterr().out
    assert "postgresql: ready" in output
    assert "healthy" in output


def test_cli_environment_install_delegates_to_application_boundary(capsys):
    calls = []

    class Application:
        def ensure_integrations(self, identifiers, *, wheelhouse, offline):
            calls.append((identifiers, wheelhouse, offline))
            return ({"integration": "hindsight", "success": True, "status": "ready"},)

    args = _build_parser().parse_args(["environment", "install", "hindsight"])
    assert _dispatch(args, SimpleNamespace(), application=Application()) == 0
    assert calls == [(["hindsight"], None, False)]
    assert '"status": "ready"' in capsys.readouterr().out


def test_cli_parses_bounded_service_recovery():
    args = _build_parser().parse_args([
        "services", "recover", "postgresql", "--attempts", "3",
    ])
    assert args.command == "services"
    assert args.service_action == "recover"
    assert args.identifier == "postgresql"
    assert args.attempts == 3


def test_cli_parses_control_operation_inspection_reconnect_and_mutations():
    parser = _build_parser()
    listed = parser.parse_args(["control", "operations", "list", "--state", "running", "--limit", "25"])
    inspected = parser.parse_args(["control", "operations", "get", "op-123"])
    events = parser.parse_args(["control", "operations", "events", "op-123", "--after-sequence", "4"])
    reconnect = parser.parse_args(["control", "operations", "reconnect", "op-123", "--limit", "50"])
    cancelled = parser.parse_args(["control", "operations", "cancel", "op-123", "--confirm"])
    reconciled = parser.parse_args(["control", "operations", "reconcile", "op-123", "--confirm"])

    assert (listed.command, listed.control_action, listed.operation_action) == ("control", "operations", "list")
    assert (listed.state, listed.limit) == ("running", 25)
    assert inspected.operation_id == "op-123"
    assert (events.after_sequence, events.limit) == (4, 100)
    assert reconnect.limit == 50
    assert cancelled.confirm is True
    assert reconciled.confirm is True


def test_cli_requires_explicit_confirmation_for_control_mutations():
    import pytest

    parser = _build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["control", "operations", "cancel", "op-123"])
    with pytest.raises(SystemExit):
        parser.parse_args(["control", "operations", "reconcile", "op-123"])


def test_cli_authorization_rejection_uses_pending_request(capsys):
    from core.orchestrator.models import TaskEvent

    task = TaskRecord(
        request=TaskRequest(
            request="Publish release",
            authorization_requirements=("external.publish",),
        ),
        status=TaskStatus.WAITING_FOR_APPROVAL,
        version=3,
    )
    request_event = TaskEvent(
        task_id=task.id,
        sequence=1,
        event_type="authorization.approval_requested",
        actor="worker",
        payload={
            "outcome": "requires_human_approval",
            "requirements": ["external.publish"],
            "approval_required_requirements": ["external.publish"],
            "policy_reference": "deployment-policy-v1",
            "policy_context_fingerprint": "fingerprint-456",
        },
    )
    calls = []

    class StubOrchestration:
        def get_task(self, task_id):
            return task

        def list_task_events(self, task_id, *, after_sequence=0, limit=100):
            return (request_event,)

        def reject_task(self, task_id, **kwargs):
            calls.append((task_id, kwargs))
            return task

    args = _build_parser().parse_args([
        "task", "authorize", "reject", task.id,
        "--rejected-by", "human-reviewer", "--reason", "External publish is not approved",
    ])
    assert _dispatch(
        args, SimpleNamespace(services=StubServices()), StubOrchestration(),
    ) == 0
    assert calls == [(
        task.id,
        {
            "expected_version": 3,
            "approver_id": "human-reviewer",
            "requirements_rejected": ("external.publish",),
            "policy_reference": "deployment-policy-v1",
            "policy_context_fingerprint": "fingerprint-456",
            "reason": "External publish is not approved",
        },
    )]
    assert "Execution authorization rejected" in capsys.readouterr().out


def test_cli_task_events_uses_authorized_service_history(capsys):
    from core.orchestrator.models import TaskEvent

    task = TaskRecord(request=TaskRequest(request="Inspect events"))
    event = TaskEvent(
        task_id=task.id,
        sequence=1,
        event_type="authorization.approval_requested",
        actor="worker",
        payload={"requirements": ["external.publish"]},
    )
    calls = []

    class StubOrchestration:
        def list_task_events(self, task_id, *, after_sequence=0, limit=100):
            calls.append((task_id, after_sequence, limit))
            return (event,)

    args = _build_parser().parse_args([
        "task", "events", task.id, "--after-sequence", "0", "--limit", "25",
    ])
    assert _dispatch(
        args, SimpleNamespace(services=StubServices()), StubOrchestration(),
    ) == 0
    assert calls == [(task.id, 0, 25)]
    output = capsys.readouterr().out
    assert "authorization.approval_requested" in output
    assert "external.publish" in output


def test_worker_diagnose_emits_structured_json_without_starting_application(monkeypatch, capsys):
    import json
    from integrations.worker_status import WorkerStatusStore

    monkeypatch.setattr(
        WorkerStatusStore,
        "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "worker_id": worker_id,
            "pid": 123,
            "heartbeat_age_seconds": 2.0,
            "heartbeat_stale": False,
            "process_alive": True,
            "service": {
                "state": "running", "ready": True,
                "last_recovery_outcome": "deferred",
                "last_recovery_error_type": "HarnessWorkerError",
                "last_recovery_error": "Persisted execution requires manual reconciliation.",
                "deferred_recoveries": 2,
                "recovery_deferred": True,
                "last_recovery_at": "2026-12-25T10:00:00+00:00",
            },
            "health": {"worker": {"active_sessions": []}},
        }),
    )
    monkeypatch.setattr(
        "core.cli._create_cli_application",
        lambda: (_ for _ in ()).throw(AssertionError("application must not start")),
    )

    assert main(["worker", "diagnose", "--worker-id", "worker-a", "--json"]) == 1
    diagnostic = json.loads(capsys.readouterr().out)
    assert diagnostic["severity"] == "warning"
    assert diagnostic["recovery"]["outcome"] == "deferred"
    assert diagnostic["recovery"]["error_type"] == "HarnessWorkerError"
    assert diagnostic["recovery"]["error"] == (
        "Persisted execution requires manual reconciliation."
    )


def test_worker_diagnose_missing_record_gives_safe_next_step(monkeypatch, capsys):
    import json
    from integrations.worker_status import WorkerStatusStore

    monkeypatch.setattr(
        WorkerStatusStore, "read",
        classmethod(lambda cls, worker_id, directory=None: None),
    )
    assert main(["worker", "diagnose", "--worker-id", "worker-missing", "--json"]) == 1
    diagnostic = json.loads(capsys.readouterr().out)
    assert diagnostic["status"] == "unknown"
    assert "not evidence that native executions stopped" in diagnostic["recommended_action"]


def test_worker_stop_does_not_report_stopped_while_process_is_alive(monkeypatch, capsys):
    from integrations.worker_status import WorkerStatusStore
    monkeypatch.setattr(
        WorkerStatusStore, "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "service": {"state": "stopped", "can_exit": True},
            "process_alive": True, "heartbeat_stale": False,
        }),
    )
    assert main(["worker", "stop", "--worker-id", "worker-main"]) == 1
    captured = capsys.readouterr()
    assert "process is still alive" in captured.err
    assert "use --wait" in captured.err


def test_worker_stop_waits_for_exit_when_service_already_reports_stopped(monkeypatch, capsys):
    from integrations.worker_lifecycle import WorkerStopWaitResult
    from integrations.worker_status import WorkerStatusStore
    from integrations.worker_control import WorkerControlStore
    requested, waited = [], []
    monkeypatch.setattr(
        WorkerStatusStore, "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "service": {"state": "stopped", "can_exit": True},
            "process_alive": True, "heartbeat_stale": False,
        }),
    )
    monkeypatch.setattr(WorkerControlStore, "request_stop", lambda self: requested.append(self.worker_id))
    def wait(worker_id, *, timeout_seconds, poll_interval_seconds):
        waited.append((worker_id, timeout_seconds, poll_interval_seconds))
        return WorkerStopWaitResult("stopped", 0.5, "stopped")
    monkeypatch.setattr("integrations.worker_lifecycle.wait_for_worker_stop", wait)
    assert main([
        "worker", "stop", "--worker-id", "worker-main",
        "--wait", "--timeout", "10", "--poll-interval", "0.1",
    ]) == 0
    assert requested == []
    assert waited == [("worker-main", 10.0, 0.1)]
    output = capsys.readouterr().out
    assert "already reports stopped" in output
    assert "stopped cleanly after 0.5s" in output


def test_worker_stop_reports_already_stopped_only_after_process_exit(monkeypatch, capsys):
    from integrations.worker_status import WorkerStatusStore
    monkeypatch.setattr(
        WorkerStatusStore, "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "service": {"state": "stopped", "can_exit": True},
            "process_alive": False, "heartbeat_stale": False,
        }),
    )
    assert main(["worker", "stop", "--worker-id", "worker-main"]) == 0
    assert "process exit confirmed" in capsys.readouterr().out


def test_worker_stop_does_not_accept_process_exit_without_can_exit(monkeypatch, capsys):
    from integrations.worker_status import WorkerStatusStore
    monkeypatch.setattr(
        WorkerStatusStore, "read",
        classmethod(lambda cls, worker_id, directory=None: {
            "service": {"state": "stopped", "can_exit": False},
            "process_alive": False, "heartbeat_stale": False,
        }),
    )
    assert main(["worker", "stop", "--worker-id", "worker-main"]) == 1
    assert "did not confirm a clean shutdown" in capsys.readouterr().err


def test_services_list_does_not_bootstrap_application_or_start_postgresql(monkeypatch, capsys):
    from core import cli

    calls = []
    closed = []

    class ReadOnlyServices:
        def list_services(self):
            return (SimpleNamespace(identifier="postgresql"),)

        def inspect(self, identifier):
            calls.append(identifier)
            return SimpleNamespace(
                state="ready",
                ownership="frankenstein_managed",
                healthy=True,
                diagnostic="Managed PostgreSQL cluster is running and ready.",
            )

    class ReadOnlyEnvironment:
        services = ReadOnlyServices()

        def close(self):
            closed.append(True)

    monkeypatch.setattr(cli, "EnvironmentManager", ReadOnlyEnvironment)
    monkeypatch.setattr(
        cli,
        "_create_cli_application",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("services list must not create the application runtime")
        ),
    )

    assert cli.main(["services", "list"]) == 0
    assert calls == ["postgresql"]
    assert closed == [True]
    output = capsys.readouterr().out
    assert "postgresql: ready" in output
    assert "Managed PostgreSQL cluster is running and ready." in output


def test_doctor_does_not_bootstrap_application_or_start_postgresql(monkeypatch):
    from core import cli

    inspections = ()
    closed = []
    class ReadOnlyServices:
        def diagnose_services(self):
            return inspections

    class ReadOnlyEnvironment:
        services = ReadOnlyServices()
        def close(self):
            closed.append(True)

    monkeypatch.setattr(cli, "EnvironmentManager", ReadOnlyEnvironment)
    monkeypatch.setattr(
        cli, "_create_cli_application",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("doctor must not create the application runtime")
        ),
    )

    assert cli.main(["doctor"]) == 0
    assert closed == [True]


def test_environment_plan_does_not_bootstrap_application_or_start_postgresql(monkeypatch, capsys):
    from core import cli

    calls = []
    closed = []

    class ReadOnlyEnvironment:
        def plan_installation(self, identifiers):
            calls.append(identifiers)
            return ({"integration": "hindsight", "action": "inspect_dependencies"},)

        def close(self):
            closed.append(True)

    monkeypatch.setattr(cli, "EnvironmentManager", ReadOnlyEnvironment)
    monkeypatch.setattr(
        cli, "_create_cli_application",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("environment plan must not create the application runtime")
        ),
    )

    assert cli.main(["environment", "plan", "hindsight"]) == 0
    assert calls == [["hindsight"]]
    assert closed == [True]
    assert '"integration": "hindsight"' in capsys.readouterr().out
