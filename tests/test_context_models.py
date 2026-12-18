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
