from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from core.projects.location_registry import (
    ProjectLocationRegistry,
    ProjectNotRegisteredError,
)
from core.resources.history import ResourceLockHistory
from core.orchestrator.models import TaskResourceReference
from core.resources.task_store import TaskResourceStore
from core.resources.catalog import ResourceCatalog
from core.resources.resolver import ResourceResolver
from core.resources.updates import ResourceUpdateError, ResourceUpdateManager
from core.resources.service import (
    ProjectResourceService,
    ProjectResourceServiceError,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "docs" / "examples" / "project-configs" / "sample-project"


def make_project(tmp_path: Path, name: str = "checkout") -> Path:
    target = tmp_path / name
    shutil.copytree(EXAMPLE, target)
    lock = {
        "schema_version": 1,
        "lock_version": 1,
        "generated_by": "resource-service-test",
        "resources": [{
            "id": "core.safety-baseline",
            "type": "instruction",
            "version": "1.0.0",
            "source": "builtin",
        }],
    }
    (target / ".frankenstein" / "resource-lock.yaml").write_text(
        yaml.safe_dump(lock, sort_keys=False), encoding="utf-8"
    )
    return target


def _retention_inventory_in_separate_process(registry_dir, started, result_queue):
    try:
        registry = ProjectLocationRegistry(registry_dir=Path(registry_dir))
        started.set()
        inventory = ProjectResourceService.retention_inventory(
            registry=registry
        )
        result_queue.put((
            "ok",
            inventory.complete,
            len(inventory.references),
            inventory.problems,
        ))
    except BaseException as exc:
        result_queue.put(("error", f"{type(exc).__name__}: {exc}"))


def test_service_is_bound_to_verified_registered_checkout(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    location = registry.register(checkout)
    global_root = tmp_path / "global"
    global_root.mkdir()

    service = ProjectResourceService.for_registered_project(
        "sample-project", builtin_root=ROOT / "resources",
        global_root=global_root, registry=registry,
        location_id=location.location_id,
    )
    assert service.project_id == "sample-project"
    assert service.location_id == location.location_id
    assert service.lock_path == checkout.resolve() / ".frankenstein" / "resource-lock.yaml"


def test_service_rejects_unregistered_project(tmp_path):
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    global_root = tmp_path / "global"
    global_root.mkdir()
    with pytest.raises(ProjectNotRegisteredError):
        ProjectResourceService.for_registered_project(
            "sample-project", builtin_root=ROOT / "resources",
            global_root=global_root, registry=registry,
        )


def test_retention_inventory_includes_registered_checkout_and_never_prunes(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    location = registry.register(checkout)

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert inventory.complete
    assert inventory.inspected_locations == (("sample-project", location.location_id),)
    assert any(
        item.resource_id == "core.safety-baseline"
        and item.version == "1.0.0"
        and item.lock_kind == "current"
        for item in inventory.references
    )
    assert inventory.safe_to_prune == ()


def test_retention_inventory_waits_for_cross_process_resource_transition(tmp_path):
    import multiprocessing
    import queue as queue_module

    checkout = make_project(tmp_path)
    registry_dir = tmp_path / "registry"
    registry = ProjectLocationRegistry(registry_dir=registry_dir)
    registry.register(checkout)
    lock_path = checkout / ".frankenstein" / "resource-lock.yaml"

    context = multiprocessing.get_context("spawn")
    started = context.Event()
    result_queue = context.Queue()
    process = context.Process(
        target=_retention_inventory_in_separate_process,
        args=(str(registry_dir), started, result_queue),
    )

    try:
        # Hold the exact cross-process lock used by resource mutations. The
        # independent inventory process must not report a mixed snapshot.
        with ResourceUpdateManager._transition_lock(lock_path):
            process.start()
            assert started.wait(timeout=15)
            with pytest.raises(queue_module.Empty):
                result_queue.get(timeout=0.5)

        result = result_queue.get(timeout=15)
        process.join(timeout=15)
        assert not process.is_alive()
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        result_queue.close()
        result_queue.join_thread()

    assert result == ("ok", True, 1, ())


def test_retention_inventory_fails_closed_for_unavailable_checkout(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)
    shutil.rmtree(checkout)

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert not inventory.complete
    assert inventory.problems
    assert inventory.safe_to_prune == ()


def test_direct_constructor_cannot_bypass_registered_checkout_boundary(tmp_path):
    checkout = make_project(tmp_path)
    unregistered = make_project(tmp_path, "unregistered")
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    location = registry.register(checkout)
    global_root = tmp_path / "global"
    global_root.mkdir()

    with pytest.raises(ProjectResourceServiceError, match="does not match"):
        ProjectResourceService(
            project_id="sample-project",
            location_id=location.location_id,
            checkout_root=unregistered,
            lock_path=unregistered / ".frankenstein" / "resource-lock.yaml",
            builtin_root=ROOT / "resources",
            global_root=global_root,
            registry=registry,
        )


def test_read_only_service_operations_do_not_update_registry_verification_time(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    location = registry.register(checkout)
    global_root = tmp_path / "global"
    global_root.mkdir()

    service = ProjectResourceService.for_registered_project(
        "sample-project",
        builtin_root=ROOT / "resources",
        global_root=global_root,
        registry=registry,
        location_id=location.location_id,
    )

    before = registry.get_location("sample-project", location.location_id).last_verified_at
    service.list_history()
    service.inspect_recovery()
    after = registry.get_location("sample-project", location.location_id).last_verified_at

    assert after == before



@pytest.mark.parametrize(
    ("failure_point", "expected_classification", "action"),
    [
        ("replace", "not_applied", "abandon"),
        ("commit", "applied_uncommitted", "finalize"),
    ],
)
def test_interrupted_rollback_recovery_is_accepted_by_retention_inventory(
    tmp_path,
    monkeypatch,
    failure_point,
    expected_classification,
    action,
):
    import core.resources.updates as updates_module

    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)
    lock_path = checkout / ".frankenstein" / "resource-lock.yaml"
    before = lock_path.read_bytes()
    after = before + b"\n# committed state\n"

    history = ResourceLockHistory(
        checkout / ".frankenstein" / "history" / "resource-lock"
    )
    committed = history.prepare_transition(
        before, after, operation="activate"
    )
    history.mark_committed(committed.history_id)
    lock_path.write_bytes(after)

    roots = {
        "global": tmp_path / "rollback-global",
        "project": tmp_path / "rollback-project",
    }
    for root in roots.values():
        root.mkdir()
    manager = ResourceUpdateManager(
        catalog=ResourceCatalog(
            builtin_root=ROOT / "resources",
            global_root=roots["global"],
            project_root=roots["project"],
        ),
        resolver=ResourceResolver(
            builtin_root=ROOT / "resources",
            global_root=roots["global"],
            project_root=roots["project"],
        ),
    )

    if failure_point == "replace":
        original_replace = updates_module.os.replace

        def fail_replace(source, destination):
            if Path(destination) == lock_path:
                raise OSError("simulated interruption before lock replacement")
            return original_replace(source, destination)

        monkeypatch.setattr(updates_module.os, "replace", fail_replace)
    else:
        original_mark_committed = ResourceLockHistory.mark_committed

        def fail_rollback_commit(self, history_id):
            if history_id != committed.history_id:
                raise OSError("simulated interruption before commit marker")
            return original_mark_committed(self, history_id)

        monkeypatch.setattr(
            ResourceLockHistory, "mark_committed", fail_rollback_commit
        )

    with pytest.raises(ResourceUpdateError, match="historical resource lock|rollback"):
        manager.rollback(lock_path, committed.history_id)

    monkeypatch.undo()
    inspections = manager.inspect_recovery(lock_path)
    rollback_inspection = next(
        item for item in inspections
        if item.history_id != committed.history_id
    )
    assert rollback_inspection.classification == expected_classification
    assert rollback_inspection.available_actions == (action,)

    reconciled = manager.reconcile_recovery(
        lock_path, rollback_inspection.history_id, action
    )
    assert reconciled.status == (
        "abandoned" if action == "abandon" else "committed"
    )
    assert manager.inspect_recovery(lock_path) == ()

    inventory = ProjectResourceService.retention_inventory(registry=registry)
    assert inventory.complete, inventory.problems
    assert any(
        item.lock_kind == f"history:{rollback_inspection.history_id}:before"
        for item in inventory.references
    )
    assert any(
        item.lock_kind == f"history:{rollback_inspection.history_id}:after"
        for item in inventory.references
    )
    assert inventory.safe_to_prune == ()


@pytest.mark.parametrize(
    ("action", "active_after", "expected_classification", "expected_status"),
    [
        ("finalize", True, "applied_uncommitted", "committed"),
        ("abandon", False, "not_applied", "abandoned"),
    ],
)
def test_reconciled_recovery_history_is_accepted_by_retention_inventory(
    tmp_path,
    action,
    active_after,
    expected_classification,
    expected_status,
):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)
    lock_path = checkout / ".frankenstein" / "resource-lock.yaml"
    before = lock_path.read_bytes()
    after = before + b"\n# proposed transition\n"
    lock_path.write_bytes(after if active_after else before)

    history_root = (
        checkout / ".frankenstein" / "history" / "resource-lock"
    )
    history = ResourceLockHistory(history_root)
    prepared = history.prepare_transition(
        before, after, operation="activate"
    )

    roots = {
        name: tmp_path / f"recovery-{name}"
        for name in ("builtin", "global", "project")
    }
    for root in roots.values():
        root.mkdir()
    manager = ResourceUpdateManager(
        catalog=ResourceCatalog(**{
            f"{name}_root": root for name, root in roots.items()
        }),
        resolver=ResourceResolver(**{
            f"{name}_root": root for name, root in roots.items()
        }),
    )

    inspection = manager.inspect_recovery(lock_path)
    assert inspection[0].classification == expected_classification
    assert inspection[0].available_actions == (action,)

    reconciled = manager.reconcile_recovery(
        lock_path, prepared.history_id, action
    )
    assert reconciled.status == expected_status

    # Repeating the same explicit action is idempotent after the terminal
    # marker has been durably written.
    repeated = manager.reconcile_recovery(
        lock_path, prepared.history_id, action
    )
    assert repeated.status == expected_status
    assert manager.inspect_recovery(lock_path) == ()

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert inventory.complete, inventory.problems
    assert any(
        item.lock_kind == f"history:{prepared.history_id}:before"
        for item in inventory.references
    )
    assert any(
        item.lock_kind == f"history:{prepared.history_id}:after"
        for item in inventory.references
    )
    assert inventory.safe_to_prune == ()


def test_retention_inventory_includes_both_snapshots_of_valid_history(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    location = registry.register(checkout)
    lock_path = checkout / ".frankenstein" / "resource-lock.yaml"
    before = lock_path.read_bytes()
    after_data = yaml.safe_load(before.decode("utf-8"))
    after_data["resources"][0]["version"] = "2.0.0"
    after = yaml.safe_dump(after_data, sort_keys=False).encode("utf-8")

    history_root = (
        checkout / ".frankenstein" / "history" / "resource-lock"
    )
    history = ResourceLockHistory(history_root)
    entry = history.prepare_transition(
        before,
        after,
        operation="activate",
        summary=(),
    )
    history.mark_committed(entry.history_id)

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert inventory.complete
    assert any(
        item.lock_kind == f"history:{entry.history_id}:before"
        and item.version == "1.0.0"
        for item in inventory.references
    )
    assert any(
        item.lock_kind == f"history:{entry.history_id}:after"
        and item.version == "2.0.0"
        for item in inventory.references
    )
    assert inventory.safe_to_prune == ()



def test_retention_inventory_validates_history_parent_checksum_continuity(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)
    lock_path = checkout / ".frankenstein" / "resource-lock.yaml"
    before = lock_path.read_bytes()
    first_after_data = yaml.safe_load(before.decode("utf-8"))
    first_after_data["resources"][0]["version"] = "2.0.0"
    first_after = yaml.safe_dump(
        first_after_data, sort_keys=False
    ).encode("utf-8")
    second_after_data = yaml.safe_load(first_after.decode("utf-8"))
    second_after_data["resources"][0]["version"] = "3.0.0"
    second_after = yaml.safe_dump(
        second_after_data, sort_keys=False
    ).encode("utf-8")
    history = ResourceLockHistory(
        checkout / ".frankenstein" / "history" / "resource-lock"
    )
    first = history.prepare_transition(
        before, first_after, operation="activate"
    )
    history.mark_committed(first.history_id)
    # The second transition claims a different before snapshot, so its
    # parent link cannot be trusted even though both records are intact.
    divergent_before = before + b"\\n# out-of-band edit\\n"
    second = history.prepare_transition(
        divergent_before,
        second_after,
        operation="activate",
        parent_history_id=first.history_id,
    )
    history.mark_committed(second.history_id)

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert not inventory.complete
    assert any("provenance is discontinuous" in item for item in inventory.problems)
    assert inventory.safe_to_prune == ()



def test_retention_inventory_fails_closed_for_cyclic_history_provenance(tmp_path):
    import json

    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)
    history_root = (
        checkout / ".frankenstein" / "history" / "resource-lock"
    )
    history = ResourceLockHistory(history_root)
    first_snapshot = b"schema_version: 1\\nresources: []\\n"
    second_snapshot = first_snapshot + b"# second state\\n"

    first = history.prepare_transition(
        first_snapshot, second_snapshot, operation="activate"
    )
    history.mark_committed(first.history_id)
    second = history.prepare_transition(
        second_snapshot,
        first_snapshot,
        operation="rollback",
        parent_history_id=first.history_id,
    )
    history.mark_committed(second.history_id)

    # Simulate a structurally valid but corrupted record graph. Both edges
    # have continuous snapshot checksums, so only cycle detection catches it.
    first_record_path = history_root / first.history_id / "record.json"
    first_record = json.loads(first_record_path.read_text(encoding="utf-8"))
    first_record["parent_history_id"] = second.history_id
    first_record_path.write_text(
        json.dumps(first_record, sort_keys=True, indent=2),
        encoding="utf-8",
    )

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert not inventory.complete
    assert any("provenance cycle" in item for item in inventory.problems)
    assert inventory.safe_to_prune == ()



def test_retention_inventory_fails_closed_for_unresolved_prepared_history(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)
    lock_path = checkout / ".frankenstein" / "resource-lock.yaml"
    raw = lock_path.read_bytes()
    history = ResourceLockHistory(
        checkout / ".frankenstein" / "history" / "resource-lock"
    )
    history.prepare_transition(
        raw, raw + b"\\n# proposed\\n", operation="activate"
    )

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert not inventory.complete
    assert any("unresolved prepared transition" in item for item in inventory.problems)
    assert inventory.safe_to_prune == ()


def test_retention_inventory_fails_closed_for_unexpected_history_entry_file(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)
    lock_path = checkout / ".frankenstein" / "resource-lock.yaml"
    raw = lock_path.read_bytes()
    history = ResourceLockHistory(
        checkout / ".frankenstein" / "history" / "resource-lock"
    )
    entry = history.prepare_transition(
        raw, raw + b"\n# additional state\n", operation="activate"
    )
    history.mark_committed(entry.history_id)
    (history.root / entry.history_id / "unexpected.bin").write_bytes(
        b"untracked history payload"
    )

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert not inventory.complete
    assert any(
        "missing or unexpected files" in problem
        for problem in inventory.problems
    )
    assert inventory.safe_to_prune == ()


def test_retention_inventory_fails_closed_for_corrupt_history_snapshot(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)
    lock_path = checkout / ".frankenstein" / "resource-lock.yaml"
    history_root = (
        checkout / ".frankenstein" / "history" / "resource-lock"
    )
    history = ResourceLockHistory(history_root)
    raw = lock_path.read_bytes()
    entry = history.prepare_transition(
        raw,
        raw + b"\n# alternate snapshot\n",
        operation="activate",
        summary=(),
    )
    (history_root / entry.history_id / "before.yaml").write_bytes(
        b"tampered snapshot"
    )

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert not inventory.complete
    assert inventory.problems
    assert inventory.safe_to_prune == ()


def test_retention_inventory_inspects_other_checkout_when_one_lock_is_invalid(tmp_path):
    first = make_project(tmp_path, "checkout-one")
    second = make_project(tmp_path, "checkout-two")
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    first_location = registry.register(first)
    second_location = registry.register(second, make_active=False)

    (second / ".frankenstein" / "resource-lock.yaml").write_text(
        "resources: [this is not a valid resource entry shape]",
        encoding="utf-8",
    )

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert not inventory.complete
    assert ("sample-project", first_location.location_id) in inventory.inspected_locations
    assert ("sample-project", second_location.location_id) not in inventory.inspected_locations
    assert inventory.safe_to_prune == ()


def test_retention_inventory_rejects_symlinked_lock_path(tmp_path):
    checkout = make_project(tmp_path)
    outside = tmp_path / "outside.yaml"
    outside.write_text(
        (checkout / ".frankenstein" / "resource-lock.yaml").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    lock_path = checkout / ".frankenstein" / "resource-lock.yaml"
    original = lock_path.read_bytes()
    lock_path.unlink()

    try:
        lock_path.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is not permitted in this environment.")

    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert not inventory.complete
    assert inventory.problems
    assert inventory.safe_to_prune == ()



def test_retention_inventory_includes_verified_task_resource_pins(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)
    content = "Pinned task instructions."
    import hashlib
    pin = TaskResourceReference(
        id="task.instructions",
        type="instruction",
        version="1.0.0",
        checksum=hashlib.sha256(content.encode()).hexdigest(),
    )
    store = TaskResourceStore(tmp_path / "task-store")
    store.install("task-001", pin, content)

    class Repository:
        def list_task_resource_references(self):
            return (("task-001", (pin,)),)

    inventory = ProjectResourceService.retention_inventory(
        registry=registry,
        task_repository=Repository(),
        task_resource_store=store,
    )

    assert inventory.complete
    assert len(inventory.task_references) == 1
    reference = inventory.task_references[0]
    assert (reference.task_id, reference.resource_id, reference.version) == (
        "task-001", "task.instructions", "1.0.0"
    )
    assert inventory.safe_to_prune == ()


def test_retention_inventory_is_incomplete_when_task_package_is_missing(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)
    content = "Pinned task instructions."
    import hashlib
    pin = TaskResourceReference(
        id="task.instructions",
        type="instruction",
        version="1.0.0",
        checksum=hashlib.sha256(content.encode()).hexdigest(),
    )

    class Repository:
        def list_task_resource_references(self):
            return (("task-001", (pin,)),)

    inventory = ProjectResourceService.retention_inventory(
        registry=registry,
        task_repository=Repository(),
        task_resource_store=TaskResourceStore(tmp_path / "empty-task-store"),
    )

    assert not inventory.complete
    assert any("Task resource inventory failed" in item for item in inventory.problems)
    assert inventory.safe_to_prune == ()


def test_retention_inventory_is_incomplete_when_task_reference_source_fails(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)

    class Repository:
        def list_task_resource_references(self):
            raise RuntimeError("database unavailable")

    inventory = ProjectResourceService.retention_inventory(
        registry=registry,
        task_repository=Repository(),
        task_resource_store=TaskResourceStore(tmp_path / "task-store"),
    )

    assert not inventory.complete
    assert any("Task resource inventory failed" in item for item in inventory.problems)
    assert inventory.safe_to_prune == ()


def test_retention_inventory_requires_task_repository_and_store_together(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)

    inventory = ProjectResourceService.retention_inventory(
        registry=registry,
        task_resource_store=TaskResourceStore(tmp_path / "task-store"),
    )

    assert not inventory.complete
    assert any("requires both" in item for item in inventory.problems)
    assert inventory.safe_to_prune == ()



def test_retention_inventory_reports_unreferenced_task_package_without_pruning(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)
    content = "Unreferenced task instructions."
    import hashlib
    pin = TaskResourceReference(
        id="task.instructions",
        type="instruction",
        version="1.0.0",
        checksum=hashlib.sha256(content.encode()).hexdigest(),
    )
    store = TaskResourceStore(tmp_path / "task-store")
    store.install("task-orphan", pin, content)

    class Repository:
        def list_task_resource_references(self):
            return ()

    inventory = ProjectResourceService.retention_inventory(
        registry=registry,
        task_repository=Repository(),
        task_resource_store=store,
    )

    assert inventory.complete
    assert inventory.task_references == ()
    assert len(inventory.unreferenced_task_packages) == 1
    orphan = inventory.unreferenced_task_packages[0]
    assert (orphan.task_id, orphan.resource_id, orphan.version) == (
        "task-orphan", "task.instructions", "1.0.0"
    )
    assert inventory.safe_to_prune == ()
