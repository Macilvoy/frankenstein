
from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

import core.projects.location_storage as storage_module
from core.projects.location_models import (
    ProjectLocation,
    ProjectLocationRegistryData,
    RegisteredProject,
)
from core.projects.location_storage import (
    ProjectLocationStorage,
    ProjectLocationStorageError,
)


def make_symlink_or_skip(link, target, *, target_is_directory=False):
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation is unavailable: {exc}")


def make_data(
    project_id: str = "test-project",
    *,
    location_id=None,
    path: Path | None = None,
) -> ProjectLocationRegistryData:
    location_id = location_id or uuid4()
    path = path or Path("C:/projects/test-project")

    location = ProjectLocation(
        location_id=location_id,
        display_path=path,
        canonical_path=path,
        registered_at="2026-12-11T12:00:00Z",
        last_verified_at=None,
        manifest_sha256="a" * 64,
    )

    project = RegisteredProject(
        project_id=project_id,
        locations=(location,),
        active_location_id=location_id,
    )

    return ProjectLocationRegistryData(
        schema_version=1,
        projects={project_id: project},
    )


def test_registry_directory_symlink_is_rejected(tmp_path):
    target = tmp_path / "real-registry"
    target.mkdir()
    link = tmp_path / "linked-registry"
    make_symlink_or_skip(link, target, target_is_directory=True)

    storage = ProjectLocationStorage(link)

    with pytest.raises(ProjectLocationStorageError, match="must not be a symlink"):
        storage.load()


def test_registry_lock_symlink_is_rejected(tmp_path):
    storage = ProjectLocationStorage(tmp_path / "registry")
    storage.registry_dir.mkdir(parents=True)
    target = tmp_path / "real-lock"
    target.write_bytes(b"\0")
    make_symlink_or_skip(storage.lock_path, target)

    with pytest.raises(ProjectLocationStorageError, match="lock file must not be a symlink"):
        storage.load()

    assert target.read_bytes() == b"\0"


def test_primary_registry_symlink_is_rejected_even_with_valid_backup(tmp_path):
    storage = ProjectLocationStorage(tmp_path / "registry")
    storage.registry_dir.mkdir(parents=True)

    valid = b'{"schema_version":1,"projects":{}}\n'
    storage.backup_path.write_bytes(valid)

    target = tmp_path / "external-primary.json"
    target.write_bytes(valid)
    make_symlink_or_skip(storage.registry_path, target)

    with pytest.raises(ProjectLocationStorageError, match="primary registry file must not be a symlink"):
        storage.load()

    assert target.read_bytes() == valid
    assert storage.backup_path.read_bytes() == valid


def test_backup_registry_symlink_is_rejected_even_with_valid_primary(tmp_path):
    storage = ProjectLocationStorage(tmp_path / "registry")
    storage.registry_dir.mkdir(parents=True)

    valid = b'{"schema_version":1,"projects":{}}\n'
    storage.registry_path.write_bytes(valid)

    target = tmp_path / "external-backup.json"
    target.write_bytes(valid)
    make_symlink_or_skip(storage.backup_path, target)

    with pytest.raises(ProjectLocationStorageError, match="registry backup file must not be a symlink"):
        storage.load()

    assert target.read_bytes() == valid
    assert storage.registry_path.read_bytes() == valid


def test_default_registry_directory_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(storage_module.platform, "system", lambda: "Windows")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    storage = ProjectLocationStorage()

    assert storage.registry_dir == tmp_path / "Frankenstein" / "registry"


