from pathlib import Path
import shutil

import pytest

from core.projects.location_registry import (
    ProjectLocationRegistry,
    ProjectLocationStatus,
    ProjectRemovalConfirmationRequiredError,
    ProjectLocationAlreadyRegisteredError,
    ProjectLocationNotFoundError,
    ProjectManifestError,
    ProjectNotRegisteredError,
    ProjectLocationVerificationError,
    ProjectPathAlreadyRegisteredError,
)
from core.projects.location_storage import ProjectLocationStorage


@pytest.fixture
def registry(tmp_path):
    storage = ProjectLocationStorage(tmp_path / "registry")
    return ProjectLocationRegistry(storage=storage)


def make_project(root: Path, project_id="test-project", name="Test Project"):
    root.mkdir(parents=True, exist_ok=True)
    metadata = root / ".frankenstein"
    metadata.mkdir(exist_ok=True)

    (metadata / "project.yaml").write_text(
        f"""schema_version: 1
id: {project_id}
name: "{name}"
project_type: generic
""",
        encoding="utf-8",
    )
    return root


def test_register_creates_project_and_active_location(registry, tmp_path):
    path = make_project(tmp_path / "project")

    location = registry.register(path)

    project = registry.get("test-project")
    assert len(project.locations) == 1
    assert project.active_location_id == location.location_id
    assert project.active_location == location
    assert location.canonical_path == path.resolve()
    assert location.manifest_sha256 is not None
    assert location.last_verified_at is not None


def test_register_same_checkout_twice_is_rejected(registry, tmp_path):
    path = make_project(tmp_path / "project")
    registry.register(path)

    with pytest.raises(ProjectLocationAlreadyRegisteredError):
        registry.register(path)


def test_same_project_can_have_multiple_checkouts(registry, tmp_path):
    first = make_project(tmp_path / "first")
    second = make_project(tmp_path / "second")

    first_location = registry.register(first)
    second_location = registry.register(second, make_active=False)

    project = registry.get("test-project")
    assert len(project.locations) == 2
    assert project.active_location_id == first_location.location_id
    assert second_location.location_id != first_location.location_id


def test_additional_checkout_can_become_active(registry, tmp_path):
    first = make_project(tmp_path / "first")
    second = make_project(tmp_path / "second")

    registry.register(first)
    second_location = registry.register(second, make_active=True)

    assert (
        registry.get_active_location("test-project").location_id
        == second_location.location_id
    )


def test_list_projects_returns_sorted_projects(registry, tmp_path):
    make_project(tmp_path / "z", "project-z")
    make_project(tmp_path / "a", "project-a")

    registry.register(tmp_path / "z")
    registry.register(tmp_path / "a")

    assert [p.project_id for p in registry.list_projects()] == [
        "project-a",
        "project-z",
    ]


def test_get_unknown_project_raises(registry):
    with pytest.raises(ProjectNotRegisteredError):
        registry.get("missing-project")


def test_get_unknown_location_raises(registry, tmp_path):
    path = make_project(tmp_path / "project")
    registry.register(path)

    from uuid import uuid4

    with pytest.raises(ProjectLocationNotFoundError):
        registry.get_location("test-project", uuid4())


def test_set_active_location(registry, tmp_path):
    first = make_project(tmp_path / "first")
    second = make_project(tmp_path / "second")

    first_location = registry.register(first)
    second_location = registry.register(second, make_active=False)

    updated = registry.set_active_location(
        "test-project", second_location.location_id
    )

    assert updated.active_location_id == second_location.location_id
    assert registry.get_active_location(
        "test-project"
    ).location_id == second_location.location_id


def test_set_unregistered_location_as_active_raises(registry, tmp_path):
    from uuid import uuid4

    make_project(tmp_path / "project")
    registry.register(tmp_path / "project")

    with pytest.raises(ProjectLocationNotFoundError):
        registry.set_active_location("test-project", uuid4())


def test_snapshot_pins_selected_location(registry, tmp_path):
    first = make_project(tmp_path / "first")
    second = make_project(tmp_path / "second")

    first_location = registry.register(first)
    second_location = registry.register(second, make_active=False)

    snapshot = registry.get_snapshot(
        "test-project", second_location.location_id
    )

    assert snapshot.project_id == "test-project"
    assert snapshot.location_id == second_location.location_id
    assert snapshot.canonical_path == second.resolve()

    registry.set_active_location("test-project", first_location.location_id)
    assert snapshot.location_id == second_location.location_id


def test_snapshot_without_active_location_raises(registry, tmp_path):
    path = make_project(tmp_path / "project")
    location = registry.register(path)
    registry.unregister("test-project", location.location_id)

    with pytest.raises(ProjectLocationNotFoundError):
        registry.get_snapshot("test-project")


