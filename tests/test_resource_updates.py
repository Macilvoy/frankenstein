import hashlib
import json

import pytest
import yaml

from core.resources.catalog import ResourceCatalog
from core.resources.resolver import ResourceResolver
from core.resources.updates import (
    ResourceUpdateError,
    ResourceUpdateManager,
)


def _reconcile_in_separate_process(
    lock_path,
    history_id,
    action,
    roots,
    start_event,
    result_queue,
):
    """Run one recovery operation in an independent OS process."""
    try:
        manager = ResourceUpdateManager(
            catalog=ResourceCatalog(**{
                f"{name}_root": root for name, root in roots.items()
            }),
            resolver=ResourceResolver(**{
                f"{name}_root": root for name, root in roots.items()
            }),
        )
        if not start_event.wait(timeout=15):
            raise TimeoutError("Concurrent recovery start signal timed out.")
        result = manager.reconcile_recovery(lock_path, history_id, action)
        result_queue.put(("ok", result.status))
    except BaseException as exc:
        result_queue.put(("error", f"{type(exc).__name__}: {exc}"))


def make_package(root, resource_id, version, *, resource_type="workflow",
                 content="resource content", dependencies=None,
                 extends=None, mandatory=False):
    directories = {
        "workflow": "workflows",
        "instruction": "instructions",
    }
    package = (
        root / directories[resource_type] / resource_id / version
    )
    package.mkdir(parents=True)

    manifest = {
        "schema_version": 1,
        "id": resource_id,
        "type": resource_type,
        "version": version,
        "description": "Test resource",
        "content": content,
        "dependencies": dependencies or [],
        "metadata": {"mandatory": mandatory},
    }
    if extends is not None:
        manifest["extends"] = extends

    (package / "resource.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    return package


def make_manager(tmp_path):
    roots = {
        name: tmp_path / name
        for name in ("builtin", "global", "project")
    }
    for root in roots.values():
        root.mkdir()

    resolver = ResourceResolver(**{
        f"{name}_root": path for name, path in roots.items()
    })
    catalog = ResourceCatalog(**{
        f"{name}_root": path for name, path in roots.items()
    })
    return ResourceUpdateManager(
        catalog=catalog,
        resolver=resolver,
    ), roots


def write_lock(path, resources):
    lock = {"schema_version": 1, "resources": resources}
    path.write_text(yaml.safe_dump(lock, sort_keys=False), encoding="utf-8")
    return lock


def lock_entry(resource_id, version, source="global", **extra):
    return {
        "id": resource_id,
        "type": "workflow",
        "version": version,
        "source": source,
        **extra,
    }


def test_preview_creates_valid_plan_without_modifying_lock(tmp_path):
    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.example", "1.0.0")
    make_package(
        roots["global"], "workflow.example", "2.0.0",
        content="updated content",
    )
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])
    before = lock_path.read_bytes()

    plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )

    assert plan.valid
    assert plan.validation_errors == ()
    assert plan.original_lock_sha256 == hashlib.sha256(before).hexdigest()
    assert plan.proposed_lock["resources"][0]["version"] == "2.0.0"
    assert plan.proposed_lock["resources"][0]["checksum"]
    assert lock_path.read_bytes() == before


def test_preview_detects_missing_dependency(tmp_path):
    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.example", "1.0.0")
    make_package(
        roots["global"], "workflow.example", "2.0.0",
        dependencies=[{"id": "workflow.required", "version": "1.0.0"}],
    )
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )

    assert not plan.valid
    assert any("workflow.required" in error for error in plan.validation_errors)
    assert lock_path.read_bytes()


def test_preview_reports_dependency_requirement_changes(tmp_path):
    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.required", "1.0.0")
    make_package(roots["global"], "workflow.required", "2.0.0")
    make_package(
        roots["global"], "workflow.example", "1.0.0",
        dependencies=[{"id": "workflow.required", "version": "1.0.0"}],
    )
    make_package(
        roots["global"], "workflow.example", "2.0.0",
        dependencies=[{"id": "workflow.required", "version": "2.0.0"}],
    )
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0"),
        lock_entry("workflow.required", "1.0.0"),
    ])

    plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )

    assert not plan.valid
    dependency_changes = [
        change for change in plan.changes
        if change.resource_id == "workflow.required"
    ]
    assert len(dependency_changes) == 1
    assert dependency_changes[0].change_type == "dependency_version_changed"
    assert dependency_changes[0].current_version == "1.0.0"
    assert dependency_changes[0].target_version == "2.0.0"


