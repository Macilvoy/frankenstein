"""Policy contracts and authorization primitives."""

from .task_authorization import JsonTaskAuthorizationPolicy, TaskAuthorizationPolicyError

from .authorization import (
    ApprovalEvidence,
    AuthenticatedPrincipal,
    AuthenticatedPrincipalProvider,
    AuthorizationContext,
    AuthorizationDecision,
    AuthorizationError,
    AuthorizationOutcome,
    AuthorizationPolicyEvaluator,
    FORBIDDEN_SENSITIVE_KEYS,
    InvalidApproverError,
    RejectionEvidence,
    SensitiveDataError,
    compute_policy_context_fingerprint,
    evaluate_authorization,
    validate_approver_identity,
    validate_no_sensitive_data,
    validate_requirements,
    verify_approval_for_dispatch,
    verify_recovery_authorization,
)

__all__ = [
    "ApprovalEvidence",
    "AuthenticatedPrincipal",
    "AuthenticatedPrincipalProvider",
    "AuthorizationContext",
    "AuthorizationDecision",
    "AuthorizationError",
    "AuthorizationOutcome",
    "AuthorizationPolicyEvaluator",
    "FORBIDDEN_SENSITIVE_KEYS",
    "InvalidApproverError",
    "JsonTaskAuthorizationPolicy",
    "RejectionEvidence",
    "SensitiveDataError",
    "TaskAuthorizationPolicyError",
    "compute_policy_context_fingerprint",
    "evaluate_authorization",
    "validate_approver_identity",
    "validate_no_sensitive_data",
    "validate_requirements",
    "verify_approval_for_dispatch",
    "verify_recovery_authorization",
]
