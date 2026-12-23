import hashlib
import json

import pytest

from core.orchestrator.models import TaskResourceReference
from core.resources.resolver import ResourceResolutionError
from core.resources.task_store import TaskResourceStore


def reference(content="Use the approved workflow."):
    return TaskResourceReference(
        id="local.instructions",
        type="instruction",
        version="1.2.0",
        checksum=hashlib.sha256(content.encode("utf-8")).hexdigest(),
    )


def test_task_resource_store_installs_and_resolves_exact_content(tmp_path):
    store = TaskResourceStore(tmp_path / "task-resources")
    pinned = reference()

    resolved = store.install("task-001", pinned, "Use the approved workflow.")

    assert resolved.content == "Use the approved workflow."
    assert resolved.source == "task"
    assert resolved.manifest["metadata"] == {
        "scope": "task",
        "task_id": "task-001",
    }
    assert resolved.package_path.is_relative_to(tmp_path / "task-resources" / "task-001")
    assert store.resolve("task-001", pinned) == resolved


def test_task_resource_store_is_idempotent_but_rejects_changed_content(tmp_path):
    store = TaskResourceStore(tmp_path / "task-resources")
    pinned = reference()

    first = store.install("task-001", pinned, "Use the approved workflow.")
    second = store.install("task-001", pinned, "Use the approved workflow.")

    assert second == first
    with pytest.raises(ResourceResolutionError, match="checksum mismatch"):
        store.install("task-001", pinned, "Changed after approval.")
    assert store.resolve("task-001", pinned).content == "Use the approved workflow."


def test_task_resource_store_isolates_identical_references_between_tasks(tmp_path):
    store = TaskResourceStore(tmp_path / "task-resources")
    pinned = reference()

    first = store.install("task-001", pinned, "Use the approved workflow.")
    second = store.install("task-002", pinned, "Use the approved workflow.")

    assert first.package_path != second.package_path
    assert "task-001" in first.package_path.parts
    assert "task-002" in second.package_path.parts


def test_task_resource_store_rejects_cross_task_lookup(tmp_path):
    store = TaskResourceStore(tmp_path / "task-resources")
    pinned = reference()
    store.install("task-001", pinned, "Use the approved workflow.")

    with pytest.raises(ResourceResolutionError, match="not found"):
        store.resolve("task-002", pinned)


def test_task_resource_store_detects_package_tampering(tmp_path):
    store = TaskResourceStore(tmp_path / "task-resources")
    pinned = reference()
    resolved = store.install("task-001", pinned, "Use the approved workflow.")
    resolved.content_path.write_text("tampered", encoding="utf-8")

    with pytest.raises(ResourceResolutionError, match="checksum mismatch"):
        store.resolve("task-001", pinned)


def test_task_resource_store_cleans_staging_after_publish_failure(tmp_path, monkeypatch):
    store = TaskResourceStore(tmp_path / "task-resources")
    pinned = reference()

    def fail_rename(source, destination):
        raise OSError("simulated package publication failure")

    monkeypatch.setattr("core.resources.task_store.os.rename", fail_rename)

    with pytest.raises(OSError, match="publication failure"):
        store.install("task-001", pinned, "Use the approved workflow.")

    task_root = store.root / "task-001"
    assert not (task_root / "instructions" / pinned.id / pinned.version).exists()
    assert not list(task_root.rglob(".staging-*"))

    orphaned, problems = store.scan_inventory(())
    assert orphaned == ()
    assert problems == ()


def test_task_resource_store_rejects_unsafe_task_ids(tmp_path):
    store = TaskResourceStore(tmp_path / "task-resources")

    with pytest.raises(ResourceResolutionError, match="safe path segment"):
        store.install("../other-task", reference(), "Use the approved workflow.")
