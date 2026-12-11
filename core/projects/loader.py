from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.config.loader import ConfigError, load_config
from core.projects.registry import ProjectRegistryError


@dataclass(frozen=True)
class ProjectConfig:
    manifest: dict[str, Any]
    roles: dict[str, Any]
    resource_lock: dict[str, Any]

    @property
    def id(self) -> str:
        return self.manifest["id"]


def _resolve_config_file(config_dir: Path, filename: str) -> Path:
    candidate = Path(filename)

    if candidate.is_absolute():
        raise ProjectRegistryError(
            f"Project configuration path must be relative: {filename}"
        )

    path = (config_dir / candidate).resolve()

    try:
        path.relative_to(config_dir.resolve())
    except ValueError as exc:
        raise ProjectRegistryError(
            f"Project configuration path escapes .frankenstein: {filename}"
        ) from exc

    return path


def load_project(project_dir: str | Path) -> ProjectConfig:
    """Load project configuration from <project>/.frankenstein/."""
    directory = Path(project_dir).resolve()

    if not directory.is_dir():
        raise ProjectRegistryError(f"Project directory does not exist: {directory}")

    config_dir = directory / ".frankenstein"
    manifest_path = config_dir / "project.yaml"

    if not manifest_path.is_file():
        raise ProjectRegistryError(
            f"Required project configuration is missing: {manifest_path}"
        )

    try:
        manifest = load_config(manifest_path, "project")
    except ConfigError as exc:
        raise ProjectRegistryError(str(exc)) from exc

    files = {
        "roles": (manifest.get("roles_file", "roles.yaml"), "roles"),
        "resource_lock": (
            manifest.get("resource_lock", "resource-lock.yaml"),
            "resource-lock",
        ),
    }

    loaded = {}

    for key, (filename, config_type) in files.items():
        path = _resolve_config_file(config_dir, filename)

        if not path.is_file():
            raise ProjectRegistryError(
                f"Required project configuration is missing: {path}"
            )

        try:
            loaded[key] = load_config(path, config_type)
        except ConfigError as exc:
            raise ProjectRegistryError(str(exc)) from exc

    return ProjectConfig(
        manifest=manifest,
        roles=loaded["roles"],
        resource_lock=loaded["resource_lock"],
    )
