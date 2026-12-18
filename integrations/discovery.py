"""Read-only, bounded discovery of installed harness applications."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .contracts import (
    AvailabilityStatus,
    CapabilityEvidence,
    EvidenceStatus,
    HarnessDescriptor,
    HarnessInspection,
)
from .registry import DEFAULT_HARNESS_REGISTRY, HarnessRegistry


@dataclass(frozen=True, slots=True)
class DiscoverySpec:
    identifier: str
    executable_names: tuple[str, ...] = ()
    version_arguments: tuple[str, ...] = ("--version",)
    configuration_paths: tuple[str, ...] = ()
    application_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.identifier.strip():
            raise ValueError("Discovery identifier is required")
        if any(not item.strip() for item in self.executable_names):
            raise ValueError("Executable names cannot be empty")
        if not self.version_arguments:
            raise ValueError("Version arguments cannot be empty")


@dataclass(frozen=True, slots=True)
class DiscoveryResult:
    identifier: str
    inspection: HarnessInspection
    executable_path: str | None
    version_output: str | None
    configuration_detected: bool
    application_detected: bool
    diagnostics: tuple[str, ...] = ()


def _home() -> Path:
    return Path.home()


def _windows_appdata() -> Path:
    return Path(os.environ.get("APPDATA", _home() / "AppData" / "Roaming"))


def _windows_local() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", _home() / "AppData" / "Local"))


def default_discovery_specs() -> tuple[DiscoverySpec, ...]:
    home = _home()
    roaming = _windows_appdata()
    local = _windows_local()

    return (
        DiscoverySpec(
            "codex",
            ("codex",),
            configuration_paths=(
                str(home / ".codex"),
                str(roaming / "codex"),
            ),
        ),
        DiscoverySpec(
            "claude-code",
            ("claude",),
            configuration_paths=(
                str(home / ".claude"),
                str(roaming / "Claude"),
            ),
        ),
        DiscoverySpec(
            "pi",
            ("pi",),
            configuration_paths=(
                str(home / ".pi"),
                str(home / ".config" / "pi"),
            ),
        ),
        DiscoverySpec(
            "antigravity",
            ("agy", "antigravity"),
            configuration_paths=(
                str(home / ".antigravity"),
                str(roaming / "Antigravity"),
            ),
            application_paths=(
                str(local / "Programs" / "Antigravity"),
                str(local / "Antigravity"),
            ),
        ),
        DiscoverySpec(
            "chatgpt",
            (),
            configuration_paths=(
                str(roaming / "ChatGPT"),
                str(local / "ChatGPT"),
            ),
            application_paths=(
                str(local / "Programs" / "ChatGPT"),
                "/Applications/ChatGPT.app",
            ),
        ),
        DiscoverySpec(
            "hermes",
            ("hermes",),
            version_arguments=("--version",),
            configuration_paths=(
                str(home / ".hermes"),
                str(home / ".config" / "hermes"),
            ),
        ),
        DiscoverySpec(
            "omp",
            ("omp",),
            configuration_paths=(
                str(home / ".omp"),
                str(home / ".config" / "omp"),
            ),
        ),
        DiscoverySpec(
            "mistral-vibe",
            ("vibe",),
            configuration_paths=(
                str(home / ".vibe"),
                str(home / ".config" / "vibe"),
            ),
        ),
    )


class HarnessDiscovery:
    """Discover harness installations without reading credential-bearing files."""

    def __init__(
        self,
        *,
        registry: HarnessRegistry | None = None,
        specs: Sequence[DiscoverySpec] | None = None,
        version_timeout_seconds: float = 8.0,
        max_output_chars: int = 512,
    ) -> None:
        if version_timeout_seconds <= 0:
            raise ValueError("version timeout must be positive")
        if max_output_chars < 32:
            raise ValueError("max output length must be at least 32")
        self.registry = registry or DEFAULT_HARNESS_REGISTRY
        self.specs = tuple(specs or default_discovery_specs())
        self.version_timeout_seconds = version_timeout_seconds
        self.max_output_chars = max_output_chars

        identifiers = [item.identifier.casefold() for item in self.specs]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("Duplicate discovery specification")

        for spec in self.specs:
            self.registry.get_spec(spec.identifier)

    @staticmethod
    def _existing_directory(paths: Sequence[str]) -> str | None:
        for value in paths:
            try:
                path = Path(value).expanduser()
                if path.is_dir():
                    return str(path)
            except (OSError, ValueError):
                continue
        return None

    @staticmethod
    def _existing_application(paths: Sequence[str]) -> str | None:
        for value in paths:
            try:
                path = Path(value).expanduser()
                if path.exists():
                    return str(path)
            except (OSError, ValueError):
                continue
        return None

    def _version(self, executable: str, arguments: Sequence[str]) -> tuple[str | None, str]:
        try:
            completed = subprocess.run(
                [executable, *arguments],
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.version_timeout_seconds,
                check=False,
                close_fds=True,
            )
        except subprocess.TimeoutExpired:
            return None, "version_check_timeout"
        except OSError as exc:
            return None, f"version_check_error:{type(exc).__name__}"

        output = (completed.stdout or "").strip()
        output = output[:self.max_output_chars]
        if completed.returncode != 0:
            return output or None, f"version_check_exit:{completed.returncode}"
        return output or None, "version_check_succeeded"

    def inspect_one(self, spec: DiscoverySpec) -> DiscoveryResult:
        diagnostics: list[str] = []
        executable_path = None

        for name in spec.executable_names:
            executable_path = shutil.which(name)
            if executable_path:
                break

        config_path = self._existing_directory(spec.configuration_paths)
        application_path = self._existing_application(spec.application_paths)

        version_output = None
        version_state = "not_checked"

        if executable_path:
            version_output, version_state = self._version(
                executable_path, spec.version_arguments
            )
            diagnostics.append(version_state)

        if config_path:
            diagnostics.append("configuration_directory_detected")
        if application_path:
            diagnostics.append("application_path_detected")

        installed = bool(executable_path or application_path)
        configured = bool(config_path)

        if version_state == "version_check_succeeded":
            availability = AvailabilityStatus.AVAILABLE
        elif installed:
            availability = AvailabilityStatus.UNKNOWN
        else:
            availability = AvailabilityStatus.UNAVAILABLE

        evidence = []
        if installed:
            evidence.append(CapabilityEvidence(
                "installation",
                EvidenceStatus.DETECTED,
                source="executable_lookup_or_known_application_path",
            ))
        if configured:
            evidence.append(CapabilityEvidence(
                "configuration_presence",
                EvidenceStatus.CONFIGURED,
                source="known_configuration_directory",
            ))
        if version_state == "version_check_succeeded":
            evidence.append(CapabilityEvidence(
                "version_command",
                EvidenceStatus.DETECTED,
                source="bounded_version_command",
            ))

        descriptor = HarnessDescriptor(
            identifier=spec.identifier,
            display_name=self.registry.get_spec(spec.identifier).display_name,
            version=version_output,
            executable=executable_path,
            installation_detected=installed,
            configuration_detected=configured,
            availability=availability,
            capabilities=tuple(evidence),
            diagnostic=";".join(diagnostics),
        )
        inspection = HarnessInspection(
            descriptor=descriptor,
            availability=availability,
        )
        return DiscoveryResult(
            identifier=spec.identifier,
            inspection=inspection,
            executable_path=executable_path,
            version_output=version_output,
            configuration_detected=configured,
            application_detected=bool(application_path),
            diagnostics=tuple(diagnostics),
        )

    def discover(self) -> tuple[DiscoveryResult, ...]:
        return tuple(self.inspect_one(spec) for spec in self.specs)

    def discover_one(self, identifier: str) -> DiscoveryResult:
        for spec in self.specs:
            if spec.identifier.casefold() == identifier.casefold():
                return self.inspect_one(spec)
        self.registry.get_spec(identifier)
        raise KeyError(f"No discovery specification for {identifier}")
