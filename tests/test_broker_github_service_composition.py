"""Trusted composition tests for the fixed GitHub metadata broker."""

from core.credentials.broker_github import (
    GitHubRepositoryMetadataOperation,
    create_github_repository_metadata_invocation_service,
)


class _Repository:
    def get_broker_execution_snapshot(self, task_id, attempt_id):
        raise AssertionError("Snapshot lookup is deferred until invocation.")


def test_github_metadata_service_registers_only_the_fixed_operation():
    # The service factory must not reconstruct or widen the operation. Its
    # already-validated handler is the sole immutable registration.
    operation = object.__new__(GitHubRepositoryMetadataOperation)
    service = create_github_repository_metadata_invocation_service(
        repository=_Repository(),
        operation=operation,
        requester_id="frankenstein-worker",
    )

    assert service._dispatcher._registry.operation_ids == (
        "github.repository.read_metadata.v1",
    )
    assert service._dispatcher._registry.resolve(
        "github.repository.read_metadata.v1"
    ) is operation
    assert service._context_factory._requester_id == "frankenstein-worker"


def test_github_metadata_service_rejects_untrusted_handler_type():
    try:
        create_github_repository_metadata_invocation_service(
            repository=_Repository(),
            operation=object(),
            requester_id="frankenstein-worker",
        )
    except TypeError as exc:
        assert "trusted GitHub repository metadata operation" in str(exc)
    else:
        raise AssertionError("Untrusted operation type was accepted.")
