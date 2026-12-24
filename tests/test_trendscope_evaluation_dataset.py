from core.evaluation.datasets import (
    TREND_SCOPE_BASELINE_WORKLOADS,
    TREND_SCOPE_DATASET_VERSION,
    get_trendscope_baseline_workloads,
)


def test_trendscope_baseline_dataset_is_versioned_and_has_unique_workloads():
    workloads = get_trendscope_baseline_workloads()
    assert workloads is TREND_SCOPE_BASELINE_WORKLOADS
    assert len(workloads) >= 5
    identifiers = [workload.workload_id for workload in workloads]
    assert len(identifiers) == len(set(identifiers))
    assert all(workload.dataset_version == TREND_SCOPE_DATASET_VERSION for workload in workloads)


def test_trendscope_workload_metadata_has_acceptance_and_no_prompt_payloads():
    for workload in TREND_SCOPE_BASELINE_WORKLOADS:
        assert workload.acceptance_criteria
        assert workload.expected_outcome
        assert workload.evaluation_method
        assert workload.privacy_classification
        assert not hasattr(workload, "prompt")
        assert not hasattr(workload, "context")