def test_preview_rejects_extension_with_old_base_version(tmp_path):
    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.base", "1.0.0")
    make_package(roots["global"], "workflow.base", "2.0.0")
    make_package(
        roots["global"], "workflow.extension", "1.0.0",
        extends={
            "id": "workflow.base",
            "type": "workflow",
            "version": "1.0.0",
            "strategy": "layer",
            "order": 0,
        },
    )
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.base", "1.0.0"),
        lock_entry("workflow.extension", "1.0.0"),
    ])

    plan = manager.preview_update(
        lock_path, "workflow.base", "2.0.0"
    )

    assert not plan.valid
    assert any(
        "version" in error.lower() or "extends" in error.lower()
        for error in plan.validation_errors
    )


def test_preview_cannot_update_mandatory_builtin_resource(tmp_path):
    manager, roots = make_manager(tmp_path)
    make_package(
        roots["builtin"], "instruction.mandatory", "1.0.0",
        resource_type="instruction", mandatory=True,
    )
    make_package(
        roots["builtin"], "instruction.mandatory", "2.0.0",
        resource_type="instruction", mandatory=True,
    )
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [{
        "id": "instruction.mandatory",
        "type": "instruction",
        "version": "1.0.0",
        "source": "builtin",
    }])

    plan = manager.preview_update(
        lock_path, "instruction.mandatory", "2.0.0"
    )

    assert not plan.valid
    assert any("Mandatory resource" in error for error in plan.validation_errors)


def test_preview_rejects_unknown_resource(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    with pytest.raises(ResourceUpdateError, match="not found"):
        manager.preview_update(
            lock_path, "workflow.missing", "2.0.0"
        )


def test_preview_rejects_no_op_update(tmp_path):
    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.example", "1.0.0")
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    with pytest.raises(ResourceUpdateError, match="already locked"):
        manager.preview_update(
            lock_path, "workflow.example", "1.0.0"
        )


def test_plan_proposed_lock_is_returned_as_independent_copy(tmp_path):
    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.example", "1.0.0")
    make_package(roots["global"], "workflow.example", "2.0.0")
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )
    first = plan.proposed_lock
    first["resources"][0]["version"] = "999.0.0"

    assert plan.proposed_lock["resources"][0]["version"] == "2.0.0"

def test_activate_plan_atomically_updates_lock(tmp_path):
    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.example", "1.0.0")
    make_package(
        roots["global"], "workflow.example", "2.0.0",
        content="updated content",
    )
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )
    manager.activate_plan(lock_path, plan)

    activated = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
    assert activated["resources"][0]["version"] == "2.0.0"
    assert activated["resources"][0]["checksum"]


def test_sequential_activations_link_verified_history_provenance(tmp_path):
    manager, roots = make_manager(tmp_path)
    for version in ("1.0.0", "2.0.0", "3.0.0"):
        make_package(
            roots["global"],
            "workflow.example",
            version,
            content=f"resource {version}",
        )
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    first_plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )
    first_id = manager.activate_plan(lock_path, first_plan)

    second_plan = manager.preview_update(
        lock_path, "workflow.example", "3.0.0"
    )
    second_id = manager.activate_plan(lock_path, second_plan)

    entries = {entry.history_id: entry for entry in manager.list_history(lock_path)}
    assert entries[first_id].parent_history_id is None
    assert entries[second_id].parent_history_id == first_id
    assert entries[second_id].status == "committed"


def test_activation_does_not_link_to_history_after_external_lock_change(tmp_path):
    manager, roots = make_manager(tmp_path)
    for version in ("1.0.0", "2.0.0"):
        make_package(
            roots["global"],
            "workflow.example",
            version,
            content=f"resource {version}",
        )
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    first_plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )
    first_id = manager.activate_plan(lock_path, first_plan)

    # A valid YAML edit made outside the lifecycle manager is not a
    # descendant of the last committed transition.
    external_lock = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
    # A comment is a schema-valid external edit. It changes the lock bytes
    # without introducing an unsupported field or changing resource validity.
    lock_path.write_text(
        lock_path.read_text(encoding="utf-8") + "\n# external edit\n",
        encoding="utf-8",
    )

    second_plan = manager.preview_update(
        lock_path, "workflow.example", "1.0.0"
    )
    second_id = manager.activate_plan(lock_path, second_plan)

    entries = {entry.history_id: entry for entry in manager.list_history(lock_path)}
    assert entries[first_id].status == "committed"
    assert entries[second_id].parent_history_id is None


