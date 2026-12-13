from pathlib import Path
from uuid import uuid4

from core.projects.location_models import (
    ProjectLocation,
    ProjectLocationRegistryData,
    ProjectLocationSnapshot,
    RegisteredProject,
)


def make_location():
    return ProjectLocation(
        location_id=uuid4(),
        display_path=Path("C:/Projects/example"),
        canonical_path=Path("C:/Projects/example"),
        registered_at="2026-12-11T17:00:00Z",
        last_verified_at="2026-12-11T17:00:00Z",
        manifest_sha256="a" * 64,
    )


def test_registered_project_resolves_active_location():
    location = make_location()
    project = RegisteredProject(
        project_id="example",
        locations=(location,),
        active_location_id=location.location_id,
    )

    assert project.active_location == location
    assert project.get_location(location.location_id) == location


def test_registered_project_without_active_location():
    project = RegisteredProject(
        project_id="example",
        locations=(),
        active_location_id=None,
    )

    assert project.active_location is None


def test_registry_data_holds_projects():
    project = RegisteredProject(
        project_id="example",
        locations=(),
        active_location_id=None,
    )
    registry = ProjectLocationRegistryData(
        schema_version=1,
        projects={"example": project},
    )

    assert registry.projects["example"] == project


def test_location_snapshot_pins_checkout():
    location_id = uuid4()
    snapshot = ProjectLocationSnapshot(
        project_id="example",
        location_id=location_id,
        display_path=Path("C:/Projects/example"),
        canonical_path=Path("C:/Projects/example"),
    )

    assert snapshot.project_id == "example"
    assert snapshot.location_id == location_id