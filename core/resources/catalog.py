from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from core.resources.resolver import (
    ResourceResolutionError,
    ResourceResolver,
    SAFE_SEGMENT,
    TYPE_DIRECTORIES,
)


@dataclass(frozen=True)
class InstalledResourceVersion:
    """Read-only metadata for one validated installed resource package."""

    id: str
    type: str
    version: str
    source: str
    checksum: str
    package_path: Path


class ResourceCatalog:
    """Discover and inspect immutable resource packages in configured stores."""

    def __init__(
        self,
        *,
        builtin_root: str | Path,
        global_root: str | Path,
        project_root: str | Path,
    ):
        self._resolver = ResourceResolver(
            builtin_root=builtin_root,
            global_root=global_root,
            project_root=project_root,
        )

    @staticmethod
    def _validate_identity(
        resource_id: str,
        resource_type: str,
        source: str,
    ) -> None:
        if (
            not isinstance(resource_id, str)
            or not SAFE_SEGMENT.fullmatch(resource_id)
            or resource_id in {".", ".."}
        ):
            raise ResourceResolutionError(
                f"Invalid resource ID: {resource_id!r}"
            )

        if resource_type not in TYPE_DIRECTORIES:
            raise ResourceResolutionError(
                f"Unsupported resource type: {resource_type!r}"
            )

        if source not in {"builtin", "global", "project"}:
            raise ResourceResolutionError(
                f"Unsupported resource source: {source!r}"
            )

    def inspect(
        self,
        resource_id: str,
        resource_type: str,
        version: str,
        source: str,
    ) -> InstalledResourceVersion:
        """Validate and return metadata for one exact installed version."""
        self._validate_identity(resource_id, resource_type, source)

        if (
            not isinstance(version, str)
            or version in {".", ".."}
            or not SAFE_SEGMENT.fullmatch(version)
        ):
            raise ResourceResolutionError(
                f"Invalid resource version: {version!r}"
            )

        resolved = self._resolver.resolve(
            {
                "id": resource_id,
                "type": resource_type,
                "version": version,
                "source": source,
            }
        )

        if resolved is None:
            raise ResourceResolutionError(
                f"Resource '{resource_id}@{version}' is not enabled."
            )

        checksum = hashlib.sha256(
            resolved.content.encode("utf-8")
        ).hexdigest()

        return InstalledResourceVersion(
            id=resource_id,
            type=resource_type,
            version=version,
            source=source,
            checksum=checksum,
            package_path=resolved.package_path,
        )

    def list_versions(
        self,
        resource_id: str,
        resource_type: str,
        source: str,
    ) -> tuple[InstalledResourceVersion, ...]:
        """List and validate every installed version of a resource.

        Results are sorted lexically by version for deterministic output.
        This method does not infer which version is newest.
        """
        self._validate_identity(resource_id, resource_type, source)

        storage_root = self._resolver.roots[source]
        resource_dir = (
            storage_root
            / TYPE_DIRECTORIES[resource_type]
            / resource_id
        )

        try:
            resolved_dir = resource_dir.resolve()
            resolved_dir.relative_to(storage_root)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ResourceResolutionError(
                f"Resource directory escapes or cannot be resolved: {resource_dir}"
            ) from exc

        if not resolved_dir.exists():
            return ()

        if not resolved_dir.is_dir():
            raise ResourceResolutionError(
                f"Resource version path is not a directory: {resolved_dir}"
            )

        try:
            version_dirs = sorted(
                (
                    item.name
                    for item in resolved_dir.iterdir()
                    if item.is_dir()
                )
            )
        except OSError as exc:
            raise ResourceResolutionError(
                f"Cannot enumerate resource versions in '{resolved_dir}': {exc}"
            ) from exc

        return tuple(
            self.inspect(resource_id, resource_type, version, source)
            for version in version_dirs
        )
