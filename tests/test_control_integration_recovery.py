from datetime import datetime, timezone

import pytest

from core.control.contracts import ControlOperation
from core.control.recovery import ManagedIntegrationInstallOutcomeResolver
from core.environment.integrations import IntegrationSpec, IntegrationStatus


def _operation(integrations=("llmlingua",)):
    return ControlOperation(
        operation_id="op-install-1", operation_type="integrations.install",
        state="running", submitted_at=datetime.now(timezone.utc),
        request_context={"integrations": list(integrations)},
    )


class Environment:
    def __init__(self, statuses):
        self.statuses = statuses
        self.calls = []

    def inspect_integration(self, identifier):
        self.calls.append(identifier)
        return self.statuses[identifier]

    def list_integrations(self):
        return (
            IntegrationSpec("llmlingua", "LLMLingua", "compression", "python_package"),
            IntegrationSpec("rtk", "RTK", "output optimization", "external_tool"),
        )


def test_install_resolver_succeeds_only_when_all_selected_integrations_are_installed():
    environment = Environment({
        "llmlingua": IntegrationStatus("llmlingua", True, installed=True),
        "rtk": IntegrationStatus("rtk", True, installed=True),
    })
    result = ManagedIntegrationInstallOutcomeResolver(environment)(_operation(("llmlingua", "rtk")))
    assert result.state == "succeeded"
    assert [item["identifier"] for item in result.result["integrations"]] == ["llmlingua", "rtk"]
    assert result.evidence_reference.startswith("integration-inspection:sha256:")


def test_install_resolver_records_failure_when_an_integration_is_not_installed():
    environment = Environment({
        "llmlingua": IntegrationStatus("llmlingua", True, installed=True),
        "rtk": IntegrationStatus("rtk", True, installed=False),
    })
    result = ManagedIntegrationInstallOutcomeResolver(environment)(_operation(("llmlingua", "rtk")))
    assert result.state == "failed"
    assert result.error.code == "integration_install_incomplete"


def test_install_resolver_leaves_unobservable_external_installation_unresolved():
    environment = Environment({
        "rtk": IntegrationStatus("rtk", True, installed=None),
    })
    with pytest.raises(RuntimeError, match="no authoritative installed-state"):
        ManagedIntegrationInstallOutcomeResolver(environment)(_operation(("rtk",)))


def test_install_resolver_rejects_path_like_persisted_selector_before_inspection():
    environment = Environment({})
    with pytest.raises(RuntimeError, match="no persisted integration selectors"):
        ManagedIntegrationInstallOutcomeResolver(environment)(_operation(("../private",)))
    assert environment.calls == []


def test_install_resolver_rejects_mismatched_observation_identity():
    environment = Environment({
        "llmlingua": IntegrationStatus("other", True, installed=True),
    })
    with pytest.raises(RuntimeError, match="mismatched identifier"):
        ManagedIntegrationInstallOutcomeResolver(environment)(_operation())


def test_install_resolver_does_not_infer_missing_targets_from_current_defaults():
    environment = Environment({
        "llmlingua": IntegrationStatus("llmlingua", True, installed=True),
        "rtk": IntegrationStatus("rtk", True, installed=None),
    })
    operation = ControlOperation(
        "op-install-default", "integrations.install", "running",
        datetime.now(timezone.utc), request_context={"integrations": None},
    )
    with pytest.raises(RuntimeError, match="no persisted integration selectors"):
        ManagedIntegrationInstallOutcomeResolver(environment)(operation)
    assert environment.calls == []


def test_install_resolver_rejects_non_boolean_installed_observation():
    environment = Environment({
        "llmlingua": IntegrationStatus("llmlingua", True, installed="yes"),
    })
    with pytest.raises(RuntimeError, match="no authoritative installed-state"):
        ManagedIntegrationInstallOutcomeResolver(environment)(_operation())


def test_confirmed_install_failure_is_conclusive_even_if_another_status_is_unknown():
    environment = Environment({
        "llmlingua": IntegrationStatus("llmlingua", True, installed=False),
        "rtk": IntegrationStatus("rtk", True, installed=None),
    })
    result = ManagedIntegrationInstallOutcomeResolver(environment)(
        _operation(("llmlingua", "rtk"))
    )
    assert result.state == "failed"
    assert result.error.code == "integration_install_incomplete"


def test_install_resolver_uses_persisted_targets_even_if_registry_defaults_change():
    environment = Environment({
        "llmlingua": IntegrationStatus("llmlingua", True, installed=True),
        "rtk": IntegrationStatus("rtk", True, installed=False),
    })
    # This selector list is captured when the original operation is submitted.
    # The current registry's default set must not silently replace it at recovery.
    result = ManagedIntegrationInstallOutcomeResolver(environment)(
        _operation(("llmlingua",))
    )
    assert result.state == "succeeded"
    assert environment.calls == ["llmlingua"]