def test_default_registry_directory_linux_xdg(monkeypatch, tmp_path):
    monkeypatch.setattr(storage_module.platform, "system", lambda: "Linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))

    storage = ProjectLocationStorage()

    assert storage.registry_dir == tmp_path / "data" / "frankenstein" / "registry"


def test_default_registry_directory_linux_fallback(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(storage_module.platform, "system", lambda: "Linux")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    storage = ProjectLocationStorage()

    assert storage.registry_dir == (
        tmp_path / ".local" / "share" / "frankenstein" / "registry"
    )


def test_default_registry_directory_macos(monkeypatch, tmp_path):
    monkeypatch.setattr(storage_module.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    storage = ProjectLocationStorage()

    assert storage.registry_dir == (
        tmp_path / "Library" / "Application Support"
        / "Frankenstein" / "registry"
    )


def test_first_launch_returns_empty_registry(tmp_path):
    storage = ProjectLocationStorage(tmp_path)

    data = storage.load()

    assert data.schema_version == 1
    assert dict(data.projects) == {}
    assert not storage.registry_path.exists()


def test_save_and_load_round_trip(tmp_path):
    storage = ProjectLocationStorage(tmp_path)
    original = make_data()

    storage.save(original)
    loaded = storage.load()

    project = loaded.projects["test-project"]
    assert project.project_id == "test-project"
    assert project.active_location_id == original.projects[
        "test-project"
    ].active_location_id
    assert project.locations[0].canonical_path == Path(
        "C:/projects/test-project"
    )


def test_save_creates_backup_of_previous_valid_registry(tmp_path):
    storage = ProjectLocationStorage(tmp_path)

    first = make_data(path=Path("C:/projects/first"))
    second = make_data(path=Path("C:/projects/second"))

    storage.save(first)
    first_content = storage.registry_path.read_bytes()

    storage.save(second)

    assert storage.backup_path.read_bytes() == first_content
    assert storage.load().projects["test-project"].locations[
        0
    ].canonical_path == Path("C:/projects/second")


def test_invalid_data_is_rejected_before_write(tmp_path):
    storage = ProjectLocationStorage(tmp_path)

    invalid = ProjectLocationRegistryData(
        schema_version=99,
        projects={},
    )

    with pytest.raises(ProjectLocationStorageError, match="Refusing to save"):
        storage.save(invalid)

    assert not storage.registry_path.exists()


def test_corrupt_primary_is_preserved_and_recovered_from_backup(tmp_path):
    storage = ProjectLocationStorage(tmp_path)

    original = make_data()
    storage.save(original)

    # Create a valid backup by saving a second version.
    replacement = make_data(path=Path("C:/projects/replacement"))
    storage.save(replacement)

    backup_content = storage.backup_path.read_bytes()
    storage.registry_path.write_text(
        '{"schema_version": ',
        encoding="utf-8",
    )

    loaded = storage.load()

    assert loaded.projects["test-project"].locations[
        0
    ].canonical_path == Path("C:/projects/test-project")
    assert storage.registry_path.read_bytes() == backup_content

    preserved = list(tmp_path.glob("projects.corrupt-*.json"))
    assert len(preserved) == 1
    assert preserved[0].read_text(encoding="utf-8") == '{"schema_version": '


def test_missing_primary_is_recovered_from_backup(tmp_path):
    storage = ProjectLocationStorage(tmp_path)

    storage.save(make_data())
    storage.save(make_data(path=Path("C:/projects/second")))

    expected_backup = storage.backup_path.read_bytes()
    storage.registry_path.unlink()

    loaded = storage.load()

    assert loaded.projects["test-project"].locations[
        0
    ].canonical_path == Path("C:/projects/test-project")
    assert storage.registry_path.read_bytes() == expected_backup


def test_corrupt_primary_without_backup_raises_and_preserves_file(tmp_path):
    storage = ProjectLocationStorage(tmp_path)
    storage.registry_dir.mkdir(parents=True, exist_ok=True)
    corrupt_content = '{"broken":'
    storage.registry_path.write_text(corrupt_content, encoding="utf-8")

    with pytest.raises(ProjectLocationStorageError, match="no backup exists"):
        storage.load()

    assert storage.registry_path.read_text(encoding="utf-8") == corrupt_content


def test_invalid_primary_and_backup_raise(tmp_path):
    storage = ProjectLocationStorage(tmp_path)
    storage.registry_dir.mkdir(parents=True, exist_ok=True)
    storage.registry_path.write_text("{", encoding="utf-8")
    storage.backup_path.write_text("{", encoding="utf-8")

    with pytest.raises(
        ProjectLocationStorageError,
        match="Neither the primary registry nor its backup is valid",
    ):
        storage.load()

    assert storage.registry_path.read_text(encoding="utf-8") == "{"
    assert storage.backup_path.read_text(encoding="utf-8") == "{"


def test_failed_primary_write_keeps_previous_registry_recoverable(
    tmp_path, monkeypatch
):
    storage = ProjectLocationStorage(tmp_path)
    original = make_data(path=Path("C:/projects/original"))
    replacement = make_data(path=Path("C:/projects/replacement"))
    storage.save(original)

    original_content = storage.registry_path.read_bytes()
    real_atomic_write = storage._atomic_write

    def fail_primary_write(destination, content):
        if destination == storage.registry_path:
            raise ProjectLocationStorageError("simulated write failure")
        return real_atomic_write(destination, content)

    monkeypatch.setattr(storage, "_atomic_write", fail_primary_write)

    with pytest.raises(ProjectLocationStorageError, match="simulated"):
        storage.save(replacement)

    assert storage.registry_path.read_bytes() == original_content


def test_update_applies_change_under_storage_transaction(tmp_path):
    storage = ProjectLocationStorage(tmp_path)
    storage.save(make_data())

    def update(current):
        projects = dict(current.projects)
        projects["another-project"] = RegisteredProject(
            project_id="another-project",
            locations=(),
            active_location_id=None,
        )

        return ProjectLocationRegistryData(
            schema_version=1,
            projects=projects,
        )

    result = storage.update(update)

    assert set(result.projects) == {
        "test-project",
        "another-project",
    }
    assert set(storage.load().projects) == {
        "test-project",
        "another-project",
    }


def test_update_requires_registry_data_return_value(tmp_path):
    storage = ProjectLocationStorage(tmp_path)

    with pytest.raises(
        ProjectLocationStorageError,
        match="must return ProjectLocationRegistryData",
    ):
        storage.update(lambda current: None)


def test_save_rejects_invalid_project_id(tmp_path):
    storage = ProjectLocationStorage(tmp_path)

    invalid = make_data(project_id="INVALID ID")

    with pytest.raises(ProjectLocationStorageError, match="Refusing to save"):
        storage.save(invalid)

def test_concurrent_process_updates_do_not_lose_projects(tmp_path):
    import subprocess
    import sys
    import time

    registry_dir = tmp_path / "registry"
    ready_dir = tmp_path / "ready"
    ready_dir.mkdir()
    start_file = tmp_path / "start"

    child_script = """
import sys
import time
from pathlib import Path

from core.projects.location_models import (
    ProjectLocationRegistryData,
    RegisteredProject,
)
from core.projects.location_storage import ProjectLocationStorage

registry_dir = Path(sys.argv[1])
project_id = sys.argv[2]
ready_file = Path(sys.argv[3])
start_file = Path(sys.argv[4])

ready_file.touch()

deadline = time.monotonic() + 15
while not start_file.exists():
    if time.monotonic() > deadline:
        raise TimeoutError("Timed out waiting for concurrent start.")
    time.sleep(0.01)

storage = ProjectLocationStorage(registry_dir)

for _ in range(10):
    def add_project(current):
        projects = dict(current.projects)
        projects[project_id] = RegisteredProject(
            project_id=project_id,
            locations=(),
            active_location_id=None,
        )
        return ProjectLocationRegistryData(
            schema_version=current.schema_version,
            projects=projects,
        )

    storage.update(add_project)
"""

    processes = []

    try:
        for project_id in ("concurrent-a", "concurrent-b"):
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    child_script,
                    str(registry_dir),
                    project_id,
                    str(ready_dir / f"{project_id}.ready"),
                    str(start_file),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            processes.append((project_id, process))

        deadline = time.monotonic() + 15
        while not all(
            (ready_dir / f"{project_id}.ready").exists()
            for project_id, _ in processes
        ):
            if time.monotonic() > deadline:
                raise TimeoutError("Child processes did not become ready.")
            time.sleep(0.02)

        start_file.touch()

        for project_id, process in processes:
            stdout, stderr = process.communicate(timeout=30)
            assert process.returncode == 0, (
                f"{project_id} failed.\nstdout: {stdout}\nstderr: {stderr}"
            )

        data = ProjectLocationStorage(registry_dir).load()

        assert set(data.projects) == {"concurrent-a", "concurrent-b"}

    finally:
        for _, process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()


def test_duplicate_json_keys_are_rejected(tmp_path):
    import pytest
    from core.projects.location_storage import (
        ProjectLocationStorage,
        ProjectLocationStorageError,
    )

    storage = ProjectLocationStorage(tmp_path / "registry")
    raw = b'{"schema_version":1,"schema_version":1,"projects":{}}'

    with pytest.raises(ProjectLocationStorageError, match="Duplicate JSON key"):
        storage._decode_and_validate(raw, storage.registry_path)


def test_backup_recovery_emits_warning(tmp_path):
    import pytest
    from core.projects.location_storage import ProjectLocationStorage

    storage = ProjectLocationStorage(tmp_path / "registry")
    storage.registry_dir.mkdir(parents=True)

    valid_backup = b'{"schema_version":1,"projects":{}}\n'
    storage.backup_path.write_bytes(valid_backup)
    storage.registry_path.write_text("{invalid", encoding="utf-8")

    with pytest.warns(RuntimeWarning, match="validated backup was restored"):
        data = storage.load()

    assert data.schema_version == 1
    assert not data.projects
    assert storage.registry_path.read_bytes() == valid_backup
    assert list(storage.registry_dir.glob("projects.corrupt-*.json"))


def test_storage_rejects_active_location_not_in_project(tmp_path):
    from core.projects.location_storage import (
        ProjectLocationStorage,
        ProjectLocationStorageError,
    )

    storage = ProjectLocationStorage(tmp_path / "registry")
    storage.registry_dir.mkdir(parents=True)

    storage.registry_path.write_text(
        """{
          "schema_version": 1,
          "projects": {
            "test-project": {
              "active_location_id": "11111111-1111-4111-8111-111111111111",
              "locations": []
            }
          }
        }""",
        encoding="utf-8",
    )

    with pytest.raises(
        ProjectLocationStorageError,
        match="active location",
    ):
        storage.load()


def test_storage_rejects_duplicate_location_uuids_across_projects(tmp_path):
    from core.projects.location_storage import (
        ProjectLocationStorage,
        ProjectLocationStorageError,
    )

    storage = ProjectLocationStorage(tmp_path / "registry")
    storage.registry_dir.mkdir(parents=True)

    location = {
        "location_id": "11111111-1111-4111-8111-111111111111",
        "display_path": "C:/projects/one",
        "canonical_path": "C:/projects/one",
        "registered_at": "2026-12-11T12:00:00Z",
        "last_verified_at": "2026-12-11T12:00:00Z",
        "manifest_sha256": "a" * 64,
    }

    storage.registry_path.write_text(
        __import__("json").dumps({
            "schema_version": 1,
            "projects": {
                "project-one": {
                    "active_location_id": location["location_id"],
                    "locations": [location],
                },
                "project-two": {
                    "active_location_id": None,
                    "locations": [location],
                },
            },
        }),
        encoding="utf-8",
    )

    with pytest.raises(
        ProjectLocationStorageError,
        match="Duplicate location UUID",
    ):
        storage.load()


def test_storage_rejects_duplicate_canonical_checkout_paths_across_projects(
    tmp_path,
):
    import json

    storage = ProjectLocationStorage(tmp_path / "registry")
    shared_path = Path("C:/projects/shared")
    first = make_data("project-one", path=shared_path).projects[
        "project-one"
    ]
    second = make_data("project-two", path=shared_path).projects[
        "project-two"
    ]
    data = ProjectLocationRegistryData(
        schema_version=1,
        projects={"project-one": first, "project-two": second},
    )
    storage.registry_dir.mkdir(parents=True)
    storage.registry_path.write_text(
        json.dumps(storage._to_document(data)),
        encoding="utf-8",
    )

    with pytest.raises(
        ProjectLocationStorageError,
        match="Duplicate canonical checkout path",
    ):
        storage.load()


def test_backup_with_duplicate_checkout_paths_is_not_restored(tmp_path):
    import json

    storage = ProjectLocationStorage(tmp_path / "registry")
    shared_path = Path("C:/projects/shared")
    first = make_data("project-one", path=shared_path).projects[
        "project-one"
    ]
    second = make_data("project-two", path=shared_path).projects[
        "project-two"
    ]
    invalid_backup = storage._to_document(
        ProjectLocationRegistryData(
            schema_version=1,
            projects={"project-one": first, "project-two": second},
        )
    )
    storage.registry_dir.mkdir(parents=True)
    corrupt_primary = b"{invalid primary"
    backup_bytes = (json.dumps(invalid_backup) + "\n").encode("utf-8")
    storage.registry_path.write_bytes(corrupt_primary)
    storage.backup_path.write_bytes(backup_bytes)

    with pytest.raises(
        ProjectLocationStorageError,
        match="Neither the primary registry nor its backup is valid",
    ):
        storage.load()

    assert storage.registry_path.read_bytes() == corrupt_primary
    assert storage.backup_path.read_bytes() == backup_bytes
