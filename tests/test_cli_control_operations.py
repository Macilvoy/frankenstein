from __future__ import annotations

import pytest

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from core.policies.authorization import AuthenticatedPrincipal
from core.cli import _build_parser, _dispatch_control_operation

def _install_control_fakes(monkeypatch, captured):
    import core.cli as cli
    import core.control as control
    import core.control.recovery as recovery
    import integrations.windows_control_identity as identity

    monkeypatch.setattr(cli.os, "name", "nt")

    class Provider:
        issuer = "windows-local-process-token"
        provider_id = "windows-process-token"

        def resolve_current_principal(self):
            now = datetime.now(timezone.utc)
            return AuthenticatedPrincipal(
                issuer=self.issuer, subject="sid:S-1-5-21-100",
                provider_id=self.provider_id,
                authenticated_at=now - timedelta(seconds=1),
                expires_at=now + timedelta(seconds=30),
                authentication_method="windows-process-access-token",
                assurance_level="local-process-token",
            )

    class Store:
        def __init__(self, database):
            captured["database"] = database

    class Reconciler:
        def __init__(self, store, *, outcome_resolver):
            captured["reconciler_store"] = store
            captured["resolver"] = outcome_resolver

    class Api:
        def __init__(self, application, *, authorizer, operation_store, operation_reconciler):
            captured["api_application"] = application
            self.authorizer = authorizer
            captured["authorizer"] = authorizer
            captured["store"] = operation_store
            captured["reconciler"] = operation_reconciler

        @staticmethod
        def _plain(value):
            return value

        def dispatch(self, command):
            captured["command"] = command
            captured["authorized"] = self.authorizer(command)
            return SimpleNamespace(success=captured["authorized"], data={"accepted": True}, error=None)

    resolver = object()
    monkeypatch.setattr(control, "ControlApi", Api)
    monkeypatch.setattr(control, "PostgresControlStore", Store)
    monkeypatch.setattr(control, "ControlOperationReconciler", Reconciler)
    monkeypatch.setattr(identity, "WindowsProcessTokenPrincipalProvider", Provider)
    monkeypatch.setattr(recovery, "create_environment_operation_resolver_registry", lambda env: resolver)
    return resolver


def test_control_cli_dispatches_reconnect_through_authorized_shared_api(monkeypatch, capsys):
    captured = {}
    resolver = _install_control_fakes(monkeypatch, captured)
    application = SimpleNamespace(database_runtime=object(), environment=object())
    args = _build_parser().parse_args([
        "control", "operations", "reconnect", "op-123",
        "--after-sequence", "7", "--limit", "20",
    ])

    assert _dispatch_control_operation(args, application) == 0
    command = captured["command"]
    assert command.name == "operations.reconnect"
    assert command.actor == "sid:S-1-5-21-100"
    assert dict(command.payload) == {
        "operation_id": "op-123", "after_sequence": 7, "limit": 20,
    }
    assert captured["authorized"] is True
    assert captured["resolver"] is resolver
    assert '"accepted": true' in capsys.readouterr().out


def test_control_cli_mutation_is_allowlisted_only_with_explicit_confirmation(monkeypatch):
    captured = {}
    _install_control_fakes(monkeypatch, captured)
    application = SimpleNamespace(database_runtime=object(), environment=object())
    args = _build_parser().parse_args([
        "control", "operations", "cancel", "op-123", "--confirm",
    ])

    assert _dispatch_control_operation(args, application) == 0
    assert captured["command"].name == "operations.cancel"
    assert captured["command"].confirmed is True
    assert captured["authorized"] is True


def test_control_cli_fails_closed_when_windows_process_identity_cannot_be_read(monkeypatch):
    import pytest
    import integrations.windows_control_identity as identity

    captured = {}
    _install_control_fakes(monkeypatch, captured)

    class UnavailableProvider:
        issuer = "windows-local-process-token"
        provider_id = "windows-process-token"

        def resolve_current_principal(self):
            raise OSError("native token unavailable")

    monkeypatch.setattr(identity, "WindowsProcessTokenPrincipalProvider", UnavailableProvider)
    application = SimpleNamespace(database_runtime=object(), environment=object())
    args = _build_parser().parse_args(["control", "operations", "list"])

    with pytest.raises(RuntimeError, match="identity could not be established"):
        _dispatch_control_operation(args, application)


def test_control_cli_rejects_missing_database_runtime_before_identity_setup():
    import pytest

    args = _build_parser().parse_args(["control", "operations", "list"])
    with pytest.raises(RuntimeError, match="require configured PostgreSQL"):
        _dispatch_control_operation(args, SimpleNamespace(database_runtime=None))


@pytest.mark.parametrize("failure", [OSError("native token unavailable"), ValueError("invalid SID")])
def test_control_cli_fails_closed_for_all_identity_provider_failures(monkeypatch, failure):
    import integrations.windows_control_identity as identity

    captured = {}
    _install_control_fakes(monkeypatch, captured)

    class FailingProvider:
        issuer = "windows-local-process-token"
        provider_id = "windows-process-token"

        def resolve_current_principal(self):
            raise failure

    monkeypatch.setattr(identity, "WindowsProcessTokenPrincipalProvider", FailingProvider)
    application = SimpleNamespace(database_runtime=object(), environment=object())
    args = _build_parser().parse_args(["control", "operations", "list"])

    with pytest.raises(RuntimeError, match="identity could not be established") as error:
        _dispatch_control_operation(args, application)
    assert str(failure) not in str(error.value)
    assert "command" not in captured



def test_control_http_serve_parser_is_explicit_and_defaults_to_loopback_port():
    args = _build_parser().parse_args(["control", "serve"])
    assert args.command == "control"
    assert args.control_action == "serve"
    assert args.port == 8765

    custom = _build_parser().parse_args(["control", "serve", "--port", "9123"])
    assert custom.port == 9123