def test_relocate_preserves_location_identity_and_registration_time(
    registry, tmp_path
):
    original = make_project(tmp_path / "original")
    destination = make_project(tmp_path / "relocated")

    registered = registry.register(original)
    relocated = registry.relocate(
        "test-project", registered.location_id, destination
    )

    assert relocated.location_id == registered.location_id
    assert relocated.registered_at == registered.registered_at
    assert relocated.canonical_path == destination.resolve()
    assert relocated.last_verified_at is not None
    assert original.is_dir()


def test_relocate_rejects_different_project_id(registry, tmp_path):
    original = make_project(tmp_path / "original")
    other = make_project(tmp_path / "other", "different-project")

    registered = registry.register(original)

    with pytest.raises(ProjectLocationVerificationError):
        registry.relocate(
            "test-project", registered.location_id, other
        )

    assert registry.get_location(
        "test-project", registered.location_id
    ).canonical_path == original.resolve()


def test_relocate_rejects_path_used_by_another_location(
    registry, tmp_path
):
    first = make_project(tmp_path / "first")
    second = make_project(tmp_path / "second")

    first_location = registry.register(first)
    registry.register(second, make_active=False)

    with pytest.raises(ProjectPathAlreadyRegisteredError):
        registry.relocate(
            "test-project", first_location.location_id, second
        )


def test_unregister_active_location_does_not_auto_switch(
    registry, tmp_path
):
    first = make_project(tmp_path / "first")
    second = make_project(tmp_path / "second")

    first_location = registry.register(first)
    registry.register(second, make_active=False)

    project = registry.unregister(
        "test-project", first_location.location_id
    )

    assert len(project.locations) == 1
    assert project.active_location_id is None
    assert project.active_location is None
    assert second.is_dir()


def test_unregister_final_location_keeps_logical_project(
    registry, tmp_path
):
    path = make_project(tmp_path / "project")
    location = registry.register(path)

    project = registry.unregister(
        "test-project", location.location_id
    )

    assert project.project_id == "test-project"
    assert project.locations == ()
    assert project.active_location_id is None
    assert registry.get("test-project") == project
    assert path.is_dir()


def test_unregister_unknown_location_raises(registry, tmp_path):
    from uuid import uuid4

    path = make_project(tmp_path / "project")
    registry.register(path)

    with pytest.raises(ProjectLocationNotFoundError):
        registry.unregister("test-project", uuid4())


def test_verify_location_refreshes_verification_timestamp(
    registry, tmp_path
):
    path = make_project(tmp_path / "project")
    location = registry.register(path)

    verified = registry.verify_location(
        "test-project", location.location_id
    )

    assert verified.location_id == location.location_id
    assert verified.manifest_sha256 == location.manifest_sha256
    assert verified.last_verified_at is not None


def test_verify_location_rejects_changed_manifest(registry, tmp_path):
    path = make_project(tmp_path / "project")
    location = registry.register(path)

    make_project(path, name="Changed Project")

    with pytest.raises(ProjectLocationVerificationError):
        registry.verify_location(
            "test-project", location.location_id
        )


def test_register_rejects_missing_manifest(registry, tmp_path):
    path = tmp_path / "empty"
    path.mkdir()

    with pytest.raises(ProjectManifestError):
        registry.register(path)


def test_register_rejects_invalid_manifest(registry, tmp_path):
    path = tmp_path / "invalid"
    metadata = path / ".frankenstein"
    metadata.mkdir(parents=True)
    (metadata / "project.yaml").write_text(
        "schema_version: 1\nid: BAD ID\nname: Invalid\nproject_type: generic\n",
        encoding="utf-8",
    )

    with pytest.raises(ProjectManifestError):
        registry.register(path)


def test_create_project_writes_and_registers_metadata(registry, tmp_path):
    from core.projects.loader import load_project

    checkout = tmp_path / "new-project"
    checkout.mkdir()

    location = registry.create_project(
        checkout,
        manifest={
            "schema_version": 1,
            "id": "new-project",
            "name": "New Project",
            "project_type": "generic",
        },
        roles={
            "schema_version": 2,
            "roles": {
                "executor": {
                    "harnesses": [{"name": "direct"}],
                },
            },
        },
        resource_lock={
            "schema_version": 1,
            "resources": [],
        },
    )

    metadata = checkout / ".frankenstein"
    assert (metadata / "project.yaml").is_file()
    assert (metadata / "roles.yaml").is_file()
    assert (metadata / "resource-lock.yaml").is_file()

    loaded = load_project(checkout)
    assert loaded.id == "new-project"
    assert loaded.source_root == checkout.resolve()

    project = registry.get("new-project")
    assert project.active_location_id == location.location_id
    assert len(project.locations) == 1


