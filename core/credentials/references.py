from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from core.config.loader import ConfigError, load_config


_LOGICAL_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_CREDENTIAL_TYPE = re.compile(r"^[a-z][a-z0-9_-]*$")
_PROVIDERS = frozenset({"env", "os_credential_store"})
_SCOPES = frozenset({"user-global", "project", "task", "session"})


class CredentialReferenceError(ValueError):
    """Raised when a credential reference registry is invalid."""


@dataclass(frozen=True)
class CredentialReference:
    """A non-secret pointer to a credential managed by an external provider."""

    id: str
    scope: str
    provider: str
    key: str
    type: str | None = None
    metadata: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _LOGICAL_ID.fullmatch(self.id):
            raise CredentialReferenceError(
                f"Invalid logical credential ID: {self.id!r}"
            )

        if not isinstance(self.scope, str) or self.scope not in _SCOPES:
            raise CredentialReferenceError(
                f"Unsupported credential scope: {self.scope!r}"
            )

        if not isinstance(self.provider, str) or self.provider not in _PROVIDERS:
            raise CredentialReferenceError(
                f"Unsupported credential provider: {self.provider!r}"
            )

        if (
            not isinstance(self.key, str)
            or not self.key
            or len(self.key) > 512
            or any(ord(char) < 32 or ord(char) == 127 for char in self.key)
        ):
            raise CredentialReferenceError("Invalid provider credential key.")

        if self.type is not None and (
            not isinstance(self.type, str)
            or not _CREDENTIAL_TYPE.fullmatch(self.type)
            or len(self.type) > 64
        ):
            raise CredentialReferenceError(
                f"Invalid credential type: {self.type!r}"
            )

        if self.metadata is not None:
            if not isinstance(self.metadata, Mapping):
                raise CredentialReferenceError("Credential metadata must be a mapping.")

            metadata = dict(self.metadata)
            tags = metadata.get("tags")
            if tags is not None:
                if not isinstance(tags, (list, tuple)):
                    raise CredentialReferenceError("Credential metadata tags must be a list.")
                metadata["tags"] = tuple(tags)

            object.__setattr__(self, "metadata", MappingProxyType(metadata))


@dataclass(frozen=True)
class CredentialReferenceRegistry:
    """Immutable collection of logical credential references."""

    references: tuple[CredentialReference, ...]

    def __post_init__(self) -> None:
        try:
            references = tuple(self.references)
        except TypeError:
            raise CredentialReferenceError(
                "Credential registry entries must be iterable."
            ) from None

        if not all(isinstance(item, CredentialReference) for item in references):
            raise CredentialReferenceError(
                "Registry entries must be CredentialReference instances."
            )

        ids = [reference.id for reference in references]
        if len(ids) != len(set(ids)):
            raise CredentialReferenceError(
                "Credential registry contains duplicate logical IDs."
            )

        object.__setattr__(self, "references", references)

    def get(self, credential_id: str) -> CredentialReference:
        """Return a reference by logical ID."""
        for reference in self.references:
            if reference.id == credential_id:
                return reference
        raise KeyError(credential_id)

    def __len__(self) -> int:
        return len(self.references)

    def __iter__(self):
        return iter(self.references)


def credential_references_from_data(
    data: dict[str, Any],
) -> CredentialReferenceRegistry:
    """Validate and construct a registry from an in-memory mapping."""
    from core.config.loader import validate_config

    try:
        validate_config(data, "credential-references")
        references = tuple(
            CredentialReference(
                id=credential_id,
                scope=entry["scope"],
                provider=entry["provider"],
                key=entry["key"],
                type=entry.get("type"),
                metadata=entry.get("metadata"),
            )
            for credential_id, entry in data["credentials"].items()
        )
        return CredentialReferenceRegistry(references)
    except ConfigError as exc:
        raise CredentialReferenceError(str(exc)) from exc
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, CredentialReferenceError):
            raise
        raise CredentialReferenceError(
            f"Invalid credential reference registry: {exc}"
        ) from exc


def load_credential_references(
    path: str | Path,
) -> CredentialReferenceRegistry:
    """Load and validate a credential reference registry from JSON or YAML."""
    try:
        data = load_config(path, "credential-references")
    except ConfigError as exc:
        raise CredentialReferenceError(str(exc)) from exc

    return credential_references_from_data(data)
