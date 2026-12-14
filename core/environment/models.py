from __future__ import annotations

from dataclasses import dataclass
import re


_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_DISTRIBUTION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_VERSION_SPECIFIER = re.compile(
    r"^(?:[<>=!~]{1,2}[A-Za-z0-9.*+_-]+(?:,[<>=!~]{1,2}[A-Za-z0-9.*+_-]+)*)?$"
)
_IMPORT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


@dataclass(frozen=True)
class DependencySpec:
    """Declarative requirement for an isolated Python dependency."""

    identifier: str
    distribution: str
    import_name: str
    version_specifier: str = ""
    install_timeout_seconds: int = 900
    constraints: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _IDENTIFIER.fullmatch(self.identifier):
            raise ValueError("Invalid dependency identifier.")
        if not _DISTRIBUTION.fullmatch(self.distribution):
            raise ValueError("Invalid Python distribution name.")
        if not _IMPORT_NAME.fullmatch(self.import_name):
            raise ValueError("Invalid Python import name.")
        if not _VERSION_SPECIFIER.fullmatch(self.version_specifier):
            raise ValueError("Invalid version specifier.")
        if not 10 <= self.install_timeout_seconds <= 3600:
            raise ValueError("Installation timeout must be 10–3600 seconds.")

        constraint_pattern = re.compile(
            r"^[A-Za-z0-9][A-Za-z0-9._-]*"
            r"(?:\s*(?:===|==|!=|~=|<=|>=|<|>)\s*"
            r"[A-Za-z0-9.*+!_-]+"
            r"(?:,\s*(?:===|==|!=|~=|<=|>=|<|>)\s*"
            r"[A-Za-z0-9.*+!_-]+)*)?$"
        )
        if not isinstance(self.constraints, tuple):
            raise ValueError("constraints must be a tuple.")
        for constraint in self.constraints:
            if (
                not isinstance(constraint, str)
                or not constraint_pattern.fullmatch(constraint)
            ):
                raise ValueError(f"Invalid dependency constraint: {constraint!r}")

    @property
    def requirement(self) -> str:
        return f"{self.distribution}{self.version_specifier}"


@dataclass(frozen=True)
class DependencyInspection:
    identifier: str
    status: str
    environment_path: str
    interpreter_path: str | None = None
    installed_version: str | None = None
    diagnostic: str | None = None


@dataclass(frozen=True)
class InstallationResult:
    identifier: str
    success: bool
    status: str
    environment_path: str
    installed_version: str | None = None
    diagnostic: str | None = None
    duration_ms: float = 0.0