def test_create_project_refuses_existing_metadata(registry, tmp_path):
    checkout = make_project(tmp_path / "existing")

    with pytest.raises(ProjectManifestError, match="already exists"):
        registry.create_project(
            checkout,
            manifest={
                "schema_version": 1,
                "id": "another-project",
                "name": "Another Project",
                "project_type": "generic",
            },
            roles={"schema_version": 2, "roles": {}},
            resource_lock={"schema_version": 1, "resources": []},
        )

    assert (checkout / ".frankenstein" / "project.yaml").is_file()
    assert registry.list_projects() == ()


def test_create_project_rejects_invalid_config_without_writing(
    registry, tmp_path
):
    checkout = tmp_path / "invalid-project"
    checkout.mkdir()

    with pytest.raises(ProjectManifestError, match="validation failed"):
        registry.create_project(
            checkout,
            manifest={
                "schema_version": 1,
                "id": "INVALID ID",
                "name": "Invalid",
                "project_type": "generic",
            },
            roles={"schema_version": 2, "roles": {}},
            resource_lock={"schema_version": 1, "resources": []},
        )

    assert not (checkout / ".frankenstein").exists()
    assert registry.list_projects() == ()


def test_create_project_rolls_back_metadata_if_registration_fails(
    registry, tmp_path
):
    existing = make_project(tmp_path / "existing")
    registry.register(existing)

    checkout = tmp_path / "new-checkout"
    checkout.mkdir()

    # Force registration to fail after metadata creation.
    original_register = registry.register

    def fail_register(*args, **kwargs):
        raise ProjectPathAlreadyRegisteredError("simulated failure")

    registry.register = fail_register

    with pytest.raises(ProjectPathAlreadyRegisteredError):
        registry.create_project(
            checkout,
            manifest={
                "schema_version": 1,
                "id": "new-project",
                "name": "New Project",
                "project_type": "generic",
            },
            roles={
                "schema_version": 2,
                "roles": {"executor": {"harnesses": [{"name": "direct"}]}},
            },
            resource_lock={"schema_version": 1, "resources": []},
        )

    registry.register = original_register
    assert not (checkout / ".frankenstein").exists()
    assert existing.is_dir()


def test_remove_project_requires_confirmation(registry, tmp_path):
    path = make_project(tmp_path / "project")
    registry.register(path)

    with pytest.raises(ProjectRemovalConfirmationRequiredError):
        registry.remove_project("test-project")

    assert registry.get("test-project").project_id == "test-project"
    assert path.is_dir()


def test_remove_project_removes_registry_record_only(registry, tmp_path):
    first = make_project(tmp_path / "first")
    second = make_project(tmp_path / "second")
    registry.register(first)
    registry.register(second, make_active=False)

    removed = registry.remove_project("test-project", confirm=True)

    assert removed.project_id == "test-project"
    assert len(removed.locations) == 2
    assert registry.list_projects() == ()
    assert first.is_dir()
    assert second.is_dir()
    assert (first / ".frankenstein" / "project.yaml").is_file()
    assert (second / ".frankenstein" / "project.yaml").is_file()


def test_remove_unknown_project_raises(registry):
    with pytest.raises(ProjectNotRegisteredError):
        registry.remove_project("missing-project", confirm=True)



def test_location_status_reports_available_checkout(registry, tmp_path):
    path = make_project(tmp_path / "project")
    location = registry.register(path)

    status = registry.get_location_status(
        "test-project", location.location_id
    )

    assert isinstance(status, ProjectLocationStatus)
    assert status.location_id == location.location_id
    assert status.status == "available"
    assert "verified" in status.reason

    # Status inspection must not change persisted verification history.
    assert registry.get_location("test-project", location.location_id) == location


def test_location_status_reports_missing_checkout_without_unregistering(
    registry, tmp_path
):
    path = make_project(tmp_path / "project")
    location = registry.register(path)

    shutil.rmtree(path)

    status = registry.get_location_status(
        "test-project", location.location_id
    )

    assert status.status == "missing"
    assert registry.get_location(
        "test-project", location.location_id
    ) == location
    assert registry.get("test-project").active_location_id == location.location_id


def test_location_status_reports_changed_manifest_as_invalid(
    registry, tmp_path
):
    path = make_project(tmp_path / "project")
    location = registry.register(path)

    (path / ".frankenstein" / "project.yaml").write_text(
        """schema_version: 1
id: test-project
name: Changed
project_type: generic
""",
        encoding="utf-8",
    )

    status = registry.get_location_status(
        "test-project", location.location_id
    )

    assert status.status == "invalid"
    assert "fingerprint" in status.reason


