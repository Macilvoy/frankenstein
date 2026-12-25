from __future__ import annotations

import hashlib
import re
from importlib.metadata import PackageNotFoundError, version as package_version

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.config.loader import ConfigError, load_config, validate_config


class ResourceResolutionError(Exception):
    """Raised when a locked resource cannot be resolved safely."""


TYPE_DIRECTORIES = {
    "instruction": "instructions",
    "workflow": "workflows",
    "skill": "skills",
    "project-profile": "project-profiles",
    "template": "templates",
    "integration-config": "integration-configs",
    "role-config": "role-configs",
}

SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
SHA256_PATTERN = re.compile(r"^[a-fA-F0-9]{64}$")


@dataclass(frozen=True)
class ResolvedResource:
    manifest: dict[str, Any]
    content: str
    package_path: Path
    content_path: Path | None
    source: str
    override_of: dict[str, Any] | None = None



@dataclass(frozen=True)
class ResolvedResourceSet:
    """Resources resolved from a project resource lock, in lock-file order."""

    resources: tuple[ResolvedResource, ...]


class ResourceResolver:
    def __init__(
        self,
        *,
        builtin_root: str | Path,
        global_root: str | Path,
        project_root: str | Path,
        frankenstein_version: str | None = None,
    ):
        if frankenstein_version is None:
            try:
                frankenstein_version = package_version("frankenstein-orchestrator")
            except PackageNotFoundError:
                # Source-checkout fallback; keep aligned with pyproject.toml.
                frankenstein_version = "0.1.0"
        try:
            self.frankenstein_version = Version(frankenstein_version)
        except InvalidVersion as exc:
            raise ValueError("frankenstein_version must be a valid version.") from exc
        self.roots = {
            "builtin": Path(builtin_root).resolve(),
            "global": Path(global_root).resolve(),
            "project": Path(project_root).resolve(),
        }

    @staticmethod
    def _resolve_path(path: Path, *, description: str) -> Path:
        try:
            return path.resolve()
        except (OSError, RuntimeError) as exc:
            raise ResourceResolutionError(
                f"Cannot resolve {description} path '{path}': {exc}"
            ) from exc

    @staticmethod
    def _validate_lock_entry(lock_entry: dict[str, Any]) -> None:
        if not isinstance(lock_entry, dict):
            raise ResourceResolutionError("Lock entry must be an object.")

        enabled = lock_entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ResourceResolutionError("Resource enabled flag must be boolean.")

        for field in ("id", "type", "version", "source"):
            if not isinstance(lock_entry.get(field), str) or not lock_entry[field]:
                raise ResourceResolutionError(
                    f"Resource {field} is missing or invalid."
                )

        for field in ("id", "version"):
            value = lock_entry[field]
            if (
                value in {".", ".."}
                or not SAFE_SEGMENT.fullmatch(value)
            ):
                raise ResourceResolutionError(
                    f"Resource {field} is not a safe path segment."
                )

        checksum = lock_entry.get("checksum")
        if checksum is not None:
            if not isinstance(checksum, str) or not SHA256_PATTERN.fullmatch(checksum):
                raise ResourceResolutionError(
                    "Resource lock checksum must be a 64-character SHA-256 hex digest."
                )

    @staticmethod
    def _validate_dependency_graph(
        resources: list[ResolvedResource],
        lock_entries: dict[str, dict[str, Any]],
    ) -> None:
        """Validate locked dependencies and reject circular references."""
        resolved_by_id = {
            resource.manifest["id"]: resource
            for resource in resources
        }

        enabled_by_id = {
            resource_id: entry.get("enabled", True)
            for resource_id, entry in lock_entries.items()
        }

        graph: dict[str, list[str]] = {}

        for resource in resources:
            resource_id = resource.manifest["id"]
            dependencies = resource.manifest.get("dependencies", [])
            graph[resource_id] = []
            seen_dependencies: set[str] = set()

            for dependency in dependencies:
                dependency_id = dependency["id"]
                dependency_version = dependency["version"]
                optional = dependency.get("optional", False)

                if dependency_id in seen_dependencies:
                    raise ResourceResolutionError(
                        f"Resource '{resource_id}' declares duplicate "
                        f"dependency '{dependency_id}'."
                    )
                seen_dependencies.add(dependency_id)

                lock_entry = lock_entries.get(dependency_id)

                if lock_entry is None:
                    if optional:
                        continue
                    raise ResourceResolutionError(
                        f"Resource '{resource_id}' requires dependency "
                        f"'{dependency_id}', which is missing from the resource lock."
                    )

                if not enabled_by_id[dependency_id]:
                    if optional:
                        continue
                    raise ResourceResolutionError(
                        f"Resource '{resource_id}' requires dependency "
                        f"'{dependency_id}', but it is disabled in the resource lock."
                    )

                if lock_entry["version"] != dependency_version:
                    raise ResourceResolutionError(
                        f"Resource '{resource_id}' requires "
                        f"'{dependency_id}@{dependency_version}', but the lock "
                        f"specifies version '{lock_entry['version']}'."
                    )

                if dependency_id not in resolved_by_id:
                    raise ResourceResolutionError(
                        f"Dependency '{dependency_id}' of resource "
                        f"'{resource_id}' was not resolved."
                    )

                graph[resource_id].append(dependency_id)

        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(resource_id: str, chain: list[str]) -> None:
            if resource_id in visiting:
                cycle = chain + [resource_id]
                raise ResourceResolutionError(
                    "Resource dependency cycle detected: "
                    + " -> ".join(cycle)
                )

            if resource_id in visited:
                return

            visiting.add(resource_id)

            for dependency_id in graph.get(resource_id, []):
                visit(dependency_id, chain + [resource_id])

            visiting.remove(resource_id)
            visited.add(resource_id)

        for resource_id in graph:
            visit(resource_id, [])

    def _validate_mandatory_resources(
        self,
        lock_entries: dict[str, dict[str, Any]],
    ) -> None:
        """Require mandatory built-in resources to remain locked and enabled."""
        builtin_root = self.roots["builtin"]

        if not builtin_root.exists():
            return

        for manifest_path in builtin_root.rglob("resource.json"):
            try:
                resolved_path = self._resolve_path(
                    manifest_path,
                    description="mandatory resource manifest",
                )
                resolved_path.relative_to(builtin_root)
            except (ResourceResolutionError, ValueError) as exc:
                raise ResourceResolutionError(
                    f"Invalid built-in resource manifest path '{manifest_path}': {exc}"
                ) from exc

            try:
                manifest = load_config(resolved_path, "resource")
            except ConfigError as exc:
                raise ResourceResolutionError(str(exc)) from exc

            metadata = manifest.get("metadata", {})
            if not isinstance(metadata, dict) or metadata.get("mandatory") is not True:
                continue

            resource_id = manifest["id"]
            entry = lock_entries.get(resource_id)

            if entry is None:
                raise ResourceResolutionError(
                    f"Mandatory resource '{resource_id}' is missing from the resource lock."
                )

            if (
                entry.get("source") != "builtin"
                or entry.get("type") != manifest["type"]
                or entry.get("version") != manifest["version"]
                or entry.get("enabled", True) is not True
                or "override_of" in entry
            ):
                raise ResourceResolutionError(
                    f"Mandatory resource '{resource_id}@{manifest['version']}' "
                    "must remain enabled at its built-in version and cannot be overridden."
                )

    def _validate_overrides(
        self,
        lock_entries: dict[str, dict[str, Any]],
    ) -> None:
        """Validate explicit project-to-global resource replacement relationships."""
        for resource_id, entry in lock_entries.items():
            override = entry.get("override_of")
            if override is None:
                continue

            if entry.get("source") != "project":
                raise ResourceResolutionError(
                    f"Resource '{resource_id}' declares override_of but is not project-sourced."
                )

            baseline_entry = {
                "id": resource_id,
                "type": entry["type"],
                "version": override["version"],
                "source": "global",
            }

            if "checksum" in override:
                baseline_entry["checksum"] = override["checksum"]

            try:
                baseline = self.resolve(baseline_entry)
            except ResourceResolutionError as exc:
                raise ResourceResolutionError(
                    f"Invalid global override baseline for '{resource_id}': {exc}"
                ) from exc

            if baseline is None:
                raise ResourceResolutionError(
                    f"Global override baseline for '{resource_id}' is disabled."
                )

            metadata = baseline.manifest.get("metadata", {})
            if isinstance(metadata, dict) and metadata.get("mandatory") is True:
                raise ResourceResolutionError(
                    f"Mandatory resource '{resource_id}' cannot be overridden."
                )

    def resolve_all(self, lock_config: dict[str, Any]) -> ResolvedResourceSet:
        """Resolve locked resources and validate their dependency graph."""
        try:
            validate_config(lock_config, "resource-lock", source="<memory>")
        except ConfigError as exc:
            raise ResourceResolutionError(
                f"Invalid resource lock: {exc}"
            ) from exc

        lock_entries: dict[str, dict[str, Any]] = {}

        for index, entry in enumerate(lock_config["resources"]):
            try:
                self._validate_lock_entry(entry)
            except ResourceResolutionError as exc:
                raise ResourceResolutionError(
                    f"Invalid resource lock entry at index {index}: {exc}"
                ) from exc

            resource_id = entry["id"]

            if resource_id in lock_entries:
                raise ResourceResolutionError(
                    f"Duplicate resource ID in lock at index {index}: "
                    f"'{resource_id}'."
                )

            lock_entries[resource_id] = entry

        try:
            self._validate_mandatory_resources(lock_entries)
            self._validate_overrides(lock_entries)
        except ResourceResolutionError as exc:
            raise ResourceResolutionError(
                f"Resource lock policy validation failed: {exc}"
            ) from exc

        resolved = []

        for index, entry in enumerate(lock_config["resources"]):
            try:
                resource = self.resolve(entry)
            except ResourceResolutionError as exc:
                resource_id = entry.get("id", "<unknown>")
                raise ResourceResolutionError(
                    f"Failed to resolve resource at lock index {index} "
                    f"({resource_id}): {exc}"
                ) from exc

            if resource is not None:
                resolved.append(resource)

        try:
            self._validate_dependency_graph(resolved, lock_entries)
        except ResourceResolutionError as exc:
            raise ResourceResolutionError(
                f"Resource dependency validation failed: {exc}"
            ) from exc

        return ResolvedResourceSet(resources=tuple(resolved))

    def resolve(self, lock_entry: dict[str, Any]) -> ResolvedResource | None:
        self._validate_lock_entry(lock_entry)

        if lock_entry.get("enabled", True) is False:
            return None

        source = lock_entry["source"]
        if source not in self.roots:
            raise ResourceResolutionError(
                f"Unsupported resource source: {source!r}"
            )

        resource_type = lock_entry["type"]
        type_directory = TYPE_DIRECTORIES.get(resource_type)
        if type_directory is None:
            raise ResourceResolutionError(
                f"Unsupported resource type: {resource_type!r}"
            )

        resource_id = lock_entry["id"]
        version = lock_entry["version"]
        storage_root = self.roots[source]

        package_path = self._resolve_path(
            storage_root / type_directory / resource_id / version,
            description="resource package",
        )

        try:
            package_path.relative_to(storage_root)
        except ValueError as exc:
            raise ResourceResolutionError(
                "Resource package path escapes its storage root."
            ) from exc

        manifest_path = self._resolve_path(
            package_path / "resource.json",
            description="resource manifest",
        )

        try:
            manifest_path.relative_to(package_path)
        except ValueError as exc:
            raise ResourceResolutionError(
                "Resource manifest path escapes its package."
            ) from exc

        if not manifest_path.is_file():
            raise ResourceResolutionError(
                f"Resource manifest not found: {manifest_path}"
            )

        try:
            manifest = load_config(manifest_path, "resource")
        except ConfigError as exc:
            raise ResourceResolutionError(str(exc)) from exc

        compatibility = manifest.get("compatibility", {})
        required_version = compatibility.get("frankenstein")
        if required_version is not None:
            try:
                version_specifier = SpecifierSet(required_version)
            except (InvalidSpecifier, TypeError) as exc:
                raise ResourceResolutionError(
                    f"Resource '{manifest['id']}' declares an invalid Frankenstein version constraint."
                ) from exc
            if not version_specifier.contains(self.frankenstein_version, prereleases=True):
                raise ResourceResolutionError(
                    f"Resource '{manifest['id']}@{manifest['version']}' requires "
                    f"Frankenstein {required_version}; installed version is "
                    f"{self.frankenstein_version}."
                )

        for field in ("id", "type", "version"):
            if manifest[field] != lock_entry[field]:
                raise ResourceResolutionError(
                    f"Resource {field} mismatch: lock specifies "
                    f"{lock_entry[field]!r}, manifest specifies "
                    f"{manifest[field]!r}."
                )

        content_path = None

        if "content" in manifest:
            content = manifest["content"]
            content_bytes = content.encode("utf-8")
        else:
            relative_path = Path(manifest["content_path"])
            if relative_path.is_absolute():
                raise ResourceResolutionError(
                    "Resource content path must be relative."
                )

            content_path = self._resolve_path(
                package_path / relative_path,
                description="resource content",
            )

            try:
                content_path.relative_to(package_path)
            except ValueError as exc:
                raise ResourceResolutionError(
                    "Resource content path escapes its package."
                ) from exc

            if not content_path.is_file():
                raise ResourceResolutionError(
                    f"Resource content file not found: {content_path}"
                )

            try:
                content_bytes = content_path.read_bytes()
            except OSError as exc:
                raise ResourceResolutionError(
                    f"Cannot read resource content file '{content_path}': {exc}"
                ) from exc

            try:
                content = content_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ResourceResolutionError(
                    "Resource content must be valid UTF-8."
                ) from exc

        checksum = hashlib.sha256(content_bytes).hexdigest()

        for label, expected in (
            ("manifest", manifest.get("checksum")),
            ("lock", lock_entry.get("checksum")),
        ):
            if expected is not None and expected.lower() != checksum:
                raise ResourceResolutionError(
                    f"Resource {label} checksum mismatch for "
                    f"'{resource_id}@{version}'."
                )

        return ResolvedResource(
            manifest=manifest,
            content=content,
            package_path=package_path,
            content_path=content_path,
            source=source,
            override_of=lock_entry.get("override_of"),
        )
