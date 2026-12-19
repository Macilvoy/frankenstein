from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from core.cli import _build_parser, _dispatch, main
from core.orchestrator.models import TaskRecord, TaskRequest, TaskStatus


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
