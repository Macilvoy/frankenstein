from __future__ import annotations

import json

import pytest

from core.policies.authorization import (
    AuthorizationContext,
    AuthorizationOutcome,
    compute_policy_context_fingerprint,
    evaluate_authorization,
)
from core.policies.task_authorization import (
    JsonTaskAuthorizationPolicy,
    TaskAuthorizationPolicyError,
)


def _write_policy(tmp_path, **overrides):
    payload = {
        "schema_version": 1,
        "policy_id": "local-worker-policy-v1",
        "worker_identity": {
            "worker_id": "worker-01",
            "identity_id": "local-deployment",
            "role": "implementation-worker",
        },
        "requirements": {
            "satisfied": ["project.read", "code.modify"],
            "approval_required": ["external.publish"],
            "denied": ["production.deploy"],
        },
    }
    payload.update(overrides)
    path = tmp_path / "task-policy.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _context(policy, requirements):
    metadata = policy.policy_context(None, None, None)
    fingerprint = compute_policy_context_fingerprint(
        requirements=requirements,
        policy_context=metadata,
    )
    return AuthorizationContext(
        task_id="task-01",
        task_version=3,
        requirements=tuple(requirements),
        policy_context_fingerprint=fingerprint,
        metadata=metadata,
    )


def _load(tmp_path):
    path = _write_policy(tmp_path)
    return JsonTaskAuthorizationPolicy.from_file(
        path, expected_worker_id="worker-01"
    )


def test_policy_satisfies_only_explicitly_allowed_requirements(tmp_path):
    policy = _load(tmp_path)
    context = _context(policy, ["project.read", "code.modify"])

    decision = policy.evaluate(context)

    assert decision.outcome == AuthorizationOutcome.SATISFIED
    assert decision.requirements_evaluated == context.requirements
    assert decision.policy_reference == "local-worker-policy-v1"


def test_policy_marks_unclassified_requirement_unknown(tmp_path):
    policy = _load(tmp_path)
    context = _context(policy, ["project.read", "unlisted.capability"])

    decision = policy.evaluate(context)

    assert decision.outcome == AuthorizationOutcome.UNKNOWN
    assert decision.unknown_requirements == ("unlisted.capability",)


def test_policy_denies_explicitly_denied_requirement(tmp_path):
    policy = _load(tmp_path)
    context = _context(policy, ["production.deploy"])

    decision = policy.evaluate(context)

    assert decision.outcome == AuthorizationOutcome.DENIED
    assert decision.denied_requirements == ("production.deploy",)


def test_policy_requires_human_approval_for_configured_requirement(tmp_path):
    policy = _load(tmp_path)
    context = _context(policy, ["external.publish"])

    decision = policy.evaluate(context)

    assert decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL
    assert decision.approval_required_requirements == ("external.publish",)


def test_policy_binds_evaluation_to_deployment_worker_identity(tmp_path):
    policy = _load(tmp_path)
    metadata = policy.policy_context(None, None, None)
    metadata["deployment_worker"] = {
        **metadata["deployment_worker"],
        "worker_id": "different-worker",
    }
    fingerprint = compute_policy_context_fingerprint(
        requirements=["project.read"],
        policy_context=metadata,
    )
    context = AuthorizationContext(
        task_id="task-01",
        task_version=1,
        requirements=("project.read",),
        policy_context_fingerprint=fingerprint,
        metadata=metadata,
    )

    decision = policy.evaluate(context)

    assert decision.outcome == AuthorizationOutcome.UNKNOWN


def test_policy_rejects_worker_id_mismatch(tmp_path):
    path = _write_policy(tmp_path)

    with pytest.raises(TaskAuthorizationPolicyError, match="does not match"):
        JsonTaskAuthorizationPolicy.from_file(
            path, expected_worker_id="unconfigured-worker"
        )


def test_policy_rejects_duplicate_json_keys(tmp_path):
    path = tmp_path / "duplicate.json"
    path.write_text(
        '{"schema_version":1,"schema_version":1}',
        encoding="utf-8",
    )

    with pytest.raises(TaskAuthorizationPolicyError, match="duplicate JSON"):
        JsonTaskAuthorizationPolicy.from_file(path, expected_worker_id="worker-01")


def test_policy_rejects_unknown_schema_fields(tmp_path):
    path = _write_policy(tmp_path, allow_all=True)

    with pytest.raises(TaskAuthorizationPolicyError, match="exactly"):
        JsonTaskAuthorizationPolicy.from_file(path, expected_worker_id="worker-01")


def test_policy_rejects_conflicting_requirement_classification(tmp_path):
    payload = {
        "schema_version": 1,
        "policy_id": "policy",
        "worker_identity": {
            "worker_id": "worker-01",
            "identity_id": "deployment",
            "role": "worker",
        },
        "requirements": {
            "satisfied": ["same"],
            "approval_required": ["same"],
            "denied": [],
        },
    }
    path = _write_policy(tmp_path, **payload)

    with pytest.raises(TaskAuthorizationPolicyError, match="conflicting"):
        JsonTaskAuthorizationPolicy.from_file(path, expected_worker_id="worker-01")


def test_policy_rejects_symlink_when_supported(tmp_path):
    source = _write_policy(tmp_path)
    link = tmp_path / "policy-link.json"
    try:
        link.symlink_to(source)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable on this platform.")

    with pytest.raises(TaskAuthorizationPolicyError, match="symbolic link"):
        JsonTaskAuthorizationPolicy.from_file(link, expected_worker_id="worker-01")



def test_policy_decisions_pass_through_shared_fail_closed_validator(tmp_path):
    policy = _load(tmp_path)

    allowed = evaluate_authorization(
        policy, _context(policy, ["project.read"])
    )
    unknown = evaluate_authorization(
        policy, _context(policy, ["not.configured"])
    )
    approval = evaluate_authorization(
        policy, _context(policy, ["external.publish"])
    )

    assert allowed.outcome == AuthorizationOutcome.SATISFIED
    assert unknown.outcome == AuthorizationOutcome.UNKNOWN
    assert approval.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL



def test_policy_blocks_tasks_without_explicit_authorization_requirements(tmp_path):
    policy = _load(tmp_path)

    decision = evaluate_authorization(policy, _context(policy, []))

    assert decision.outcome == AuthorizationOutcome.UNKNOWN