def test_location_status_reports_permission_error_as_inaccessible(
    registry, tmp_path, monkeypatch
):
    path = make_project(tmp_path / "project")
    location = registry.register(path)
    original_stat = Path.stat

    def restricted_stat(self, *args, **kwargs):
        if self == location.display_path:
            raise PermissionError("Access denied for test")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", restricted_stat)

    status = registry.get_location_status(
        "test-project", location.location_id
    )

    assert status.status == "inaccessible"
    assert "Access denied" in status.reason
    assert registry.get_location(
        "test-project", location.location_id
    ) == location


def test_snapshot_remains_pinned_after_checkout_relocation(
    registry, tmp_path
):
    original = make_project(tmp_path / "original")
    destination = make_project(tmp_path / "relocated")

    registered = registry.register(original)
    snapshot = registry.get_snapshot(
        "test-project", registered.location_id
    )

    relocated = registry.relocate(
        "test-project", registered.location_id, destination
    )

    # The existing snapshot must retain its original location.
    assert snapshot.project_id == "test-project"
    assert snapshot.location_id == registered.location_id
    assert snapshot.display_path == original.absolute()
    assert snapshot.canonical_path == original.resolve()

    # The registry must point to the relocated checkout.
    assert relocated.location_id == snapshot.location_id
    assert relocated.canonical_path == destination.resolve()
    assert registry.get_snapshot(
        "test-project", registered.location_id
    ).canonical_path == destination.resolve()


def test_verify_location_rejects_stale_result_after_concurrent_relocation(
    registry, tmp_path, monkeypatch
):
    original = make_project(tmp_path / "original")
    destination = make_project(tmp_path / "relocated")
    registered = registry.register(original)

    original_inspect = registry._inspect_path
    relocation = {"performed": False}

    def inspect_then_relocate(path):
        result = original_inspect(path)

        if (
            Path(path) == original.resolve()
            and not relocation["performed"]
        ):
            relocation["performed"] = True
            registry.relocate(
                "test-project",
                registered.location_id,
                destination,
            )

        return result

    monkeypatch.setattr(
        registry, "_inspect_path", inspect_then_relocate
    )

    with pytest.raises(
        ProjectLocationVerificationError,
        match="changed during verification",
    ):
        registry.verify_location(
            "test-project", registered.location_id
        )

    current = registry.get_location(
        "test-project", registered.location_id
    )

    assert current.location_id == registered.location_id
    assert current.canonical_path == destination.resolve()
    assert original.is_dir()
    assert destination.is_dir()


def test_inspect_path_rejects_symlinked_metadata_directory(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    external = tmp_path / "external-metadata"
    external.mkdir()
    (external / "project.yaml").write_text(
        "schema_version: 1\nid: test-project\nname: Test\n"
        "project_type: generic\n",
        encoding="utf-8",
    )

    try:
        (checkout / ".frankenstein").symlink_to(
            external, target_is_directory=True
        )
    except (OSError, NotImplementedError):
        pytest.skip("Directory symlinks are unavailable.")

    with pytest.raises(ProjectManifestError):
        ProjectLocationRegistry._inspect_path(checkout)


def test_inspect_path_rejects_symlinked_manifest(tmp_path):
    checkout = tmp_path / "checkout"
    metadata = checkout / ".frankenstein"
    metadata.mkdir(parents=True)

    external = tmp_path / "external-project.yaml"
    external.write_text(
        "schema_version: 1\nid: test-project\nname: Test\n"
        "project_type: generic\n",
        encoding="utf-8",
    )

    try:
        (metadata / "project.yaml").symlink_to(external)
    except (OSError, NotImplementedError):
        pytest.skip("File symlinks are unavailable.")

    with pytest.raises(ProjectManifestError):
        ProjectLocationRegistry._inspect_path(checkout)



def test_relocate_rejects_stale_result_after_concurrent_relocation(
    registry, tmp_path, monkeypatch
):
    original = make_project(tmp_path / "original")
    first_destination = make_project(tmp_path / "first-destination")
    second_destination = make_project(tmp_path / "second-destination")
    registered = registry.register(original)

    original_inspect = registry._inspect_path
    nested_relocation = {"performed": False}

    def inspect_then_relocate(path):
        result = original_inspect(path)

        if (
            Path(path) == first_destination.resolve()
            and not nested_relocation["performed"]
        ):
            nested_relocation["performed"] = True
            registry.relocate(
                "test-project",
                registered.location_id,
                second_destination,
            )

        return result

    monkeypatch.setattr(registry, "_inspect_path", inspect_then_relocate)

    with pytest.raises(
        ProjectLocationVerificationError,
        match="changed during relocation",
    ):
        registry.relocate(
            "test-project",
            registered.location_id,
            first_destination,
        )

    current = registry.get_location(
        "test-project", registered.location_id
    )

    assert current.location_id == registered.location_id
    assert current.canonical_path == second_destination.resolve()
    assert original.is_dir()
    assert first_destination.is_dir()
    assert second_destination.is_dir()
