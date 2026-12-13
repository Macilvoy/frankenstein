"""Explicit and audited credential validation operations."""

from __future__ import annotations

from typing import Callable

from .authorization import (
    CredentialAuthorizationRequest,
    CredentialAuthorizer,
)
from .providers import CredentialValue
from .references import (
    CredentialReference,
    CredentialReferenceRegistry,
)
from .scope import CredentialProviderRegistry


class CredentialValidationError(RuntimeError):
    """Safe credential validation failure."""


class CredentialValidationService:
    """Validate references, provider readiness, and explicit authentication."""

    def __init__(
        self,
        *,
        references: CredentialReferenceRegistry,
        provider_registry: CredentialProviderRegistry,
        authorizer: CredentialAuthorizer,
        audit_storage,
        authentication_test: Callable[[CredentialValue], bool] | None = None,
    ) -> None:
        if not isinstance(references, CredentialReferenceRegistry):
            raise CredentialValidationError("Invalid reference registry.")
        if not isinstance(provider_registry, CredentialProviderRegistry):
            raise CredentialValidationError("Invalid provider registry.")
        if not isinstance(authorizer, CredentialAuthorizer):
            raise CredentialValidationError("Invalid credential authorizer.")
        if not callable(getattr(audit_storage, "append", None)):
            raise CredentialValidationError("Invalid audit storage.")
        if authentication_test is not None and not callable(authentication_test):
            raise CredentialValidationError("Invalid authentication callback.")

        self._references = references
        self._providers = provider_registry
        self._authorizer = authorizer
        self._audit = audit_storage
        self._authentication_test = authentication_test

    @staticmethod
    def _operation_request(request, credential_id, operation):
        if not isinstance(request, CredentialAuthorizationRequest):
            raise CredentialValidationError("Invalid authorization request.")
        if request.credential_id != credential_id:
            raise CredentialValidationError("Credential identity mismatch.")

        return CredentialAuthorizationRequest(
            credential_id=request.credential_id,
            execution_id=request.execution_id,
            role=request.role,
            harness=request.harness,
            operation=operation,
            requester_id=request.requester_id,
            requester_kind=request.requester_kind,
            project_id=request.project_id,
            task_id=request.task_id,
        )

    def _reference(self, credential_id, request):
        try:
            reference = self._references.get(credential_id)
        except Exception:
            raise CredentialValidationError(
                "Credential reference is unavailable."
            ) from None

        if not isinstance(reference, CredentialReference):
            raise CredentialValidationError("Credential reference is invalid.")

        if reference.scope != self._audit.scope:
            raise CredentialValidationError(
                "Credential and audit scopes do not match."
            )

        if reference.scope not in ("user-global", "project"):
            raise CredentialValidationError(
                "This audit store does not support this credential scope."
            )

        if reference.scope == "project" and request.project_id != self._audit.owner_id:
            raise CredentialValidationError(
                "Credential and audit project owners do not match."
            )

        if reference.id != credential_id:
            raise CredentialValidationError("Credential identity mismatch.")

        return reference

    def _record(self, request, event_type, outcome, reason_code):
        try:
            self._audit.append(
                event_type=event_type,
                credential_id=request.credential_id,
                actor_type=request.requester_kind,
                actor_id=request.requester_id,
                execution_id=request.execution_id,
                harness_id=request.harness,
                outcome=outcome,
                reason_code=reason_code,
            )
        except Exception:
            raise CredentialValidationError(
                "Credential validation audit write failed."
            ) from None

    def _authorize(self, request):
        try:
            decision = self._authorizer.authorize(request)
        except Exception:
            decision = None

        if decision is None or decision.authorized is not True:
            self._record(
                request,
                "credential.authorization",
                "denied",
                "authorization_denied",
            )
            raise CredentialValidationError("Credential validation was denied.")

    def validate_reference(self, credential_id, request) -> bool:
        request = self._operation_request(
            request, credential_id, "validate_reference"
        )
        self._authorize(request)
        self._reference(credential_id, request)
        self._record(
            request, "credential.validated", "success", "reference_valid"
        )
        return True

    def check_provider(self, credential_id, request) -> bool:
        request = self._operation_request(
            request, credential_id, "check_provider"
        )
        self._authorize(request)
        reference = self._reference(credential_id, request)

        # Persist the attempt before calling the provider.
        self._record(
            request,
            "credential.provider_checked",
            "started",
            "provider_check_started",
        )

        available = False
        try:
            provider = self._providers.get(reference.provider)
            checker = getattr(provider, "check_available", None)
            available = callable(checker) and checker(reference) is True
        except Exception:
            available = False

        self._record(
            request,
            "credential.provider_checked",
            "success" if available else "failure",
            "provider_available" if available else "provider_unavailable",
        )
        return available

    def test_authentication(
        self,
        credential_id,
        request,
        *,
        confirm_authentication_test=False,
    ) -> bool:
        request = self._operation_request(
            request, credential_id, "validate_authentication"
        )

        if confirm_authentication_test is not True:
            raise CredentialValidationError(
                "Authentication testing requires explicit confirmation."
            )
        if request.requester_kind != "human":
            raise CredentialValidationError(
                "Authentication testing requires a human requester."
            )
        if self._authentication_test is None:
            raise CredentialValidationError(
                "No authentication test callback is configured."
            )

        self._authorize(request)
        reference = self._reference(credential_id, request)

        # No credential is resolved until authorization and durable audit pass.
        self._record(
            request,
            "credential.authentication_tested",
            "started",
            "authentication_test_started",
        )

        success = False
        try:
            provider = self._providers.get(reference.provider)
            value = provider.resolve(reference)
            if not isinstance(value, CredentialValue):
                raise TypeError
            success = self._authentication_test(value) is True
        except Exception:
            success = False

        self._record(
            request,
            "credential.authentication_tested",
            "success" if success else "failure",
            "authentication_succeeded" if success else "authentication_failed",
        )
        return success