def test_activate_rejects_stale_plan_without_modifying_lock(tmp_path):
    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.example", "1.0.0")
    make_package(roots["global"], "workflow.example", "2.0.0")
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )
    lock_path.write_text(
        lock_path.read_text(encoding="utf-8") + "\n# changed\n",
        encoding="utf-8",
    )
    before = lock_path.read_bytes()

    with pytest.raises(ResourceUpdateError, match="changed after"):
        manager.activate_plan(lock_path, plan)

    assert lock_path.read_bytes() == before


def test_activate_rejects_invalid_plan_without_modifying_lock(tmp_path):
    from dataclasses import replace

    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.example", "1.0.0")
    make_package(roots["global"], "workflow.example", "2.0.0")
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )
    invalid_plan = replace(
        plan,
        valid=False,
        validation_errors=("Test validation failure",),
    )
    before = lock_path.read_bytes()

    with pytest.raises(ResourceUpdateError, match="invalid update plan"):
        manager.activate_plan(lock_path, invalid_plan)

    assert lock_path.read_bytes() == before


def test_rollback_restores_previous_lock_and_records_transition(tmp_path):
    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.example", "1.0.0")
    make_package(
        roots["global"], "workflow.example", "2.0.0",
        content="updated content",
    )
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])
    original_bytes = lock_path.read_bytes()

    plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )
    activation_id = manager.activate_plan(lock_path, plan)

    assert yaml.safe_load(lock_path.read_bytes())["resources"][0]["version"] == "2.0.0"

    rollback_id = manager.rollback(lock_path, activation_id)

    assert lock_path.read_bytes() == original_bytes

    entries = manager.list_history(lock_path)
    by_id = {entry.history_id: entry for entry in entries}

    assert by_id[activation_id].status == "committed"
    assert by_id[rollback_id].status == "committed"
    assert by_id[rollback_id].operation == "rollback"
    assert by_id[rollback_id].parent_history_id == activation_id



def test_rollback_then_activation_preserves_provenance_branch(tmp_path):
    manager, roots = make_manager(tmp_path)
    for version in ("1.0.0", "2.0.0", "3.0.0"):
        make_package(
            roots["global"],
            "workflow.example",
            version,
            content=f"resource {version}",
        )
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    first_plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )
    first_id = manager.activate_plan(lock_path, first_plan)
    second_plan = manager.preview_update(
        lock_path, "workflow.example", "3.0.0"
    )
    second_id = manager.activate_plan(lock_path, second_plan)

    # Roll back the current head (3.0.0) to its committed predecessor
    # (2.0.0), then activate 3.0.0 again from the restored state.
    rollback_id = manager.rollback(lock_path, second_id)
    assert yaml.safe_load(lock_path.read_bytes())["resources"][0]["version"] == "2.0.0"

    reactivation_plan = manager.preview_update(
        lock_path, "workflow.example", "3.0.0"
    )
    reactivation_id = manager.activate_plan(lock_path, reactivation_plan)

    entries = {
        entry.history_id: entry for entry in manager.list_history(lock_path)
    }
    first = entries[first_id]
    second = entries[second_id]
    rollback = entries[rollback_id]
    reactivation = entries[reactivation_id]

    assert first.parent_history_id is None
    assert second.parent_history_id == first_id
    assert rollback.operation == "rollback"
    assert rollback.parent_history_id == second_id
    assert rollback.before_sha256 == second.after_sha256
    assert rollback.after_sha256 == second.before_sha256
    assert reactivation.parent_history_id == rollback_id
    assert reactivation.before_sha256 == rollback.after_sha256
    assert reactivation.status == "committed"
    assert yaml.safe_load(lock_path.read_bytes())["resources"][0]["version"] == "3.0.0"



def test_rollback_rejects_stale_active_lock_without_modifying_it(tmp_path):
    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.example", "1.0.0")
    make_package(roots["global"], "workflow.example", "2.0.0")
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )
    activation_id = manager.activate_plan(lock_path, plan)

    lock_path.write_bytes(
        lock_path.read_bytes() + b"\n# external modification\n"
    )
    changed_bytes = lock_path.read_bytes()

    with pytest.raises(ResourceUpdateError, match="no longer matches"):
        manager.rollback(lock_path, activation_id)

    assert lock_path.read_bytes() == changed_bytes
    assert len(manager.list_history(lock_path)) == 1


