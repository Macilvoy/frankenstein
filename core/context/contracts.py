from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from core.context.models import ContextRequest, ContextResult
from core.projects.runtime import ProjectRuntime


CONTEXT_CONTRACT_VERSION = 1


@runtime_checkable
class ContextEngineProtocol(Protocol):
    """Stable context-preparation boundary consumed by orchestration."""

    def build(
        self,
        request: ContextRequest,
        *,
        project_runtime: ProjectRuntime | None = None,
    ) -> ContextResult:
        """Prepare context without taking ownership of task state."""
        ...

    def invalidate_cache(
        self,
        source_root: str | Path | None = None,
    ) -> None:
        """Invalidate cached data for one checkout or all checkouts."""
        ...

    def close(self) -> None:
        """Release resources owned by this context provider."""
        ...
