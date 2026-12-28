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
