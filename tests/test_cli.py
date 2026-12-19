from __future__ import annotations

from types import SimpleNamespace

from core.cli import _build_parser, _dispatch, main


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
