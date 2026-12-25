"""Machine-checkable authorization and human approval contracts."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Mapping, Protocol, Sequence


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class AuthorizationError(ValueError):
    """Base error for invalid authorization or approval inputs."""


class SensitiveDataError(AuthorizationError):
    """Raised when credentials, secrets, or unrestricted env data appear."""


class InvalidApproverError(AuthorizationError):
    """Raised when an approver identity is invalid or non-human."""


@dataclass(frozen=True, slots=True)
class AuthenticatedPrincipal:
    """Identity assertion returned by a trusted authentication adapter.

    The provider is the trust anchor: callers must not construct this value
    from request parameters or user-supplied identity strings.
    """

    issuer: str
    subject: str
    provider_id: str
    authenticated_at: datetime
    expires_at: datetime
    authentication_method: str
    assurance_level: str

    def __post_init__(self) -> None:
        for name in ("issuer", "provider_id", "authentication_method", "assurance_level"):
            value = getattr(self, name)
            if (
                not isinstance(value, str) or not value.strip()
                or len(value) > 256 or _has_control_chars(value)
            ):
                raise InvalidApproverError(f"Authenticated principal {name} is invalid.")
        object.__setattr__(self, "subject", validate_approver_identity(self.subject))
        for name in ("authenticated_at", "expires_at"):
            value = getattr(self, name)
            if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
                raise InvalidApproverError(f"Authenticated principal {name} must be timezone-aware.")
        if self.expires_at <= self.authenticated_at:
            raise InvalidApproverError("Authenticated principal expiry must follow authentication time.")

    def to_audit_payload(self) -> dict[str, str]:
        """Return bounded, non-secret provenance suitable for an append-only event."""
        return {
            "issuer": self.issuer,
            "subject": self.subject,
            "provider_id": self.provider_id,
            "authenticated_at": self.authenticated_at.astimezone(timezone.utc).isoformat(),
            "expires_at": self.expires_at.astimezone(timezone.utc).isoformat(),
            "authentication_method": self.authentication_method,
            "assurance_level": self.assurance_level,
        }


class AuthenticatedPrincipalProvider(Protocol):
    """Trusted adapter that resolves the currently authenticated principal."""

    def resolve_current_principal(self) -> AuthenticatedPrincipal:
        ...


class AuthorizationOutcome(StrEnum):
    SATISFIED = "satisfied"
    REQUIRES_HUMAN_APPROVAL = "requires_human_approval"
    DENIED = "denied"
    UNKNOWN = "unknown"


FORBIDDEN_SENSITIVE_KEYS: frozenset[str] = frozenset({
    "password",
    "secret",
    "secret_value",
    "client_secret",
    "token",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "authorization",
    "bearer",
    "credential",
    "credentials",
    "credential_value",
    "private_key",
    "dsn",
    "connection_string",
    "env",
    "environ",
    "environment",
})

_RESERVED_NON_HUMAN_ACTORS: frozenset[str] = frozenset({
    "system",
    "worker",
    "orchestrator",
    "agent",
    "anonymous",
    "unknown",
    "none",
    "null",
})


def _has_control_chars(value: str) -> bool:
    return any(unicodedata.category(char) in {"Cc", "Cf"} for char in value)


def is_sensitive_field_name(key: Any) -> bool:
    """Recognize exact and namespaced credential-bearing field names."""
    normalized = str(key).strip().lower().replace("-", "_").replace(".", "_")
    if normalized in FORBIDDEN_SENSITIVE_KEYS:
        return True
    parts = tuple(part for part in normalized.split("_") if part)
    if any(part in {"password", "secret", "credential", "credentials",
                    "authorization", "bearer", "dsn"} for part in parts):
        return True
    compound_names = {
        ("api", "key"), ("private", "key"), ("connection", "string"),
        ("access", "token"), ("refresh", "token"), ("oauth", "token"),
        ("client", "secret"), ("api", "token"), ("auth", "token"),
        ("token", "value"), ("token", "secret"),
        ("session", "token"), ("id", "token"), ("bearer", "token"),
        ("jwt", "token"),
        ("process", "env"), ("process", "environment"),
        ("environment", "variables"),
        ("environment", "vars"), ("env", "vars"),
    }
    return any(
        parts[index:index + len(compound)] == compound
        for compound in compound_names
        for index in range(len(parts) - len(compound) + 1)
    )


def validate_no_sensitive_data(
    value: Any,
    *,
    context_label: str = "authorization payload",
) -> None:
    """Reject credentials, secrets, tokens, or unrestricted env data."""
    if isinstance(value, Mapping):
        for key, child in value.items():
            # The claim event deliberately records a small, non-secret
            # authorization decision summary. Permit only its closed outcome
            # vocabulary; never exempt arbitrary authorization-prefixed keys.
            if context_label == "claim event" and str(key) == "authorization_outcome":
                if child not in {"satisfied", "requires_human_approval", "denied", "unknown"}:
                    raise SensitiveDataError(
                        "Invalid authorization outcome in claim event."
                    )
                continue
            if is_sensitive_field_name(key):
                raise SensitiveDataError(
                    f"Sensitive key '{key}' is not permitted in {context_label}."
                )
            validate_no_sensitive_data(child, context_label=context_label)
    elif isinstance(value, (tuple, list)):
        for child in value:
            validate_no_sensitive_data(child, context_label=context_label)


def validate_approver_identity(approver_id: str) -> str:
    """Validate an explicit human approver identity."""
    if not isinstance(approver_id, str):
        raise InvalidApproverError("Approver identity must be a string.")
    trimmed = approver_id.strip()
    if not trimmed or len(trimmed) > 128 or _has_control_chars(trimmed):
        raise InvalidApproverError("Approver identity is empty or malformed.")
    if trimmed.lower() in _RESERVED_NON_HUMAN_ACTORS:
        raise InvalidApproverError(
            f"Approver identity '{trimmed}' is reserved and not a valid human approver."
        )
    return trimmed


def validate_requirements(
    requirements: Sequence[str] | tuple[str, ...],
) -> tuple[str, ...]:
    """Validate opaque authorization requirement identifiers."""
    if isinstance(requirements, (str, bytes)) or not isinstance(
        requirements, (tuple, list)
    ):
        raise AuthorizationError(
            "Authorization requirements must be a tuple or list of strings."
        )
    validated: list[str] = []
    for item in requirements:
        if (
            not isinstance(item, str)
            or not item.strip()
            or _has_control_chars(item)
        ):
            raise AuthorizationError(
                "Authorization requirements must contain non-empty opaque strings."
            )
        validated.append(item)
    return tuple(validated)


def _canonical_json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, Mapping):
        return {
            str(k): _canonical_json_value(v)
            for k, v in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, (tuple, list)):
        return [_canonical_json_value(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def compute_policy_context_fingerprint(
    *,
    project_id: str | None = None,
    checkout_id: str | None = None,
    requirements: Sequence[str] = (),
    policy_context: Mapping[str, Any] | None = None,
) -> str:
    """Compute a deterministic SHA-256 fingerprint for the policy context."""
    validated_requirements = validate_requirements(list(requirements))
    context_map = dict(policy_context or {})
    validate_no_sensitive_data(context_map, context_label="policy context")

    canonical = {
        "project_id": project_id,
        "checkout_id": checkout_id,
        "requirements": sorted(validated_requirements),
        "policy_context": _canonical_json_value(context_map),
    }
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class AuthorizationContext:
    """Non-secret context passed to an AuthorizationPolicyEvaluator."""

    task_id: str
    task_version: int
    project_id: str | None = None
    checkout_id: str | None = None
    requirements: tuple[str, ...] = ()
    policy_context_fingerprint: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not self.task_id.strip():
            raise AuthorizationError("task_id must be a non-empty string.")
        if (
            isinstance(self.task_version, bool)
            or not isinstance(self.task_version, int)
            or self.task_version < 0
        ):
            raise AuthorizationError("task_version must be a non-negative integer.")
        for field_name in ("project_id", "checkout_id"):
            val = getattr(self, field_name)
            if val is not None and (not isinstance(val, str) or not val.strip()):
                raise AuthorizationError(f"{field_name} must be non-empty when set.")

        validated_reqs = validate_requirements(self.requirements)
        object.__setattr__(self, "requirements", validated_reqs)

        if not isinstance(self.metadata, Mapping):
            raise AuthorizationError("metadata must be a mapping.")
        meta_copy = dict(self.metadata)
        validate_no_sensitive_data(meta_copy, context_label="authorization metadata")
        object.__setattr__(self, "metadata", meta_copy)

        fingerprint = self.policy_context_fingerprint
        if not isinstance(fingerprint, str) or _has_control_chars(fingerprint):
            raise AuthorizationError("policy_context_fingerprint is malformed.")
        if not fingerprint.strip():
            fingerprint = compute_policy_context_fingerprint(
                project_id=self.project_id,
                checkout_id=self.checkout_id,
                requirements=validated_reqs,
                policy_context=meta_copy,
            )
            object.__setattr__(self, "policy_context_fingerprint", fingerprint)


@dataclass(frozen=True, slots=True)
class AuthorizationDecision:
    """Typed outcome of machine authorization evaluation."""

    outcome: AuthorizationOutcome
    requirements_evaluated: tuple[str, ...] = ()
    policy_context_fingerprint: str = ""
    reason: str = ""
    policy_reference: str = ""
    unknown_requirements: tuple[str, ...] = ()
    denied_requirements: tuple[str, ...] = ()
    approval_required_requirements: tuple[str, ...] = ()
    evaluated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not isinstance(self.outcome, AuthorizationOutcome):
            raise AuthorizationError("outcome must be an AuthorizationOutcome.")
        if (
            self.evaluated_at.tzinfo is None
            or self.evaluated_at.utcoffset() is None
        ):
            raise AuthorizationError("evaluated_at must be timezone-aware.")
        for field_name in (
            "requirements_evaluated",
            "unknown_requirements",
            "denied_requirements",
            "approval_required_requirements",
        ):
            object.__setattr__(
                self,
                field_name,
                validate_requirements(getattr(self, field_name)),
            )


@dataclass(frozen=True, slots=True)
class ApprovalEvidence:
    """Durable, non-secret evidence of explicit human approval."""

    approver_id: str
    decided_at: datetime
    requirements_covered: tuple[str, ...]
    policy_reference: str
    policy_context_fingerprint: str
    reason: str = ""

    def __post_init__(self) -> None:
        trimmed_approver = validate_approver_identity(self.approver_id)
        object.__setattr__(self, "approver_id", trimmed_approver)

        if (
            not isinstance(self.decided_at, datetime)
            or self.decided_at.tzinfo is None
            or self.decided_at.utcoffset() is None
        ):
            raise AuthorizationError("decided_at must be a timezone-aware datetime.")

        reqs = validate_requirements(self.requirements_covered)
        object.__setattr__(self, "requirements_covered", reqs)

        if (
            not isinstance(self.policy_reference, str)
            or not self.policy_reference.strip()
            or len(self.policy_reference) > 512
            or _has_control_chars(self.policy_reference)
        ):
            raise AuthorizationError(
                "policy_reference must be a non-empty string (<= 512 chars)."
            )
        object.__setattr__(self, "policy_reference", self.policy_reference.strip())

        if (
            not isinstance(self.policy_context_fingerprint, str)
            or not self.policy_context_fingerprint.strip()
            or len(self.policy_context_fingerprint) > 128
            or _has_control_chars(self.policy_context_fingerprint)
        ):
            raise AuthorizationError(
                "policy_context_fingerprint must be a non-empty string (<= 128 chars)."
            )
        object.__setattr__(
            self,
            "policy_context_fingerprint",
            self.policy_context_fingerprint.strip(),
        )

        if not isinstance(self.reason, str) or _has_control_chars(self.reason):
            raise AuthorizationError("reason must be a valid string.")

    def to_payload(self) -> dict[str, Any]:
        return {
            "approver_id": self.approver_id,
            "decided_at": self.decided_at.astimezone(timezone.utc).isoformat(),
            "requirements_covered": list(self.requirements_covered),
            "policy_reference": self.policy_reference,
            "policy_context_fingerprint": self.policy_context_fingerprint,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class RejectionEvidence:
    """Durable, non-secret evidence of explicit human rejection."""

    approver_id: str
    decided_at: datetime
    requirements_rejected: tuple[str, ...]
    policy_reference: str
    policy_context_fingerprint: str
    reason: str = ""

    def __post_init__(self) -> None:
        trimmed_approver = validate_approver_identity(self.approver_id)
        object.__setattr__(self, "approver_id", trimmed_approver)

        if (
            not isinstance(self.decided_at, datetime)
            or self.decided_at.tzinfo is None
            or self.decided_at.utcoffset() is None
        ):
            raise AuthorizationError("decided_at must be a timezone-aware datetime.")

        reqs = validate_requirements(self.requirements_rejected)
        object.__setattr__(self, "requirements_rejected", reqs)

        if (
            not isinstance(self.policy_reference, str)
            or not self.policy_reference.strip()
            or len(self.policy_reference) > 512
            or _has_control_chars(self.policy_reference)
        ):
            raise AuthorizationError(
                "policy_reference must be a non-empty string (<= 512 chars)."
            )
        object.__setattr__(self, "policy_reference", self.policy_reference.strip())

        if (
            not isinstance(self.policy_context_fingerprint, str)
            or not self.policy_context_fingerprint.strip()
            or len(self.policy_context_fingerprint) > 128
            or _has_control_chars(self.policy_context_fingerprint)
        ):
            raise AuthorizationError(
                "policy_context_fingerprint must be a non-empty string (<= 128 chars)."
            )
        object.__setattr__(
            self,
            "policy_context_fingerprint",
            self.policy_context_fingerprint.strip(),
        )

        if not isinstance(self.reason, str) or _has_control_chars(self.reason):
            raise AuthorizationError("reason must be a valid string.")

    def to_payload(self) -> dict[str, Any]:
        return {
            "approver_id": self.approver_id,
            "decided_at": self.decided_at.astimezone(timezone.utc).isoformat(),
            "requirements_rejected": list(self.requirements_rejected),
            "policy_reference": self.policy_reference,
            "policy_context_fingerprint": self.policy_context_fingerprint,
            "reason": self.reason,
        }


class AuthorizationPolicyEvaluator(Protocol):
    """Injectable machine policy evaluator for opaque task requirements."""

    def evaluate(self, context: AuthorizationContext) -> AuthorizationDecision:
        ...



def evaluate_authorization(
    evaluator: AuthorizationPolicyEvaluator | None,
    context: AuthorizationContext,
) -> AuthorizationDecision:
    """Evaluate authorization with strict fail-closed semantics."""
    if not isinstance(context, AuthorizationContext):
        return AuthorizationDecision(
            outcome=AuthorizationOutcome.UNKNOWN,
            reason="Authorization context is missing or malformed.",
        )

    def unknown(reason: str) -> AuthorizationDecision:
        return AuthorizationDecision(
            outcome=AuthorizationOutcome.UNKNOWN,
            requirements_evaluated=context.requirements,
            policy_context_fingerprint=context.policy_context_fingerprint,
            reason=reason,
        )

    if evaluator is None or not callable(getattr(evaluator, "evaluate", None)):
        return unknown("Authorization policy evaluator is missing or invalid.")

    try:
        decision = evaluator.evaluate(context)
    except Exception as exc:
        return unknown(f"Authorization evaluation failed: {type(exc).__name__}")

    if not isinstance(decision, AuthorizationDecision):
        return unknown("Authorization evaluator returned an invalid decision type.")

    if decision.policy_context_fingerprint != context.policy_context_fingerprint:
        return unknown("Authorization decision policy-context fingerprint mismatch.")

    if (
        set(decision.requirements_evaluated) != set(context.requirements)
        or len(decision.requirements_evaluated) != len(context.requirements)
    ):
        return unknown("Authorization decision did not evaluate all task requirements.")

    evaluated = set(context.requirements)
    unknown_reqs = set(decision.unknown_requirements)
    denied_reqs = set(decision.denied_requirements)
    approval_reqs = set(decision.approval_required_requirements)

    if (
        len(unknown_reqs) != len(decision.unknown_requirements)
        or len(denied_reqs) != len(decision.denied_requirements)
        or len(approval_reqs) != len(decision.approval_required_requirements)
    ):
        return unknown("Authorization decision contains duplicate requirement outcomes.")

    if not (
        unknown_reqs <= evaluated
        and denied_reqs <= evaluated
        and approval_reqs <= evaluated
    ):
        return unknown("Authorization decision contains unevaluated requirements.")

    if (
        unknown_reqs & denied_reqs
        or unknown_reqs & approval_reqs
        or denied_reqs & approval_reqs
    ):
        return unknown("Authorization decision contains conflicting requirement outcomes.")

    valid = {
        AuthorizationOutcome.SATISFIED: not (
            unknown_reqs or denied_reqs or approval_reqs
        ),
        AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL: bool(approval_reqs)
        and not (unknown_reqs or denied_reqs),
        AuthorizationOutcome.DENIED: bool(denied_reqs) and not unknown_reqs,
        AuthorizationOutcome.UNKNOWN: bool(unknown_reqs),
    }

    if not valid[decision.outcome]:
        return unknown("Authorization decision contains contradictory requirement outcomes.")

    return decision



def verify_approval_for_dispatch(
    events: Sequence[Any],
    *,
    requirements: Sequence[str],
    policy_context_fingerprint: str,
) -> tuple[bool, str]:
    """Verify an unrevoked, non-stale human approval exists for dispatch."""
    try:
        expected_reqs = validate_requirements(list(requirements))
    except AuthorizationError as exc:
        return False, f"Task authorization requirements are invalid: {exc}"

    if not isinstance(policy_context_fingerprint, str) or not policy_context_fingerprint.strip():
        return False, "Policy-context fingerprint is missing."

    try:
        ordered = sorted(events, key=lambda item: int(item.sequence))
    except (AttributeError, TypeError, ValueError):
        return False, "Authorization event sequence is malformed."

    latest_approval = None
    latest_invalidation_seq = 0

    for event in ordered:
        try:
            seq = int(event.sequence)
        except (AttributeError, TypeError, ValueError):
            return False, "Authorization event sequence is malformed."

        if seq <= 0:
            return False, "Authorization event sequence is invalid."

        event_type = getattr(event, "event_type", "")

        if event_type in (
            "authorization.revoked",
            "authorization.rejected",
            "authorization.approval_requested",
        ):
            latest_invalidation_seq = max(latest_invalidation_seq, seq)
        elif event_type == "authorization.approved":
            latest_approval = event

    if latest_approval is None:
        return False, "No human approval recorded."

    if latest_invalidation_seq >= int(latest_approval.sequence):
        return False, "Human approval was superseded, rejected, or revoked."

    payload = getattr(latest_approval, "payload", None)
    if not isinstance(payload, Mapping):
        return False, "Approval event payload is malformed."

    approver = payload.get("approver_id")
    if not isinstance(approver, str):
        return False, "Approval approver identity is missing or malformed."

    try:
        normalized_approver = validate_approver_identity(approver)
        covered = validate_requirements(payload.get("requirements_covered", ()))
    except AuthorizationError as exc:
        return False, f"Approval evidence is invalid: {exc}"

    event_actor = getattr(latest_approval, "actor", None)
    if not isinstance(event_actor, str) or event_actor.strip() != normalized_approver:
        return False, "Approval event actor does not match the recorded human approver."

    if len(covered) != len(expected_reqs) or set(covered) != set(expected_reqs):
        return False, "Approval requirements do not match current task requirements."

    if payload.get("policy_context_fingerprint") != policy_context_fingerprint:
        return False, "Approval policy-context fingerprint does not match current context."

    policy_ref = payload.get("policy_reference")
    if not isinstance(policy_ref, str) or not policy_ref.strip():
        return False, "Approval policy reference is missing."

    decided_at = payload.get("decided_at")
    if not isinstance(decided_at, str) or not decided_at.strip():
        return False, "Approval decision timestamp is missing."

    try:
        parsed_timestamp = datetime.fromisoformat(decided_at)
        if parsed_timestamp.tzinfo is None or parsed_timestamp.utcoffset() is None:
            return False, "Approval decision timestamp is not timezone-aware."
    except ValueError:
        return False, "Approval decision timestamp is malformed."

    return True, "Valid human approval verified."



def verify_recovery_authorization(
    events: Sequence[Any],
    *,
    requirements: Sequence[str],
    policy_context_fingerprint: str | None = None,
) -> tuple[bool, str]:
    """Verify original authorization evidence remains valid for recovery."""
    try:
        expected_reqs = validate_requirements(list(requirements))
    except AuthorizationError as exc:
        return False, f"Task authorization requirements are invalid: {exc}"

    if not isinstance(policy_context_fingerprint, str) or not policy_context_fingerprint.strip():
        return False, "Current policy-context fingerprint is missing."

    try:
        ordered = sorted(events, key=lambda item: int(item.sequence))
    except (AttributeError, TypeError, ValueError):
        return False, "Authorization event sequence is malformed."

    latest_claim = None
    latest_approval = None

    for event in ordered:
        try:
            seq = int(event.sequence)
        except (AttributeError, TypeError, ValueError):
            return False, "Authorization event sequence is malformed."

        if seq <= 0:
            return False, "Authorization event sequence is invalid."

        event_type = getattr(event, "event_type", "")

        # Recovery and worker events are never authorization grants.
        if event_type in (
            "authorization.revoked",
            "authorization.rejected",
        ):
            return False, (
                "Authorization was revoked or rejected; recovery is blocked."
            )

        if event_type == "worker.task_claimed":
            latest_claim = event
        elif event_type == "authorization.approved":
            latest_approval = event

    if latest_claim is None:
        return False, "Original authorized worker claim is missing."

    claim_payload = getattr(latest_claim, "payload", None)
    if not isinstance(claim_payload, Mapping):
        return False, "Original claim authorization payload is malformed."

    outcome = claim_payload.get("authorization_outcome")
    if outcome not in (
        AuthorizationOutcome.SATISFIED.value,
        AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL.value,
    ):
        return False, "Original claim has no valid authorization outcome."

    if "requirements" not in claim_payload:
        return False, "Original claim authorization requirements are missing."

    try:
        claimed_reqs = validate_requirements(claim_payload["requirements"])
    except AuthorizationError as exc:
        return False, f"Original claim requirements are malformed: {exc}"

    if (
        len(claimed_reqs) != len(expected_reqs)
        or set(claimed_reqs) != set(expected_reqs)
    ):
        return False, "Task requirements changed since original authorization."

    claimed_fingerprint = claim_payload.get("policy_context_fingerprint")
    if (
        not isinstance(claimed_fingerprint, str)
        or not claimed_fingerprint.strip()
    ):
        return False, "Original claim policy-context fingerprint is missing."

    if claimed_fingerprint != policy_context_fingerprint:
        return False, "Policy context changed since original authorization."

    if outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL.value:
        if latest_approval is None:
            return False, "Original human approval evidence is missing."
        try:
            approval_sequence = int(latest_approval.sequence)
            claim_sequence = int(latest_claim.sequence)
        except (AttributeError, TypeError, ValueError):
            return False, "Original claim or approval sequence is malformed."
        if approval_sequence >= claim_sequence:
            return False, "Human approval was not recorded before the original worker claim."

        ok, reason = verify_approval_for_dispatch(
            ordered,
            requirements=expected_reqs,
            policy_context_fingerprint=claimed_fingerprint,
        )
        if not ok:
            return False, reason
        approval_payload = getattr(latest_approval, "payload", None)
        if not isinstance(approval_payload, Mapping):
            return False, "Original human approval payload is malformed."
        claimed_policy_reference = claim_payload.get("policy_reference")
        if (
            not isinstance(claimed_policy_reference, str)
            or not claimed_policy_reference.strip()
        ):
            return False, "Original claim policy reference is missing."

    return True, "Original authorization evidence remains valid."

