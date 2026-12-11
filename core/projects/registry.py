from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from core.config.loader import ConfigError, load_config


class ProjectRegistryError(Exception):
    """Raised when project registry operations fail."""


PROJECT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")


class ProjectRegistry:
    """Discover project manifests and retrieve projects by stable ID."""

    def __init__(self, projects_dir: str | Path):
        self.projects_dir = Path(projects_dir).resolve()

    def _load_manifest(self, path: Path) -> dict[str, Any]:
        try:
            return load_config(path, "project")
        except ConfigError as exc:
            raise ProjectRegistryError(str(exc)) from exc

    def discover(self) -> list[dict[str, Any]]:
        if not self.projects_dir.is_dir():
            raise ProjectRegistryError(
                f"Projects directory does not exist: {self.projects_dir}"
            )

        manifests = []
        seen_ids = set()

        for path in sorted(
            self.projects_dir.glob("*/.frankenstein/project.yaml")
        ):
            manifest = self._load_manifest(path)
            project_id = manifest["id"]

            if project_id in seen_ids:
                raise ProjectRegistryError(
                    f"Duplicate project ID '{project_id}' found: {path}"
                )

            seen_ids.add(project_id)
            manifests.append(manifest)

        return manifests

    def get(self, project_id: str) -> dict[str, Any]:
        if not isinstance(project_id, str) or not PROJECT_ID_PATTERN.fullmatch(
            project_id
        ):
            raise ProjectRegistryError(f"Invalid project ID: {project_id!r}")

        matches = [
            manifest
            for manifest in self.discover()
            if manifest["id"] == project_id
        ]

        if not matches:
            raise ProjectRegistryError(f"Project not found: {project_id}")

        return matches[0]
