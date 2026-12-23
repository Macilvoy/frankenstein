"""Registry and compatibility baseline for harness adapters."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping

from .contracts import HarnessAdapter
from .codex import CodexAdapter
from .hermes import HermesAdapter
from .omp import OmpAdapter


@dataclass(frozen=True, slots=True)
class HarnessSpec:
    identifier: str
    display_name: str
    required: bool = True
    integration_status: str = "not_implemented"
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.identifier or self.identifier.strip() != self.identifier:
            raise ValueError("Invalid harness identifier")
        if not self.display_name.strip():
            raise ValueError("Harness display name is required")
        if self.integration_status not in {
            "not_implemented", "implemented", "configured", "verified",
        }:
            raise ValueError("Invalid integration status")


class HarnessRegistry:
    """Separates compatibility targets from installed adapter instances."""

    def __init__(
        self,
        specs: Iterable[HarnessSpec] = (),
        adapters: Iterable[HarnessAdapter] = (),
        completion_store: object | None = None,
    ) -> None:
        self._specs: dict[str, HarnessSpec] = {}
        self._adapters: dict[str, HarnessAdapter] = {}
        if completion_store is not None:
            for method in ("persist_intent", "has_terminal_ack", "mark_acknowledged"):
                if not callable(getattr(completion_store, method, None)):
                    raise TypeError(f"completion_store must provide {method}()")
        self.completion_store = completion_store
        for spec in specs:
            self.register_spec(spec)
        for adapter in adapters:
            self.register_adapter(adapter)

    def register_spec(self, spec: HarnessSpec) -> None:
        key = spec.identifier.casefold()
        if key in self._specs:
            raise ValueError(f"Harness already registered: {spec.identifier}")
        self._specs[key] = spec

    def register_adapter(self, adapter: HarnessAdapter) -> None:
        identifier = adapter.identifier
        key = identifier.casefold()
        if key not in self._specs:
            raise KeyError(f"No compatibility specification for {identifier}")
        if key in self._adapters:
            raise ValueError(f"Adapter already registered: {identifier}")
        for method in ("inspect", "start", "get_result", "cancel"):
            if not callable(getattr(adapter, method, None)):
                raise TypeError(f"Adapter {identifier} lacks {method}()")
        self._adapters[key] = adapter

    def get_spec(self, identifier: str) -> HarnessSpec:
        try:
            return self._specs[identifier.casefold()]
        except KeyError:
            raise KeyError(f"Unknown harness: {identifier}") from None

    def get_adapter(self, identifier: str) -> HarnessAdapter | None:
        self.get_spec(identifier)
        return self._adapters.get(identifier.casefold())

    def list_specs(self) -> tuple[HarnessSpec, ...]:
        return tuple(self._specs[k] for k in sorted(self._specs))

    def list_adapters(self) -> tuple[HarnessAdapter, ...]:
        return tuple(self._adapters[k] for k in sorted(self._adapters))

    def is_implemented(self, identifier: str) -> bool:
        return self.get_adapter(identifier) is not None

    def as_mapping(self) -> Mapping[str, HarnessSpec]:
        return dict(self._specs)


def build_default_harness_registry() -> HarnessRegistry:
    """Harness specifications and currently implemented adapters."""
    specs = (
        HarnessSpec("codex", "Codex", notes="Implemented; live end-to-end execution validated."),
        HarnessSpec("claude-code", "Claude Code"),
        HarnessSpec("pi", "Pi"),
        HarnessSpec("antigravity", "Antigravity"),
        HarnessSpec("chatgpt", "ChatGPT"),
        HarnessSpec(
            "hermes", "Hermes",
            notes="Implemented; standalone and live coordinator execution validated.",
        ),
        HarnessSpec(
            "omp", "Oh My Pi",
            notes="Implemented; standalone and live coordinator execution validated.",
        ),
        HarnessSpec("mistral-vibe", "Mistral Vibe"),
    )
    return HarnessRegistry(
        specs=specs,
        adapters=(CodexAdapter(), HermesAdapter(), OmpAdapter()),
    )


DEFAULT_HARNESS_REGISTRY = build_default_harness_registry()
