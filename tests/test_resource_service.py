from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from core.projects.location_registry import ProjectLocationRegistry
from core.resources.service import ProjectResourceService

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "docs" / "examples" / "project-configs" / "trendscope"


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


def test_service_is_bound_to_verified_registered_checkout(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    location = registry.register(checkout)
    global_root = tmp_path / "global"
    global_root.mkdir()

    service = ProjectResourceService.for_registered_project(
        "trendscope", builtin_root=ROOT / "resources",
        global_root=global_root, registry=registry,
        location_id=location.location_id,
    )
    assert service.project_id == "trendscope"
    assert service.location_id == location.location_id
    assert service.lock_path == checkout.resolve() / ".frankenstein" / "resource-lock.yaml"


def test_service_rejects_unregistered_project(tmp_path):
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    global_root = tmp_path / "global"
    global_root.mkdir()
    with pytest.raises(Exception):
        ProjectResourceService.for_registered_project(
            "trendscope", builtin_root=ROOT / "resources",
            global_root=global_root, registry=registry,
        )


def test_retention_inventory_includes_registered_checkout_and_never_prunes(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    location = registry.register(checkout)

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert inventory.complete
    assert inventory.inspected_locations == (("trendscope", location.location_id),)
    assert any(
        item.resource_id == "core.safety-baseline"
        and item.version == "1.0.0"
        and item.lock_kind == "current"
        for item in inventory.references
    )
    assert inventory.safe_to_prune == ()


def test_retention_inventory_fails_closed_for_unavailable_checkout(tmp_path):
    checkout = make_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(checkout)
    shutil.rmtree(checkout)

    inventory = ProjectResourceService.retention_inventory(registry=registry)

    assert not inventory.complete
    assert inventory.problems
    assert inventory.safe_to_prune == ()