def test_rollback_can_itself_be_rolled_back(tmp_path):
    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.example", "1.0.0")
    make_package(
        roots["global"], "workflow.example", "2.0.0",
        content="updated content",
    )
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )
    activation_id = manager.activate_plan(lock_path, plan)
    rollback_id = manager.rollback(lock_path, activation_id)

    assert yaml.safe_load(lock_path.read_bytes())["resources"][0]["version"] == "1.0.0"

    redo_id = manager.rollback(lock_path, rollback_id)

    assert yaml.safe_load(lock_path.read_bytes())["resources"][0]["version"] == "2.0.0"

    entries = {entry.history_id: entry for entry in manager.list_history(lock_path)}
    assert entries[redo_id].status == "committed"
    assert entries[redo_id].operation == "rollback"
    assert entries[redo_id].parent_history_id == rollback_id




def _make_prepared_transition(manager, lock_path, before, after):
    from core.resources.history import ResourceLockHistory

    return ResourceLockHistory(
        manager._history_root(lock_path)
    ).prepare_transition(
        before,
        after,
        operation="activate",
    )


def test_inspect_recovery_classifies_applied_uncommitted(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = b"schema_version: 1\nresources: []\n# activated\n"
    lock_path.write_bytes(after)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )

    result = manager.inspect_recovery(lock_path)

    assert len(result) == 1
    assert result[0].history_id == entry.history_id
    assert result[0].classification == "applied_uncommitted"
    assert result[0].available_actions == ("finalize",)
    assert result[0].current_sha256 == hashlib.sha256(after).hexdigest()


def test_inspect_recovery_classifies_not_applied(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = before + b"# proposed\n"
    lock_path.write_bytes(before)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )

    result = manager.inspect_recovery(lock_path)

    assert len(result) == 1
    assert result[0].history_id == entry.history_id
    assert result[0].classification == "not_applied"
    assert result[0].available_actions == ("abandon",)


