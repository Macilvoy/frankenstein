from __future__ import annotations

import json
from pathlib import Path

import pytest

from integrations.windows_scm_service import WindowsScmWorkerConfig


def _valid_config(tmp_path: Path) -> Path:
    config_root = tmp_path / "config"
    config_root.mkdir()
    for name in (
        "orchestration-database.json",
        "credential-references.json",
        "credential-authorization-policy.json",
    ):
        (config_root / name).write_text("{}", encoding="utf-8")
    registry = tmp_path / "registry"
    registry.mkdir()
    global_root = tmp_path / "global-resources"
    global_root.mkdir()
    policy = tmp_path / "task-policy.json"
    policy.write_text("{}", encoding="utf-8")
    payload = {
        "version": 1,
        "worker_id": "frankenstein-worker-01",
        "config_root": str(config_root),
        "authorization_policy": str(policy),
        "project_registry_dir": str(registry),
        "global_resource_root": str(global_root),
    }
    path = tmp_path / "service.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_scm_config_loads_explicit_service_owned_paths(tmp_path):
    config = WindowsScmWorkerConfig.from_file(_valid_config(tmp_path))

    assert config.worker_id == "frankenstein-worker-01"
    assert config.config_root == tmp_path / "config"
    assert config.project_registry_dir == tmp_path / "registry"
    assert config.global_resource_root == tmp_path / "global-resources"
    assert config.poll_interval_seconds == 1.0


def test_scm_config_rejects_unknown_fields(tmp_path):
    path = _valid_config(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["run_as"] = "LocalSystem"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="missing or unknown"):
        WindowsScmWorkerConfig.from_file(path)


def test_scm_config_rejects_relative_paths(tmp_path):
    path = _valid_config(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["config_root"] = "config"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="absolute"):
        WindowsScmWorkerConfig.from_file(path)


def test_scm_config_rejects_missing_credential_configuration(tmp_path):
    path = _valid_config(tmp_path)
    (tmp_path / "config" / "credential-references.json").unlink()

    with pytest.raises(ValueError, match="missing required file"):
        WindowsScmWorkerConfig.from_file(path)


def test_scm_config_rejects_symlinked_config_file(tmp_path):
    path = _valid_config(tmp_path)
    link = tmp_path / "linked-service.json"
    try:
        link.symlink_to(path)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable.")
    with pytest.raises(ValueError, match="regular file"):
        WindowsScmWorkerConfig.from_file(link)


def test_scm_config_rejects_duplicate_json_keys(tmp_path):
    path = _valid_config(tmp_path)
    text = path.read_text(encoding="utf-8")
    text = text.replace('"version": 1,', '"version": 1, "version": 1,')
    path.write_text(text, encoding="utf-8")

    with pytest.raises(ValueError, match="cannot be read"):
        WindowsScmWorkerConfig.from_file(path)


def test_scm_config_rejects_backoff_below_poll_interval(tmp_path):
    path = _valid_config(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["poll_interval_seconds"] = 5
    payload["maximum_backoff_seconds"] = 2
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="maximum_backoff_seconds must be >="):
        WindowsScmWorkerConfig.from_file(path)


def test_service_sid_group_match_requires_enabled_attribute():
    from integrations.windows_scm_service import _token_has_enabled_sid

    expected = object()
    assert _token_has_enabled_sid([(expected, 0b100)], expected, 0b100)
    assert not _token_has_enabled_sid([(expected, 0b001)], expected, 0b100)
    assert not _token_has_enabled_sid([(object(), 0b100)], expected, 0b100)


def test_direct_pywin32_default_installer_is_disabled():
    from integrations.windows_scm_service import main

    with pytest.raises(RuntimeError, match="Direct SCM installation is disabled"):
        main()
