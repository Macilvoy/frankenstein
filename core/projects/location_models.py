from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from uuid import UUID


@dataclass(frozen=True)
class ProjectLocation:
    """One registered local checkout of a logical project."""

    location_id: UUID
    display_path: Path
    canonical_path: Path
    registered_at: str
    last_verified_at: str | None
    manifest_sha256: str | None


@dataclass(frozen=True)
class ProjectLocationStatus:
    """Computed availability and verification state of a checkout."""

    location_id: UUID
    status: str
    reason: str


@dataclass(frozen=True)
class RegisteredProject:
    """A logical project and its registered checkout locations."""

    project_id: str
    locations: tuple[ProjectLocation, ...]
    active_location_id: UUID | None

    def get_location(self, location_id: UUID) -> ProjectLocation | None:
        return next(
            (
                location
                for location in self.locations
                if location.location_id == location_id
            ),
            None,
        )

    @property
    def active_location(self) -> ProjectLocation | None:
        if self.active_location_id is None:
            return None
        return self.get_location(self.active_location_id)


@dataclass(frozen=True)
class ProjectLocationRegistryData:
    """Immutable snapshot of the persistent project location registry."""

    schema_version: int
    projects: Mapping[str, RegisteredProject]


@dataclass(frozen=True)
class ProjectLocationSnapshot:
    """Checkout identity pinned when a task starts."""

    project_id: str
    location_id: UUID
    display_path: Path
    canonical_path: Path