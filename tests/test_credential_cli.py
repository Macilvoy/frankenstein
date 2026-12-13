from pathlib import Path

import pytest

from core.credentials import cli


def test_validate_policy_success(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(
        cli, "load_credential_policies", lambda path: {"loaded": True}
    )

    result = cli.main(["validate-policy", "--policy", str(tmp_path / "policy.yaml")])

    assert result == 0
    assert "policy is valid" in capsys.readouterr().out


def test_validate_policy_failure_is_reported(monkeypatch, capsys, tmp_path):
    def fail(path):
        raise cli.CredentialAuthorizationError("invalid policy")

    monkeypatch.setattr(cli, "load_credential_policies", fail)

    result = cli.main(["validate-policy", "--policy", str(tmp_path / "policy.yaml")])

    assert result == 1
    assert "invalid policy" in capsys.readouterr().out


def test_validate_retention_success(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(
        cli, "load_retention_policy", lambda path: {"archive_after_days": 90}
    )

    result = cli.main([
        "validate-retention", "--policy", str(tmp_path / "retention.yaml")
    ])

    assert result == 0
    assert "retention policy is valid" in capsys.readouterr().out


def test_archive_audit_uses_explicit_scope_and_reports_count(
    monkeypatch, capsys, tmp_path
):
    policy_path = tmp_path / "retention.yaml"
    audit_dir = tmp_path / "audit"
    calls = {}

    monkeypatch.setattr(
        cli, "load_retention_policy", lambda path: {"archive_after_days": 90}
    )

    class FakeStorage:
        def __init__(self, directory, *, scope, owner_id=None):
            calls["directory"] = directory
            calls["scope"] = scope
            calls["owner_id"] = owner_id

    def archive(storage, policy):
        calls["storage"] = storage
        calls["policy"] = policy
        return ("event-1", "event-2")

    monkeypatch.setattr(cli, "CredentialAuditStorage", FakeStorage)
    monkeypatch.setattr(cli, "archive_eligible_audit_events", archive)

    result = cli.main([
        "archive-audit",
        "--policy", str(policy_path),
        "--audit-dir", str(audit_dir),
        "--scope", "project",
        "--owner-id", "project-1",
    ])

    assert result == 0
    assert calls["directory"] == audit_dir
    assert calls["scope"] == "project"
    assert calls["owner_id"] == "project-1"
    assert calls["policy"] == {"archive_after_days": 90}
    assert "Archived 2 audit event(s)." in capsys.readouterr().out


def test_archive_project_requires_owner(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cli, "load_retention_policy", lambda path: {"archive_after_days": 90}
    )

    with pytest.raises(SystemExit) as exc:
        cli.main([
            "archive-audit",
            "--policy", str(tmp_path / "retention.yaml"),
            "--audit-dir", str(tmp_path / "audit"),
            "--scope", "project",
        ])

    assert exc.value.code == 2


def test_archive_global_rejects_owner(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cli, "load_retention_policy", lambda path: {"archive_after_days": 90}
    )

    with pytest.raises(SystemExit) as exc:
        cli.main([
            "archive-audit",
            "--policy", str(tmp_path / "retention.yaml"),
            "--audit-dir", str(tmp_path / "audit"),
            "--scope", "user-global",
            "--owner-id", "unexpected",
        ])

    assert exc.value.code == 2


def test_archive_failure_is_reported(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(
        cli, "load_retention_policy", lambda path: {"archive_after_days": 90}
    )

    class FakeStorage:
        def __init__(self, directory, *, scope, owner_id=None):
            pass

    def fail(storage, policy):
        raise cli.CredentialAuditRetentionError("archival failed safely")

    monkeypatch.setattr(cli, "CredentialAuditStorage", FakeStorage)
    monkeypatch.setattr(cli, "archive_eligible_audit_events", fail)

    result = cli.main([
        "archive-audit",
        "--policy", str(tmp_path / "retention.yaml"),
        "--audit-dir", str(tmp_path / "audit"),
        "--scope", "user-global",
    ])

    assert result == 1
    assert "archival failed safely" in capsys.readouterr().out
