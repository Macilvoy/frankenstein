"""Frankenstein command-line interface.

The CLI is a thin control surface over shared application services. It does
not implement task lifecycle, planning, or execution independently.
"""

from __future__ import annotations

import argparse
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path

from core.application import ApplicationRuntime, create_application
from core.environment import EnvironmentManager
from core.orchestrator.models import TaskRequest


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="frank",
        description="Frankenstein local-first AI orchestration platform.",
    )
    commands = parser.add_subparsers(dest="command")

    commands.add_parser("status", help="Show managed service status.")
    commands.add_parser("doctor", help="Inspect managed services and runtime health.")

    services = commands.add_parser("services", help="Inspect or operate managed services.")
    service_actions = services.add_subparsers(dest="service_action")
    service_actions.add_parser("list", help="List registered managed services.")
    for action in ("start", "stop"):
        action_parser = service_actions.add_parser(action, help=f"{action.title()} a managed service.")
        action_parser.add_argument("identifier", help="Registered service identifier.")

    tasks = commands.add_parser("task", help="Create or inspect orchestration tasks.")
    task_actions = tasks.add_subparsers(dest="task_action", required=True)
    submit = task_actions.add_parser("submit", help="Persist a new task request.")
    submit.add_argument("request", nargs="+", help="Task instruction.")
    submit.add_argument("--project", dest="project_id", help="Registered project identifier.")
    submit.add_argument("--checkout", dest="checkout_id", help="Registered checkout location UUID.")
    show = task_actions.add_parser("show", help="Show a persisted task.")
    show.add_argument("task_id", help="Task identifier.")

    return parser


def _print_services(environment: EnvironmentManager) -> int:
    services = environment.services.list_services()
    if not services:
        print("No managed services are registered.")
        return 0

    for spec in services:
        inspection = environment.services.inspect(spec.identifier)
        health = (
            "healthy" if inspection.healthy is True
            else "unhealthy" if inspection.healthy is False
            else "not checked"
        )
        print(
            f"{spec.identifier}: {inspection.state} "
            f"[{inspection.ownership}; {health}]"
        )
        if inspection.diagnostic:
            print(f"  {inspection.diagnostic}")
    return 0


def _print_task(task) -> None:
    status = getattr(task.status, "value", task.status)
    print(f"Task: {task.id}")
    print(f"Status: {status}")
    print(f"Version: {task.version}")
    print(f"Created: {task.created_at.isoformat()}")
    print(f"Request: {task.request.request}")


def _dispatch(
    args: argparse.Namespace,
    environment: EnvironmentManager,
    orchestration=None,
) -> int:
    if args.command in (None, "status"):
        return _print_services(environment)

    if args.command == "doctor":
        failures = []
        for spec in environment.services.list_services():
            inspection = environment.services.health_check(spec.identifier)
            print(f"{spec.identifier}: {inspection.state}")
            if inspection.diagnostic:
                print(f"  {inspection.diagnostic}")
            if inspection.state in {"degraded", "unhealthy", "failed"}:
                failures.append(spec.identifier)
        if failures:
            print("Health problems: " + ", ".join(failures), file=sys.stderr)
            return 1
        return 0

    if args.command == "services":
        action = args.service_action or "list"
        if action == "list":
            return _print_services(environment)
        if action == "start":
            result = environment.services.start(args.identifier)
            print(f"{result.identifier}: {result.state}")
            if result.diagnostic:
                print(result.diagnostic)
            return 0 if result.success else 1
        if action == "stop":
            result = environment.services.stop(args.identifier)
            print(f"{result.identifier}: {result.state}")
            if result.diagnostic:
                print(result.diagnostic)
            return 0 if result.success else 1

    if args.command == "task":
        if orchestration is None:
            raise RuntimeError(
                "Task operations are unavailable: persistent orchestration "
                "database configuration is not loaded."
            )
        if args.task_action == "submit":
            request = TaskRequest(
                request=" ".join(args.request),
                project_id=args.project_id,
                checkout_id=args.checkout_id,
            )
            task = orchestration.create_task(request)
            print(f"Task created: {task.id}")
            print(f"Status: {getattr(task.status, 'value', task.status)}")
            print("The request is persisted; execution has not been dispatched.")
            return 0
        if args.task_action == "show":
            _print_task(orchestration.get_task(args.task_id))
            return 0

    return 2


def _interactive(environment: EnvironmentManager, orchestration=None) -> int:
    print("Frankenstein")
    print("Local-first AI orchestration")
    print("Type 'help' for commands; 'exit' to quit.")
    while True:
        try:
            line = input("frank> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

        if not line:
            continue
        if line.casefold() in {"exit", "quit"}:
            return 0
        if line.casefold() in {"help", "?"}:
            print("Commands: status, services [list|start ID|stop ID], doctor")
            print("          task submit \"INSTRUCTION\" [--project ID] [--checkout UUID]")
            print("          task show TASK_ID, exit")
            continue

        try:
            args = _build_parser().parse_args(shlex.split(line))
            code = _dispatch(args, environment, orchestration)
            if code:
                print(f"Command failed (exit code {code}).", file=sys.stderr)
        except SystemExit as exc:
            if exc.code not in (0, None):
                print(f"Invalid command (exit code {exc.code}).", file=sys.stderr)
        except (KeyError, PermissionError, RuntimeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)


def _create_cli_application() -> ApplicationRuntime:
    """Compose the shared runtime and start configured required services."""
    config_root = Path(__file__).resolve().parents[1] / "config"
    required_configuration = (
        config_root / "orchestration-database.json",
        config_root / "credential-references.json",
        config_root / "credential-authorization-policy.json",
    )
    database_configured = all(path.is_file() for path in required_configuration)

    application = create_application(
        auto_activate_integrations=False,
        database_bootstrap_config_root=(config_root if database_configured else None),
    )
    try:
        application.start_required_services()
    except Exception:
        application.close()
        raise
    if not database_configured:
        application.diagnostics.append(
            "Persistent orchestration is not configured; task operations "
            "remain unavailable until local database and credential "
            "configuration is completed."
        )
    return application


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI command or interactive terminal session."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        application = _create_cli_application()
    except Exception as exc:
        print(
            f"Frankenstein startup failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1

    try:
        if args.command is None:
            if application.diagnostics:
                for diagnostic in application.diagnostics:
                    print(f"Notice: {diagnostic}")
            return _interactive(application.environment, getattr(application, "orchestration", None))
        return _dispatch(args, application.environment, getattr(application, "orchestration", None))
    except (KeyError, PermissionError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        application.close()


if __name__ == "__main__":
    raise SystemExit(main())
