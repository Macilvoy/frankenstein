from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class IntegrationRuntimeState:
    """Observed runtime state; unknown values must remain None."""

    active: bool | None
    healthy: bool | None
    diagnostic: str = ""


class IntegrationRuntimeAdapter(Protocol):
    """Integration-specific runtime operations owned by an adapter."""

    def inspect(self) -> IntegrationRuntimeState:
        ...

    def activate(self) -> None:
        ...

    def deactivate(self) -> None:
        ...