def test_inspect_recovery_classifies_diverged(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = before + b"# proposed\n"
    diverged = before + b"# external edit\n"
    lock_path.write_bytes(diverged)

    _make_prepared_transition(
        manager, lock_path, before, after
    )

    result = manager.inspect_recovery(lock_path)

    assert len(result) == 1
    assert result[0].classification == "diverged"
    assert result[0].available_actions == ()


def test_inspect_recovery_classifies_identical_snapshots_ambiguous(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    identical = b"schema_version: 1\nresources: []\n"
    lock_path.write_bytes(identical)

    _make_prepared_transition(
        manager, lock_path, identical, identical
    )

    result = manager.inspect_recovery(lock_path)

    assert len(result) == 1
    assert result[0].classification == "ambiguous"
    assert result[0].available_actions == ()


def test_inspect_recovery_is_read_only(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = before + b"# proposed\n"
    lock_path.write_bytes(after)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )
    history_root = manager._history_root(lock_path)

    original_lock = lock_path.read_bytes()
    original_entries = {
        path.name: {
            child.name: child.read_bytes()
            for child in path.iterdir()
            if child.is_file()
        }
        for path in history_root.iterdir()
        if path.is_dir()
    }

    manager.inspect_recovery(lock_path)

    assert lock_path.read_bytes() == original_lock

    current_entries = {
        path.name: {
            child.name: child.read_bytes()
            for child in path.iterdir()
            if child.is_file()
        }
        for path in history_root.iterdir()
        if path.is_dir()
    }
    assert current_entries == original_entries
    assert manager.list_history(lock_path)[0].history_id == entry.history_id
    assert manager.list_history(lock_path)[0].status == "prepared"




def test_reconcile_recovery_finalizes_applied_transition(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = before + b"# activated\n"
    lock_path.write_bytes(after)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )

    result = manager.reconcile_recovery(
        lock_path, entry.history_id, "finalize"
    )

    assert result.status == "committed"
    assert lock_path.read_bytes() == after
    assert manager.reconcile_recovery(
        lock_path, entry.history_id, "finalize"
    ).status == "committed"


def test_reconcile_recovery_abandons_unapplied_transition(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = before + b"# proposed\n"
    lock_path.write_bytes(before)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )

    result = manager.reconcile_recovery(
        lock_path, entry.history_id, "abandon"
    )

    assert result.status == "abandoned"
    assert lock_path.read_bytes() == before
    assert manager.reconcile_recovery(
        lock_path, entry.history_id, "abandon"
    ).status == "abandoned"


def test_reconcile_recovery_rejects_finalize_when_not_applied(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = before + b"# proposed\n"
    lock_path.write_bytes(before)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )

    with pytest.raises(ResourceUpdateError, match="does not match"):
        manager.reconcile_recovery(
            lock_path, entry.history_id, "finalize"
        )

    assert lock_path.read_bytes() == before
    assert manager.list_history(lock_path)[0].status == "prepared"


def test_reconcile_recovery_rejects_abandon_when_applied(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = before + b"# applied\n"
    lock_path.write_bytes(after)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )

    with pytest.raises(ResourceUpdateError, match="does not match"):
        manager.reconcile_recovery(
            lock_path, entry.history_id, "abandon"
        )

    assert lock_path.read_bytes() == after
    assert manager.list_history(lock_path)[0].status == "prepared"


def test_reconcile_recovery_rejects_diverged_lock(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = before + b"# proposed\n"
    diverged = before + b"# external edit\n"
    lock_path.write_bytes(diverged)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )

    with pytest.raises(ResourceUpdateError, match="diverged"):
        manager.reconcile_recovery(
            lock_path, entry.history_id, "finalize"
        )

    with pytest.raises(ResourceUpdateError, match="diverged"):
        manager.reconcile_recovery(
            lock_path, entry.history_id, "abandon"
        )

    assert lock_path.read_bytes() == diverged
    assert manager.list_history(lock_path)[0].status == "prepared"


def test_reconcile_recovery_rejects_invalid_action(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    lock_path.write_bytes(b"schema_version: 1\nresources: []\n")

    with pytest.raises(ResourceUpdateError, match="Recovery action"):
        manager.reconcile_recovery(lock_path, "not-a-valid-id", "force")


def test_reconcile_recovery_rejects_identical_snapshots(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    identical = b"schema_version: 1\nresources: []\n"
    lock_path.write_bytes(identical)

    entry = _make_prepared_transition(
        manager, lock_path, identical, identical
    )

    with pytest.raises(ResourceUpdateError, match="ambiguous"):
        manager.reconcile_recovery(
            lock_path, entry.history_id, "finalize"
        )

    assert manager.list_history(lock_path)[0].status == "prepared"




def test_reconcile_recovery_rejects_corrupt_resolution_marker(tmp_path):
    from core.resources.history import ResourceLockHistory

    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = before + b"# applied\n"
    lock_path.write_bytes(after)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )
    history = ResourceLockHistory(manager._history_root(lock_path))
    history.mark_abandoned(entry.history_id)

    marker_path = (
        manager._history_root(lock_path)
        / entry.history_id
        / "resolution.json"
    )
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    marker["resolution"] = "invalid"
    marker_path.write_text(json.dumps(marker), encoding="utf-8")

    with pytest.raises(ResourceUpdateError, match="history"):
        manager.reconcile_recovery(
            lock_path, entry.history_id, "finalize"
        )

    assert lock_path.read_bytes() == after


def test_reconcile_recovery_rejects_corrupt_commit_marker(tmp_path):
    from core.resources.history import ResourceLockHistory

    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = before + b"# applied\n"
    lock_path.write_bytes(after)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )
    history = ResourceLockHistory(manager._history_root(lock_path))
    history.mark_committed(entry.history_id)

    marker_path = (
        manager._history_root(lock_path)
        / entry.history_id
        / "committed.json"
    )
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    marker["committed_at"] = "invalid timestamp"
    marker_path.write_text(json.dumps(marker), encoding="utf-8")

    with pytest.raises(ResourceUpdateError, match="history"):
        manager.reconcile_recovery(
            lock_path, entry.history_id, "finalize"
        )

    assert lock_path.read_bytes() == after


def test_reconcile_recovery_rejects_state_changed_after_inspection(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = before + b"# proposed\n"
    lock_path.write_bytes(after)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )

    inspection = manager.inspect_recovery(lock_path)
    assert inspection[0].classification == "applied_uncommitted"

    changed = before + b"# external change\n"
    lock_path.write_bytes(changed)

    with pytest.raises(ResourceUpdateError, match="diverged"):
        manager.reconcile_recovery(
            lock_path, entry.history_id, "finalize"
        )

    assert lock_path.read_bytes() == changed
    assert manager.list_history(lock_path)[0].status == "prepared"


def test_reconcile_recovery_rejects_unknown_history_id(tmp_path):
    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    lock_path.write_bytes(b"schema_version: 1\nresources: []\n")

    with pytest.raises(ResourceUpdateError, match="history"):
        manager.reconcile_recovery(
            lock_path,
            "00000000-0000-4000-8000-000000000000",
            "finalize",
        )


def test_concurrent_reconciliation_is_serialized(tmp_path):
    import threading

    manager, _ = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\nresources: []\n"
    after = before + b"# applied\n"
    lock_path.write_bytes(after)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )

    barrier = threading.Barrier(3)
    results = []
    errors = []

    def reconcile():
        barrier.wait()
        try:
            results.append(manager.reconcile_recovery(
                lock_path, entry.history_id, "finalize"
            ))
        except Exception as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=reconcile)
        for _ in range(2)
    ]

    for thread in threads:
        thread.start()

    barrier.wait()

    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert errors == []
    assert len(results) == 2
    assert all(result.status == "committed" for result in results)
    assert lock_path.read_bytes() == after
    assert manager.list_history(lock_path)[0].status == "committed"


