"""Explicit opt-in worker registry composition for detached Windows harnesses."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from integrations.codex import CodexAdapter
from integrations.hermes import HermesAdapter
from integrations.omp import OmpAdapter
from integrations.registry import HarnessRegistry, build_default_harness_registry


def build_windows_supervisor_harness_registry(
    *,
    hermes_executable: str | None,
    omp_executable: str | None,
    hermes_launch_provider: Callable[..., Any],
    omp_launch_provider: Callable[..., Any],
    hermes_persistence_factory: Callable[[str], Callable[[bytes, int], bool]],
    omp_persistence_factory: Callable[[str], Callable[[bytes, int], bool]],
    hermes_terminal_commit: Callable[[Any, Any], bool],
    omp_terminal_commit: Callable[[Any, Any], bool],
) -> HarnessRegistry:
    """Build the normal registry with detached supervision explicitly enabled.

    Each launch provider must already be bound to its deployment trust,
    worker identity, harness identity and configured supervisor executable.
    Persistence factories must commit output batches durably before returning
    True; the bridge will not advance the remote cursor otherwise.
    """
    providers = (
        ("hermes", hermes_launch_provider, hermes_persistence_factory, hermes_terminal_commit),
        ("omp", omp_launch_provider, omp_persistence_factory, omp_terminal_commit),
    )
    for harness_id, launch, persist, terminal_commit in providers:
        if not callable(launch) or not callable(persist) or not callable(terminal_commit):
            raise TypeError(f"{harness_id} launch and persistence providers must be callable")
        configured_harness = getattr(launch, "_harness_id", harness_id)
        if configured_harness != harness_id:
            raise ValueError(f"{harness_id} launch provider is bound to another harness")

    specs = build_default_harness_registry().list_specs()
    return HarnessRegistry(
        specs=specs,
        adapters=(
            CodexAdapter(),
            HermesAdapter(
                hermes_executable,
                detached_launch=hermes_launch_provider,
                detached_persistence_factory=hermes_persistence_factory,
                detached_terminal_commit=hermes_terminal_commit,
            ),
            OmpAdapter(
                omp_executable,
                detached_launch=omp_launch_provider,
                detached_persistence_factory=omp_persistence_factory,
                detached_terminal_commit=omp_terminal_commit,
            ),
        ),
    )
