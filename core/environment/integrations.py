from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Iterable, Mapping

from .models import DependencySpec


@dataclass(frozen=True)
class IntegrationSpec:
    """Describes an optional integration without activating or installing it."""

    identifier: str
    display_name: str
    description: str
    integration_type: str
    default_install: bool = True
    default_enabled: bool = True
    optional: bool = True
    activation_mode: str = "eligible_operations"
    dependencies: tuple[DependencySpec, ...] = ()
    capabilities: tuple[str, ...] = ()
    install_notes: str = ""
    python_version: str | None = None

    def __post_init__(self) -> None:
        if not self.identifier or self.identifier.strip() != self.identifier:
            raise ValueError("Integration identifier must be non-empty and trimmed.")
        if not self.identifier.replace("-", "").replace("_", "").isalnum():
            raise ValueError(f"Invalid integration identifier: {self.identifier!r}")
        if self.integration_type not in {
            "python_package",
            "external_tool",
            "mcp_server",
            "hybrid",
        }:
            raise ValueError(
                f"Unsupported integration type: {self.integration_type!r}"
            )
        if self.python_version is not None and not re.fullmatch(
            r"\d+\.\d+", self.python_version
        ):
            raise ValueError("Python version must use MAJOR.MINOR format.")
        if self.activation_mode not in {
            "eligible_operations",
            "on_demand",
            "background_service",
        }:
            raise ValueError(
                f"Unsupported activation mode: {self.activation_mode!r}"
            )
        dependency_ids = [item.identifier for item in self.dependencies]
        if len(dependency_ids) != len(set(dependency_ids)):
            raise ValueError("An integration cannot repeat dependency identifiers.")


@dataclass(frozen=True)
class IntegrationStatus:
    identifier: str
    registered: bool
    installed: bool | None = None
    enabled: bool = False
    enabled_by_default: bool = False
    active: bool | None = False
    healthy: bool | None = None
    diagnostic: str = ""


class IntegrationRegistry:
    """Deterministic registry for integration definitions and dependency metadata."""

    def __init__(self, integrations: Iterable[IntegrationSpec] = ()) -> None:
        self._integrations: dict[str, IntegrationSpec] = {}
        for integration in integrations:
            self.register(integration)

    def register(self, integration: IntegrationSpec) -> None:
        key = integration.identifier.casefold()
        if key in self._integrations:
            raise ValueError(
                f"Integration already registered: {integration.identifier}"
            )
        self._integrations[key] = integration

    def get(self, identifier: str) -> IntegrationSpec:
        try:
            return self._integrations[identifier.casefold()]
        except KeyError as exc:
            raise KeyError(f"Unknown integration: {identifier}") from exc

    def contains(self, identifier: str) -> bool:
        return identifier.casefold() in self._integrations

    def list_all(self) -> tuple[IntegrationSpec, ...]:
        return tuple(
            self._integrations[key] for key in sorted(self._integrations)
        )

    def default_install_candidates(self) -> tuple[IntegrationSpec, ...]:
        return tuple(
            item for item in self.list_all() if item.default_install
        )

    def dependencies_for(
        self, identifiers: Iterable[str] | None = None
    ) -> tuple[DependencySpec, ...]:
        selected = (
            self.list_all()
            if identifiers is None
            else tuple(self.get(identifier) for identifier in identifiers)
        )
        unique: dict[str, DependencySpec] = {}
        for integration in selected:
            for dependency in integration.dependencies:
                unique.setdefault(dependency.identifier, dependency)
        return tuple(unique[key] for key in sorted(unique))

    def as_mapping(self) -> Mapping[str, IntegrationSpec]:
        return dict(self._integrations)


def build_default_registry() -> IntegrationRegistry:
    """Return the built-in optional integration catalog.

    Installation details for external tools are intentionally not guessed.
    They must be added after their source, versioning, and verification
    requirements have been confirmed.
    """
    return IntegrationRegistry(
        (
            IntegrationSpec(
                identifier="rtk",
                display_name="RTK",
                description="Reduce command and tool-output token overhead.",
                integration_type="external_tool",
                capabilities=("command_output_optimization",),
                install_notes=(
                    "Resolve the supported release and platform-specific "
                    "installation method before installing."
                ),
            ),
            IntegrationSpec(
                identifier="caveman",
                display_name="Caveman",
                description="Optimize eligible agent interaction and prompting.",
                integration_type="external_tool",
                capabilities=("prompt_optimization",),
                install_notes=(
                    "Verify the canonical distribution and supported runtime "
                    "before installing."
                ),
            ),
            IntegrationSpec(
                identifier="llmlingua",
                display_name="LLMLingua",
                python_version="3.12",
                description="Provide conservative, task-aware semantic compression.",
                integration_type="python_package",
                capabilities=("semantic_compression",),
                dependencies=(
                    DependencySpec(
                        identifier="llmlingua",
                        distribution="llmlingua",
                        import_name="llmlingua",
                        constraints=("transformers>=4.26,<5",),
                    ),
                ),
                install_notes=(
                    "Install only into a Frankenstein-managed isolated "
                    "environment. Model weights must remain lazy-loaded."
                ),
            ),
            IntegrationSpec(
                identifier="hindsight",
                display_name="Hindsight",
                description=(
                    "Provide project-isolated, read-only persistent memory "
                    "through a locally managed API process."
                ),
                integration_type="python_package",
                default_install=False,
                default_enabled=True,
                activation_mode="background_service",
                capabilities=("project_memory_retrieval",),
                dependencies=(
                    DependencySpec(
                        identifier="hindsight-api",
                        distribution="hindsight-api",
                        import_name="hindsight_api",
                        version_specifier=">=1.3,<2",
                        install_timeout_seconds=1800,
                    ),
                ),
                install_notes=(
                    "Install only into Frankenstein's isolated Python "
                    "environment. The API uses its own pg0 data directory "
                    "under %LOCALAPPDATA%\\Frankenstein\\data\\hindsight; "
                    "it never reuses another project's environment."
                ),
                python_version="3.12",
            ),
            IntegrationSpec(
                identifier="tokensave",
                display_name="TokenSave",
                description=(
                    "Provide code intelligence, semantic retrieval, and "
                    "context-building capabilities."
                ),
                integration_type="mcp_server",
                capabilities=(
                    "code_intelligence",
                    "semantic_search",
                    "change_impact",
                ),
                install_notes=(
                    "Verify server distribution, MCP contract, privacy, "
                    "telemetry, and exposed tool subset before activation."
                ),
            ),
        )
    )


DEFAULT_INTEGRATION_REGISTRY = build_default_registry()
