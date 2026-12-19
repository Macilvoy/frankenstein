"""Frankenstein command-line interface.

The CLI is intentionally a thin control surface over shared environment
services. Task submission and dashboard transport are added through the
shared application/control API rather than reimplemented here.
"""

from __future__ import annotations

import argparse
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path

from core.application import ApplicationRuntime, create_application
from core.environment import EnvironmentManager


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


def _dispatch(args: argparse.Namespace, environment: EnvironmentManager) -> int:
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

    return 2


def _interactive(environment: EnvironmentManager) -> int:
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
            print("Commands: status, services [list|start ID|stop ID], doctor, exit")
            print("Task submission is not yet connected to this CLI.")
            continue

        try:
            args = _build_parser().parse_args(shlex.split(line))
            code = _dispatch(args, environment)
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
            "Persistent orchestration is not configured; task execution "
            "commands remain unavailable until local database and credential "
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
            return _interactive(application.environment)
        return _dispatch(args, application.environment)
    except (KeyError, PermissionError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        application.close()


if __name__ == "__main__":
    raise SystemExit(main())
