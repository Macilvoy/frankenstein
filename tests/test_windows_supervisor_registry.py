from integrations.windows_supervisor_registry import build_windows_supervisor_harness_registry


def _provider(harness_id):
    def launch(*_args):
        return None
    launch._harness_id = harness_id
    return launch


def _persist(_execution_id):
    return lambda _payload, _sequence: True


def test_registry_composes_detached_hermes_and_omp_without_changing_codex():
    registry = build_windows_supervisor_harness_registry(
        hermes_executable=r"C:\\Tools\\hermes.exe",
        omp_executable=r"C:\\Tools\\omp.exe",
        hermes_launch_provider=_provider("hermes"),
        omp_launch_provider=_provider("omp"),
        hermes_persistence_factory=_persist,
        omp_persistence_factory=_persist,
    )

    assert registry.get_adapter("hermes")._detached_bridge is not None
    assert registry.get_adapter("omp")._detached_bridge is not None
    assert registry.get_adapter("codex").identifier == "codex"


def test_registry_requires_both_explicit_providers():
    import pytest

    with pytest.raises(TypeError, match="providers must be callable"):
        build_windows_supervisor_harness_registry(
            hermes_executable=None,
            omp_executable=None,
            hermes_launch_provider=None,
            omp_launch_provider=_provider("omp"),
            hermes_persistence_factory=_persist,
            omp_persistence_factory=_persist,
        )


def test_registry_rejects_provider_bound_to_wrong_harness():
    import pytest

    with pytest.raises(ValueError, match="bound to another harness"):
        build_windows_supervisor_harness_registry(
            hermes_executable=None,
            omp_executable=None,
            hermes_launch_provider=_provider("omp"),
            omp_launch_provider=_provider("omp"),
            hermes_persistence_factory=_persist,
            omp_persistence_factory=_persist,
        )


def test_registry_exposes_live_reconnect_only_for_explicit_provider():
    from integrations.contracts import ExecutionRecoveryCapability

    class ReconnectProvider:
        def reconnect(self, *, task_id, attempt_id):
            raise AssertionError("provider is capability-only in this test")

    registry = build_windows_supervisor_harness_registry(
        hermes_executable=None, omp_executable=None,
        hermes_launch_provider=_provider("hermes"),
        omp_launch_provider=_provider("omp"),
        hermes_persistence_factory=_persist,
        omp_persistence_factory=_persist,
        hermes_reconnect_provider=ReconnectProvider(),
    )

    assert registry.get_adapter("hermes").recovery_capabilities == frozenset({
        ExecutionRecoveryCapability.LIVE_PROCESS_REATTACHMENT,
    })
    assert registry.get_adapter("omp").recovery_capabilities == frozenset()
