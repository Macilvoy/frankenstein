from __future__ import annotations

import json
from pathlib import Path

import pytest

from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_supervisor_composition import WindowsSupervisorRootTrust
from integrations.windows_supervisor_deployment import (
    WindowsSupervisorDeploymentError,
    deployment_config_from_data,
    _redactor_factory,
)


def root_record(**overrides):
    value = {
        "root_id": "worker-supervision-root",
        "parent_path": r"C:\ProgramData\Frankenstein",
        "root_path": r"C:\ProgramData\Frankenstein\supervision",
        "parent_identity": {"volume_serial_number": 7, "file_index": 42},
        "parent_dacl_sddl": "D:P(A;;FA;;;S-1-5-18)",
        "attestation_file_dacl_sddl": "D:P(A;;FA;;;S-1-5-18)",
    }
    value.update(overrides)
    return value


def deployment_data(**overrides):
    value = {
        "version": 1,
        "config_root": r"C:\ProgramData\Frankenstein\config",
        "roots": [root_record()],
    }
    value.update(overrides)
    return value


def test_deployment_config_builds_installer_owned_root_trust():
    config = deployment_config_from_data(deployment_data())

    assert config.config_root == Path(r"C:\ProgramData\Frankenstein\config")
    trust = config.resolve_root("worker-supervision-root")
    assert isinstance(trust, WindowsSupervisorRootTrust)
    assert trust.parent_identity == WindowsDirectoryIdentity(7, 42)
    assert config.resolve_root("unknown") is None


@pytest.mark.parametrize("change", [
    {"version": 2},
    {"extra": True},
    {"roots": []},
    {"roots": [root_record(), root_record()]},
    {"roots": [root_record(extra=True)]},
    {"roots": [root_record(parent_identity={"volume_serial_number": 7})]},
    {"config_root": "relative"},
])
def test_deployment_config_rejects_invalid_or_ambiguous_trust_data(change):
    data = deployment_data()
    data.update(change)
    with pytest.raises(WindowsSupervisorDeploymentError):
        deployment_config_from_data(data)


def test_redactor_provider_registers_only_ephemeral_material():
    factory = _redactor_factory("hermes-default", {"token": "secret-value"})
    redactor = factory()

    assert redactor.redact_text("authorization=secret-value") == "authorization=[REDACTED]"


def test_redactor_provider_rejects_empty_or_non_text_material():
    with pytest.raises(WindowsSupervisorDeploymentError):
        _redactor_factory("profile", {"token": ""})
    with pytest.raises(WindowsSupervisorDeploymentError):
        _redactor_factory("profile", {"token": 123})


def test_duplicate_json_fields_are_rejected():
    from integrations.windows_supervisor_deployment import _reject_duplicate_pairs

    with pytest.raises(ValueError, match="Duplicate"):
        json.loads('{"version":1,"version":1}', object_pairs_hook=_reject_duplicate_pairs)
