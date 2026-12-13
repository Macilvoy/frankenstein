from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class CredentialAuthorizationError(ValueError):
    """Invalid credential authorization request or policy."""


@dataclass(frozen=True, slots=True)
class CredentialAuthorizationRequest:
    credential_id: str
    execution_id: str
    role: str
    harness: str
    operation: str
    requester_id: str
    requester_kind: str
    project_id: str | None = None
    task_id: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "credential_id", "execution_id", "role",
            "harness", "operation", "requester_id",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise CredentialAuthorizationError(
                    f"Invalid authorization request field: {name}."
                )

        if self.requester_kind not in ("human", "agent", "system"):
            raise CredentialAuthorizationError(
                "Invalid authorization requester kind."
            )

        for name in ("project_id", "task_id"):
            value = getattr(self, name)
            if value is not None and (
                not isinstance(value, str) or not value.strip()
            ):
                raise CredentialAuthorizationError(
                    f"Invalid authorization request field: {name}."
                )


class CredentialPolicy(Protocol):
    def authorize(
        self, request: CredentialAuthorizationRequest
    ) -> bool:
        ...


@dataclass(frozen=True, slots=True)
class CredentialAuthorizationDecision:
    authorized: bool
    evaluated_layers: tuple[str, ...]
    denied_layers: tuple[str, ...]
    reason: str


class CredentialAuthorizer:
    """All four independent policy layers must explicitly permit access."""

    LAYERS = ("user", "project", "task", "harness")

    def __init__(
        self,
        *,
        user_policy: CredentialPolicy | None = None,
        project_policy: CredentialPolicy | None = None,
        task_policy: CredentialPolicy | None = None,
        harness_policy: CredentialPolicy | None = None,
    ) -> None:
        self._policies = {
            "user": user_policy,
            "project": project_policy,
            "task": task_policy,
            "harness": harness_policy,
        }

        for layer, policy in self._policies.items():
            if policy is not None and not callable(
                getattr(policy, "authorize", None)
            ):
                raise CredentialAuthorizationError(
                    f"Invalid {layer} authorization policy."
                )

    def authorize(
        self, request: CredentialAuthorizationRequest
    ) -> CredentialAuthorizationDecision:
        if not isinstance(request, CredentialAuthorizationRequest):
            raise CredentialAuthorizationError(
                "Invalid credential authorization request."
            )

        evaluated = []
        denied = []

        for layer in self.LAYERS:
            evaluated.append(layer)
            policy = self._policies[layer]

            if policy is None:
                denied.append(layer)
                continue

            try:
                result = policy.authorize(request)
            except Exception:
                denied.append(layer)
                continue

            if result is not True:
                denied.append(layer)

        authorized = not denied
        return CredentialAuthorizationDecision(
            authorized=authorized,
            evaluated_layers=tuple(evaluated),
            denied_layers=tuple(denied),
            reason=(
                "All authorization layers permitted the operation."
                if authorized
                else "Credential access denied by one or more authorization layers."
            ),
        )
