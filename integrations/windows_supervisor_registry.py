"""Explicit opt-in worker registry composition for detached Windows harnesses."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from integrations.codex import CodexAdapter
from integrations.hermes import HermesAdapter
from integrations.omp import OmpAdapter
from integrations.windows_supervisor_adapter import DetachedSupervisorAdapterBridge
from integrations.registry import HarnessRegistry, build_default_harness_registry


def build_windows_supervisor_harness_registry(
    *,
    hermes_executable: str | None,
    omp_executable: str | None,
    hermes_launch_provider: Callable[..., Any],
    omp_launch_provider: Callable[..., Any],
    hermes_persistence_factory: Callable[[str], Callable[[bytes, int], bool]],
    omp_persistence_factory: Callable[[str], Callable[[bytes, int], bool]],
    hermes_reconnect_provider: Any | None = None,
    omp_reconnect_provider: Any | None = None,
) -> HarnessRegistry:
    """Build the normal registry with detached supervision explicitly enabled.

    Each launch provider must already be bound to its deployment trust,
    worker identity, harness identity and configured supervisor executable.
    Persistence factories must commit output batches durably before returning
    True; the bridge will not advance the remote cursor otherwise.
    """
    providers = (
        ("hermes", hermes_launch_provider, hermes_persistence_factory),
        ("omp", omp_launch_provider, omp_persistence_factory),
    )
    for harness_id, launch, persist in providers:
        if not callable(launch) or not callable(persist):
            raise TypeError(f"{harness_id} launch and persistence providers must be callable")
        configured_harness = getattr(launch, "_harness_id", harness_id)
        if configured_harness != harness_id:
            raise ValueError(f"{harness_id} launch provider is bound to another harness")

    specs = build_default_harness_registry().list_specs()
    hermes_command_adapter = HermesAdapter(hermes_executable)
    omp_command_adapter = OmpAdapter(omp_executable)
    hermes_provider = DetachedSupervisorAdapterBridge(
        harness_id="hermes",
        launch=hermes_launch_provider,
        command_builder=lambda request: tuple(hermes_command_adapter._build_command(request)),
        persistence_factory=hermes_persistence_factory,
        reconnect_provider=hermes_reconnect_provider,
    )
    omp_provider = DetachedSupervisorAdapterBridge(
        harness_id="omp",
        launch=omp_launch_provider,
        command_builder=lambda request: tuple(omp_command_adapter._build_command(request)),
        persistence_factory=omp_persistence_factory,
        reconnect_provider=omp_reconnect_provider,
    )
    return HarnessRegistry(
        specs=specs,
        adapters=(
            CodexAdapter(),
            HermesAdapter(hermes_executable, execution_provider=hermes_provider),
            OmpAdapter(omp_executable, execution_provider=omp_provider),
        ),
    )
            OmpAdapter(
                omp_executable,
                detached_launch=omp_launch_provider,
                detached_persistence_factory=omp_persistence_factory,
                detached_reconnect_provider=omp_reconnect_provider,
            ),
        ),
    )