def test_rollback_rejects_prepared_history_entry(tmp_path):
    from core.resources.history import ResourceLockHistory

    manager, roots = make_manager(tmp_path)
    make_package(roots["global"], "workflow.example", "1.0.0")
    make_package(roots["global"], "workflow.example", "2.0.0")
    lock_path = tmp_path / "resource-lock.yaml"
    write_lock(lock_path, [
        lock_entry("workflow.example", "1.0.0")
    ])

    plan = manager.preview_update(
        lock_path, "workflow.example", "2.0.0"
    )
    manager.activate_plan(lock_path, plan)

    current_bytes = lock_path.read_bytes()
    prepared = ResourceLockHistory(
        manager._history_root(lock_path)
    ).prepare_transition(
        current_bytes,
        current_bytes,
        operation="activate",
    )

    with pytest.raises(ResourceUpdateError, match="not committed"):
        manager.rollback(lock_path, prepared.history_id)

    assert lock_path.read_bytes() == current_bytes



def test_transition_lock_rejects_symlinked_lock_file(tmp_path):
    lock_path = tmp_path / "resource-lock.yaml"
    lock_path.write_text("resources: []\n", encoding="utf-8")

    external = tmp_path / "external-lock"
    external.write_bytes(b"external")

    transition_lock = tmp_path / ".resource-lock.yaml.frankenstein.lock"

    try:
        transition_lock.symlink_to(external)
    except (OSError, NotImplementedError):
        pytest.skip("File symlinks are unavailable.")

    with pytest.raises(ResourceUpdateError):
        with ResourceUpdateManager._transition_lock(lock_path):
            pass


def test_concurrent_reconciliation_is_serialized_across_processes(tmp_path):
    import multiprocessing

    manager, roots = make_manager(tmp_path)
    lock_path = tmp_path / "resource-lock.yaml"
    before = b"schema_version: 1\\nresources: []\\n"
    after = before + b"# applied\\n"
    lock_path.write_bytes(after)

    entry = _make_prepared_transition(
        manager, lock_path, before, after
    )

    context = multiprocessing.get_context("spawn")
    start_event = context.Event()
    result_queue = context.Queue()
    processes = [
        context.Process(
            target=_reconcile_in_separate_process,
            args=(
                str(lock_path),
                entry.history_id,
                "finalize",
                {name: str(root) for name, root in roots.items()},
                start_event,
                result_queue,
            ),
        )
        for _ in range(2)
    ]

    try:
        for process in processes:
            process.start()
        start_event.set()

        results = [result_queue.get(timeout=30) for _ in processes]

        for process in processes:
            process.join(timeout=30)
            assert not process.is_alive()
            assert process.exitcode == 0

    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        result_queue.close()
        result_queue.join_thread()

    assert results == [("ok", "committed"), ("ok", "committed")]
    assert lock_path.read_bytes() == after
    assert manager.list_history(lock_path)[0].status == "committed"
