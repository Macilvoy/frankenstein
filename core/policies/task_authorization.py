"""Strict deployment-owned task authorization policy.

Policy files contain identifiers and decisions only; never credentials.
Unclassified requirements are UNKNOWN and therefore fail closed.
"""
from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

from core.policies.authorization import (
    AuthorizationContext,
    AuthorizationDecision,
    AuthorizationOutcome,
)


class TaskAuthorizationPolicyError(ValueError):
    """Invalid or unsafe task authorization policy configuration."""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise TaskAuthorizationPolicyError("Policy contains duplicate JSON keys.")
        result[key] = value
    return result


def _string(value: Any, label: str, *, maximum: int = 256) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > maximum
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise TaskAuthorizationPolicyError(label + " must be a non-empty bounded string.")
    return value.strip()


def _string_list(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise TaskAuthorizationPolicyError(label + " must be a JSON array.")
    values = tuple(_string(item, label + " entry") for item in value)
    if len(set(values)) != len(values):
        raise TaskAuthorizationPolicyError(label + " entries must be unique.")
    return values


class JsonTaskAuthorizationPolicy:
    """Evaluate opaque task requirements against a deployment-owned policy."""

    def __init__(
        self,
        *,
        policy_id: str,
        worker_id: str,
        identity_id: str,
        role: str,
        satisfied: tuple[str, ...],
        approval_required: tuple[str, ...],
        denied: tuple[str, ...],
    ) -> None:
        self.policy_id = _string(policy_id, "policy_id")
        self.worker_id = _string(worker_id, "worker_id")
        self.identity_id = _string(identity_id, "identity_id")
        self.role = _string(role, "role")
        self.satisfied = satisfied
        self.approval_required = approval_required
        self.denied = denied
        classifications = (
            set(satisfied), set(approval_required), set(denied)
        )
        if any(
            classifications[i] & classifications[j]
            for i in range(3) for j in range(i + 1, 3)
        ):
            raise TaskAuthorizationPolicyError(
                "A requirement cannot have conflicting policy outcomes."
            )

    @classmethod
    def from_file(
        cls,
        path: str | Path,
        *,
        expected_worker_id: str,
    ) -> "JsonTaskAuthorizationPolicy":
        policy_path = Path(path).expanduser().absolute()
        try:
            if any(part.is_symlink() for part in (policy_path, *policy_path.parents)):
                raise TaskAuthorizationPolicyError(
                    "Policy path must not contain symbolic links."
                )
            metadata = policy_path.stat()
            if not stat.S_ISREG(metadata.st_mode):
                raise TaskAuthorizationPolicyError("Policy path must be a regular file.")
            if metadata.st_size > 64 * 1024:
                raise TaskAuthorizationPolicyError("Policy file exceeds 64 KiB.")
            raw = policy_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise TaskAuthorizationPolicyError(
                "Unable to read task authorization policy: " + type(exc).__name__
            ) from exc

        try:
            payload = json.loads(raw, object_pairs_hook=_unique_object)
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise TaskAuthorizationPolicyError(
                "Task authorization policy is not valid UTF-8 JSON."
            ) from exc

        if not isinstance(payload, dict) or set(payload) != {
            "schema_version", "policy_id", "worker_identity", "requirements"
        }:
            raise TaskAuthorizationPolicyError(
                "Policy must contain exactly schema_version, policy_id, worker_identity, and requirements."
            )
        if payload["schema_version"] != 1 or isinstance(payload["schema_version"], bool):
            raise TaskAuthorizationPolicyError("Unsupported task authorization policy schema.")

        identity = payload["worker_identity"]
        if not isinstance(identity, dict) or set(identity) != {
            "worker_id", "identity_id", "role"
        }:
            raise TaskAuthorizationPolicyError(
                "worker_identity must contain exactly worker_id, identity_id, and role."
            )
        worker_id = _string(identity["worker_id"], "worker_identity.worker_id")
        if worker_id != _string(expected_worker_id, "expected worker_id"):
            raise TaskAuthorizationPolicyError(
                "Configured worker identity does not match --worker-id."
            )

        requirements = payload["requirements"]
        if not isinstance(requirements, dict) or set(requirements) != {
            "satisfied", "approval_required", "denied"
        }:
            raise TaskAuthorizationPolicyError(
                "requirements must explicitly define satisfied, approval_required, and denied arrays."
            )

        return cls(
            policy_id=payload["policy_id"],
            worker_id=worker_id,
            identity_id=identity["identity_id"],
            role=identity["role"],
            satisfied=_string_list(requirements["satisfied"], "requirements.satisfied"),
            approval_required=_string_list(
                requirements["approval_required"], "requirements.approval_required"
            ),
            denied=_string_list(requirements["denied"], "requirements.denied"),
        )

    def policy_context(self, task, attempt, context_result) -> dict[str, object]:
        """Bind evaluation to this deployment's configured worker identity."""
        return {
            "deployment_worker": {
                "worker_id": self.worker_id,
                "identity_id": self.identity_id,
                "role": self.role,
                "policy_id": self.policy_id,
            }
        }

    def evaluate(self, context: AuthorizationContext) -> AuthorizationDecision:
        identity = context.metadata.get("deployment_worker")
        expected = {
            "worker_id": self.worker_id,
            "identity_id": self.identity_id,
            "role": self.role,
            "policy_id": self.policy_id,
        }
        if identity != expected:
            return AuthorizationDecision(
                outcome=AuthorizationOutcome.UNKNOWN,
                requirements_evaluated=context.requirements,
                policy_context_fingerprint=context.policy_context_fingerprint,
                reason="Deployment worker identity does not match the loaded policy.",
                policy_reference=self.policy_id,
            )

        if not context.requirements:
            return AuthorizationDecision(
                outcome=AuthorizationOutcome.UNKNOWN,
                requirements_evaluated=(),
                policy_context_fingerprint=context.policy_context_fingerprint,
                reason="Task has no explicit authorization requirements.",
                policy_reference=self.policy_id,
            )

        satisfied = set(self.satisfied)
        approval = set(self.approval_required)
        denied = set(self.denied)
        unknown = set(context.requirements) - satisfied - approval - denied
        evaluated = tuple(context.requirements)

        if denied.intersection(context.requirements):
            outcome = AuthorizationOutcome.DENIED
            reason = "One or more task requirements are explicitly denied."
        elif unknown:
            outcome = AuthorizationOutcome.UNKNOWN
            reason = "One or more task requirements are not classified by policy."
        elif approval.intersection(context.requirements):
            outcome = AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL
            reason = "Task requirements require durable human approval."
        else:
            outcome = AuthorizationOutcome.SATISFIED
            reason = "All task requirements are explicitly satisfied by policy."

        return AuthorizationDecision(
            outcome=outcome,
            requirements_evaluated=evaluated,
            policy_context_fingerprint=context.policy_context_fingerprint,
            reason=reason,
            policy_reference=self.policy_id,
            unknown_requirements=tuple(item for item in evaluated if item in unknown),
            denied_requirements=tuple(item for item in evaluated if item in denied),
            approval_required_requirements=tuple(
                item for item in evaluated if item in approval
            ),
        )
