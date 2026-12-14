from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from core.context.models import ContextRequest


@dataclass(frozen=True)
class ProviderContextRecord:
    """A source-grounded record returned by a memory or knowledge provider."""

    record_id: str
    title: str
    content: str
    source_name: str
    project_id: str | None = None
    checkout_location_id: str | None = None
    resource_id: str | None = None
    package_path: str | None = None
    content_path: str | None = None
    data_class: str | None = None
    required_authorization_scopes: tuple[str, ...] = ()


class MemoryProvider(Protocol):
    """Retrieves persistent experience and agent memory."""

    def retrieve(self, request: ContextRequest) -> tuple[ProviderContextRecord, ...]:
        ...


class KnowledgeProvider(Protocol):
    """Retrieves structured, source-grounded knowledge."""

    def retrieve(self, request: ContextRequest) -> tuple[ProviderContextRecord, ...]:
        ...
