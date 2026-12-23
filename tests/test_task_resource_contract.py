import pytest

from core.orchestrator.models import TaskRequest, TaskResourceReference
from core.orchestrator.repositories import _request_from_json, _request_json
from core.orchestrator.task_analysis import task_request_fingerprint


def resource(resource_id="local.instructions", checksum="a" * 64):
    return TaskResourceReference(
        id=resource_id,
        type="instruction",
        version="1.2.0",
        checksum=checksum,
    )


def test_task_resource_reference_requires_safe_identity_and_checksum():
    with pytest.raises(ValueError, match="safe identifier"):
        TaskResourceReference("../escape", "instruction", "1.0.0", "a" * 64)
    with pytest.raises(ValueError, match="SHA-256"):
        TaskResourceReference("local.instructions", "instruction", "1.0.0", "bad")
    with pytest.raises(ValueError, match="Unsupported task resource type"):
        TaskResourceReference("local.instructions", "unknown", "1.0.0", "a" * 64)


def test_task_request_rejects_duplicate_task_resource_ids():
    with pytest.raises(ValueError, match="must be unique"):
        TaskRequest("do work", task_resources=(resource(), resource()))


def test_task_resource_references_round_trip_through_task_request_json():
    request = TaskRequest(
        "do work",
        project_id="project-1",
        task_resources=(resource(),),
    )

    restored = _request_from_json(_request_json(request))

    assert restored == request
    assert restored.task_resources[0].checksum == "a" * 64


def test_task_resource_references_are_bound_to_approval_fingerprint():
    original = TaskRequest("do work", task_resources=(resource(),))
    changed = TaskRequest(
        "do work",
        task_resources=(resource(checksum="b" * 64),),
    )

    assert task_request_fingerprint(original) != task_request_fingerprint(changed)

