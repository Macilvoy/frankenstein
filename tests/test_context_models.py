import pytest

from core.context import ContextRequest, SourceRestrictions


def test_context_request_requires_task_identity_and_description():
    with pytest.raises(ValueError):
        ContextRequest(task_id="", task_description="Do the work")

    with pytest.raises(ValueError):
        ContextRequest(task_id="task-001", task_description=" ")


def test_checkout_location_requires_project_id():
    with pytest.raises(ValueError):
        ContextRequest(
            task_id="task-001",
            task_description="Do the work",
            checkout_location_id="checkout-main",
        )


def test_token_budget_must_be_positive():
    with pytest.raises(ValueError):
        ContextRequest(
            task_id="task-001",
            task_description="Do the work",
            token_budget=0,
        )


def test_source_restrictions_allow_and_exclude_categories():
    restrictions = SourceRestrictions(
        allowed_sources=frozenset({"task", "project"}),
        excluded_sources=frozenset({"task"}),
    )

    assert restrictions.permits("task") is False
    assert restrictions.permits("project") is True
    assert restrictions.permits("resource") is False
    assert restrictions.permits("unknown") is False


def test_source_restrictions_reject_unknown_categories():
    with pytest.raises(ValueError):
        SourceRestrictions(allowed_sources=frozenset({"task", "external"}))


def test_source_restrictions_reject_conflicting_rules():
    def test_source_restrictions_reject_conflicting_rules():
        restrictions = SourceRestrictions(
            allowed_sources=frozenset({"task", "project"}),
            excluded_sources=frozenset({"task"}),
        )
        assert not restrictions.permits("task")
        assert restrictions.permits("project")



def test_worker_context_budget_uses_model_window_and_reserves_output_and_harness_tokens():
    from types import SimpleNamespace

    from core.application import _context_budget_for_attempt

    attempt = SimpleNamespace(metadata={
        "context_window": 65536,
        "max_output_tokens": 8192,
        "harness_context_overhead_tokens": 4096,
    })

    budget, constraints = _context_budget_for_attempt(attempt)

    assert budget == 53248
    assert constraints["context_window"] == 65536
    assert constraints["output_token_reserve"] == 8192
    assert constraints["harness_overhead_tokens"] == 4096
    assert constraints["budget_source"] == "model_assignment"


def test_worker_context_budget_has_safe_default_when_model_window_is_unknown(monkeypatch):
    from types import SimpleNamespace

    from core.application import _context_budget_for_attempt

    monkeypatch.delenv("FRANKENSTEIN_CONTEXT_TOKEN_BUDGET", raising=False)
    budget, constraints = _context_budget_for_attempt(SimpleNamespace(metadata={}))

    assert budget == 16000
    assert constraints["context_window"] is None
    assert constraints["budget_source"] == "application_default"


def test_worker_context_budget_rejects_invalid_configured_default(monkeypatch):
    from core.application import _context_budget_for_attempt

    monkeypatch.setenv("FRANKENSTEIN_CONTEXT_TOKEN_BUDGET", "not-a-number")
    with pytest.raises(ValueError, match="positive integer"):
        _context_budget_for_attempt(None)


def test_worker_context_budget_rejects_model_window_consumed_by_reserves():
    from types import SimpleNamespace

    from core.application import _context_budget_for_attempt

    attempt = SimpleNamespace(metadata={
        "context_window": 4096,
        "max_output_tokens": 3072,
        "harness_context_overhead_tokens": 2048,
    })
    with pytest.raises(ValueError, match="less than 1,024"):
        _context_budget_for_attempt(attempt)


@pytest.mark.parametrize("budget", [True, 1.5, "100"])
def test_token_budget_must_be_a_positive_integer(budget):
    with pytest.raises(ValueError, match="positive integer"):
        ContextRequest(
            task_id="task-invalid-budget",
            task_description="Do the work",
            token_budget=budget,
        )


def test_context_request_rejects_non_mapping_model_constraints():
    with pytest.raises(ValueError, match="model_constraints"):
        ContextRequest(
            task_id="task-invalid-model-constraints",
            task_description="Do the work",
            model_constraints=(),
        )


def test_hindsight_scope_is_granted_only_for_explicitly_mapped_projects():
    from types import SimpleNamespace

    from core.application import _context_security_for_project

    provider = SimpleNamespace(config=SimpleNamespace(
        authorization_scope="memory:read",
        project_bank_ids={"project-alpha": "bank-alpha"},
    ))

    assert _context_security_for_project(
        provider, "project-alpha"
    ).authorization_scopes == ("memory:read",)
    assert _context_security_for_project(
        provider, "project-beta"
    ).authorization_scopes == ()
    assert _context_security_for_project(None, "project-alpha").authorization_scopes == ()



def test_hindsight_uses_stable_project_bank_convention_with_explicit_override():
    from core.context.hindsight import HindsightMemoryConfig

    default_config = HindsightMemoryConfig()
    assert default_config.bank_id_for_project("frankenstein-system") == (
        "project-frankenstein-system"
    )
    assert default_config.bank_id_for_project(None) is None
    assert default_config.bank_id_for_project("../other-project") is None

    override_config = HindsightMemoryConfig(
        project_bank_ids={"frankenstein-system": "frankenstein-dedicated"},
    )
    assert override_config.bank_id_for_project("frankenstein-system") == (
        "frankenstein-dedicated"
    )


def test_hindsight_default_project_bank_receives_scoped_read_authorization():
    from types import SimpleNamespace

    from core.application import _context_security_for_project
    from core.context.hindsight import HindsightMemoryConfig

    provider = SimpleNamespace(config=HindsightMemoryConfig())

    security = _context_security_for_project(provider, "frankenstein-system")

    assert security.authorization_scopes == ("memory:read",)



def test_hindsight_recall_uses_default_project_bank_without_cross_project_discovery():
    import json

    from core.context.hindsight import HindsightMemoryConfig, HindsightMemoryProvider
    from core.context.models import ContextSecurity

    calls = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, limit):
            return json.dumps({"results": []}).encode("utf-8")

    class Opener:
        def open(self, request, *, timeout):
            calls.append((request.full_url, timeout))
            return Response()

    provider = HindsightMemoryProvider(HindsightMemoryConfig())
    provider._opener = Opener()
    request = ContextRequest(
        task_id="task-hindsight-default-bank",
        task_description="Recall relevant project decisions",
        project_id="frankenstein-system",
        security_context=ContextSecurity(
            authorization_scopes=("memory:read",),
        ),
    )

    assert provider.retrieve(request) == ()
    assert calls[0][0].endswith(
        "/v1/default/banks/project-frankenstein-system/memories/recall"
    )
    assert calls[0][1] == 5.0
