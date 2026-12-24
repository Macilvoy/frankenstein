from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import venv
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from core.environment.postgresql import WindowsPostgreSQLAdapter
from core.environment.services import (
    ServiceInspection,
    ServiceManager,
    ServiceRegistry,
    create_default_service_registry,
)
from core.environment.models import (
    DependencyInspection,
    DependencySpec,
    InstallationResult,
)
from core.environment.runtime import (
    IntegrationRuntimeAdapter,
    IntegrationRuntimeState,
)
from core.environment.integrations import (
    DEFAULT_INTEGRATION_REGISTRY,
    IntegrationRegistry,
    IntegrationSpec,
    IntegrationStatus,
)


_VERIFY_SCRIPT = r"""
import importlib.metadata
import importlib.util
import json
import sys

distribution, import_name, version_specifier, raw_constraints = sys.argv[1:5]

try:
    version = importlib.metadata.version(distribution)
except importlib.metadata.PackageNotFoundError:
    print(json.dumps({"ok": False, "error": "distribution_not_installed"}))
    raise SystemExit(2)

try:
    available = importlib.util.find_spec(import_name) is not None
except (ImportError, ModuleNotFoundError, ValueError):
    available = False

compatible = True
constraint_errors = []

try:
    from packaging.specifiers import SpecifierSet
    from packaging.version import Version
    from packaging.requirements import Requirement

    if version_specifier:
        compatible = Version(version) in SpecifierSet(version_specifier)

    for raw in json.loads(raw_constraints):
        requirement = Requirement(raw)
        try:
            installed = importlib.metadata.version(requirement.name)
        except importlib.metadata.PackageNotFoundError:
            constraint_errors.append(raw + ": distribution not installed")
            continue
        if requirement.specifier and Version(installed) not in requirement.specifier:
            constraint_errors.append(
                f"{requirement.name}=={installed} violates {requirement.specifier}"
            )
except Exception as exc:
    print(json.dumps({
        "ok": False,
        "version": version,
        "error": "version_check_failed: " + type(exc).__name__,
    }))
    raise SystemExit(4)

ok = available and compatible and not constraint_errors
print(json.dumps({
    "ok": ok,
    "version": version,
    "import_available": available,
    "version_compatible": compatible,
    "constraint_errors": constraint_errors,
}))
raise SystemExit(0 if ok else 3)
"""


@dataclass(frozen=True)
class EnvironmentDiagnosticSnapshot:
    """Read-only, interface-neutral view of managed environment state."""

    dependencies: tuple[DependencyInspection, ...]
    integrations: tuple[IntegrationStatus, ...]
    services: tuple[ServiceInspection, ...]
    closed: bool


class EnvironmentManager:
    """Manages isolated Python dependencies owned by Frankenstein.

    Installation is explicit. Existing environments are reused only when
    their ownership metadata and dependency compatibility are verified.
    """

    MANIFEST_NAME = "frankenstein-environment.json"
    OWNER = "frankenstein"

    def __init__(
        self,
        runtime_root: str | Path | None = None,
        *,
        python_executable: str | None = None,
        registry: IntegrationRegistry | None = None,
        runtime_adapters: Mapping[str, IntegrationRuntimeAdapter] | None = None,
        service_registry: ServiceRegistry | None = None,
        service_adapters: Mapping | None = None,
    ) -> None:
        self.runtime_root = Path(
            runtime_root or self._default_runtime_root()
        ).expanduser().resolve()
        self.python_executable = python_executable or sys.executable
        self.registry = registry or DEFAULT_INTEGRATION_REGISTRY
        self._runtime_adapters = {}
        for identifier, adapter in (runtime_adapters or {}).items():
            spec = self.registry.get(identifier)
            if not callable(getattr(adapter, 'inspect', None)):
                raise TypeError(f'Runtime adapter for {identifier} lacks inspect().')
            if not callable(getattr(adapter, 'activate', None)):
                raise TypeError(f'Runtime adapter for {identifier} lacks activate().')
            if not callable(getattr(adapter, 'deactivate', None)):
                raise TypeError(f'Runtime adapter for {identifier} lacks deactivate().')
            self._runtime_adapters[spec.identifier] = adapter
        resolved_service_adapters = dict(service_adapters or {})
        resolved_service_registry = (
            service_registry
            if service_registry is not None
            else create_default_service_registry()
        )
        if os.name == "nt" and "postgresql" not in resolved_service_adapters:
            try:
                resolved_service_registry.get("postgresql")
            except KeyError:
                pass
            else:
                resolved_service_adapters["postgresql"] = WindowsPostgreSQLAdapter()
        self.services = ServiceManager(
            registry=resolved_service_registry,
            adapters=resolved_service_adapters,
        )
        self._integration_policy_path = (
            self.runtime_root / "integration-policy.json"
        )
        self._integration_policy_lock = threading.RLock()
        self._integration_policy: dict[str, bool] = {}
        self._integration_policy_error: str | None = None
        self._load_integration_policy()
        self._closed = False

    def _load_integration_policy(self) -> None:
        """Load explicit enablement overrides; registry defaults remain authoritative."""
        path = self._integration_policy_path
        if not path.is_file():
            return

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != 1:
                raise ValueError("Unsupported integration policy format.")

            values = data.get("enabled", {})
            if not isinstance(values, dict):
                raise ValueError("Integration policy 'enabled' must be an object.")

            known = {
                item.identifier.casefold()
                for item in self.registry.list_all()
            }
            parsed: dict[str, bool] = {}
            for identifier, enabled in values.items():
                if not isinstance(identifier, str) or not isinstance(enabled, bool):
                    raise ValueError("Invalid integration enablement entry.")
                key = identifier.casefold()
                if key in known:
                    parsed[key] = enabled

            self._integration_policy = parsed
        except (OSError, ValueError, TypeError) as exc:
            self._integration_policy_error = (
                f"Could not load integration policy: {type(exc).__name__}: {exc}"
            )

    def _save_integration_policy(self) -> None:
        """Atomically persist explicit overrides without replacing unrelated files."""
        path = self._integration_policy_path
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "enabled": {
                key: self._integration_policy[key]
                for key in sorted(self._integration_policy)
            },
        }
        raw = (
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        ).encode("utf-8")

        fd, temporary_name = tempfile.mkstemp(
            prefix=".integration-policy-",
            suffix=".tmp",
            dir=path.parent,
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def is_integration_enabled(self, identifier: str) -> bool:
        spec = self.registry.get(identifier)
        with self._integration_policy_lock:
            return self._integration_policy.get(
                spec.identifier.casefold(), spec.default_enabled
            )

    def set_integration_enabled(self, identifier: str, enabled: bool) -> None:
        """Persist an explicit enablement choice for a registered integration."""
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a bool.")

        spec = self.registry.get(identifier)
        key = spec.identifier.casefold()

        with self._integration_policy_lock:
            if self._integration_policy_error is not None:
                raise RuntimeError(
                    "Integration policy is unreadable; repair it before "
                    "changing integration enablement. "
                    + self._integration_policy_error
                )

            previous = self._integration_policy.get(key)
            if enabled == spec.default_enabled:
                self._integration_policy.pop(key, None)
            else:
                self._integration_policy[key] = enabled

            try:
                self._save_integration_policy()
                self._integration_policy_error = None
            except Exception:
                if previous is None:
                    self._integration_policy.pop(key, None)
                else:
                    self._integration_policy[key] = previous
                raise

    def integration_activation_allowed(self, identifier: str) -> bool:
        """Fail closed when policy is damaged or an integration is disabled."""
        spec = self.registry.get(identifier)
        with self._integration_policy_lock:
            if self._integration_policy_error is not None:
                return False
            return self._integration_policy.get(
                spec.identifier.casefold(), spec.default_enabled
            )

    def enable_integration(self, identifier: str) -> None:
        self.set_integration_enabled(identifier, True)

    def disable_integration(self, identifier: str) -> None:
        self.set_integration_enabled(identifier, False)

    @staticmethod
    def _default_runtime_root() -> Path:
        if os.name == "nt":
            base = os.environ.get("LOCALAPPDATA")
            if base:
                return Path(base) / "Frankenstein" / "runtime"
            return Path.home() / "AppData" / "Local" / "Frankenstein" / "runtime"

        base = os.environ.get("XDG_DATA_HOME")
        if base:
            return Path(base) / "frankenstein" / "runtime"
        return Path.home() / ".local" / "share" / "frankenstein" / "runtime"

    def _environment_path(self, spec: DependencySpec) -> Path:
        return self.runtime_root / "python" / spec.identifier

    @staticmethod
    def _interpreter_path(environment: Path) -> Path:
        if os.name == "nt":
            return environment / "Scripts" / "python.exe"
        return environment / "bin" / "python"

    def _manifest_path(self, environment: Path) -> Path:
        return environment / self.MANIFEST_NAME

    def _read_manifest(self, environment: Path) -> dict | None:
        path = self._manifest_path(environment)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _write_manifest(environment: Path, data: dict) -> None:
        path = environment / EnvironmentManager.MANIFEST_NAME
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                prefix="manifest_",
                suffix=".tmp",
                dir=environment,
                delete=False,
            ) as handle:
                temporary = Path(handle.name)
                json.dump(data, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _manifest_matches(
        self, manifest: dict, spec: DependencySpec, environment: Path
    ) -> bool:
        return (
            manifest.get("owner") == self.OWNER
            and manifest.get("dependency_id") == spec.identifier
            and manifest.get("distribution") == spec.distribution
            and manifest.get("import_name") == spec.import_name
            and manifest.get("version_specifier") == spec.version_specifier
            and manifest.get("constraints", []) == list(spec.constraints)
            and Path(manifest.get("environment_path", "")).resolve()
            == environment.resolve()
        )

    def inspect_dependency(
        self, spec: DependencySpec
    ) -> DependencyInspection:
        environment = self._environment_path(spec)
        interpreter = self._interpreter_path(environment)

        if not environment.exists():
            return DependencyInspection(
                spec.identifier, "not_installed", str(environment)
            )

        manifest = self._read_manifest(environment)
        if manifest is None:
            return DependencyInspection(
                spec.identifier,
                "unmanaged",
                str(environment),
                diagnostic=(
                    "Environment has no valid Frankenstein ownership manifest. "
                    "It will not be modified automatically."
                ),
            )

        if not self._manifest_matches(manifest, spec, environment):
            return DependencyInspection(
                spec.identifier,
                "unmanaged",
                str(environment),
                diagnostic="Environment ownership or dependency metadata mismatch.",
            )

        if not interpreter.is_file():
            return DependencyInspection(
                spec.identifier,
                "unhealthy",
                str(environment),
                diagnostic=(
                    "Owned environment is missing its interpreter. "
                    "Explicit repair is required."
                ),
            )

        try:
            result = self._verify(spec, interpreter)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            return DependencyInspection(
                spec.identifier,
                "unhealthy",
                str(environment),
                str(interpreter),
                diagnostic=f"Verification failed: {type(exc).__name__}: {exc}",
            )

        if not result.get("ok"):
            if result.get("error") == "distribution_not_installed":
                status = "incompatible"
                diagnostic = "Distribution is missing from the owned environment."
            elif result.get("version_compatible") is False:
                status = "incompatible"
                diagnostic = (
                    f"Installed version {result.get('version')} does not satisfy "
                    f"{spec.version_specifier!r}."
                )
            else:
                status = "incompatible"
                diagnostic = result.get("error", "Import verification failed.")

            return DependencyInspection(
                spec.identifier,
                status,
                str(environment),
                str(interpreter),
                installed_version=result.get("version"),
                diagnostic=diagnostic,
            )

        return DependencyInspection(
            spec.identifier,
            "ready",
            str(environment),
            str(interpreter),
            installed_version=result.get("version"),
        )

    @staticmethod
    def _verify(spec: DependencySpec, interpreter: Path) -> dict:
        completed = subprocess.run(
            [
                str(interpreter), "-c", _VERIFY_SCRIPT,
                spec.distribution,
                spec.import_name,
                spec.version_specifier,
                json.dumps(list(spec.constraints)),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        try:
            data = json.loads(completed.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise RuntimeError(
                "Dependency verification returned invalid output: "
                + completed.stderr[-2000:]
            )
        return data

    def _resolve_python_executable(
        self, dependency: DependencySpec
    ) -> str:
        """Resolve the interpreter required by the owning integration."""
        owners = [
            item for item in self.registry.list_all()
            if any(dep.identifier == dependency.identifier
                   for dep in item.dependencies)
        ]
        versions = {
            item.python_version for item in owners
            if item.python_version is not None
        }
        if len(versions) > 1:
            raise RuntimeError(
                f"Conflicting Python requirements for {dependency.identifier}: "
                + ", ".join(sorted(versions))
            )

        if not versions:
            return self.python_executable

        version = next(iter(versions))
        candidates = []

        if os.name == "nt":
            launcher = shutil.which("py")
            if launcher:
                candidates.append([launcher, f"-{version}", "-c",
                                   "import sys; print(sys.executable)"])
        else:
            executable = shutil.which(f"python{version}")
            if executable:
                candidates.append([executable, "-c",
                                   "import sys; print(sys.executable)"])

        # The configured interpreter is a fallback only if it matches.
        candidates.append([
            self.python_executable, "-c",
            "import sys; print(sys.executable); "
            "raise SystemExit(0 if "
            "f'{sys.version_info.major}.{sys.version_info.minor}' == "
            + repr(version) + " else 1)"
        ])

        for command in candidates:
            try:
                result = subprocess.run(
                    command, capture_output=True, text=True,
                    timeout=15, check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if result.returncode == 0 and result.stdout.strip():
                resolved = result.stdout.strip().splitlines()[-1]
                check = subprocess.run(
                    [resolved, "-c",
                     "import sys; print(f'{sys.version_info.major}."
                     "{sys.version_info.minor}')"],
                    capture_output=True, text=True,
                    timeout=15, check=False,
                )
                if check.returncode == 0 and check.stdout.strip() == version:
                    return resolved

        raise RuntimeError(
            f"Python {version} is required for {dependency.identifier}, "
            "but no matching interpreter could be resolved."
        )

    def ensure_dependency(
        self,
        spec: DependencySpec,
        *,
        wheelhouse: str | Path | None = None,
        offline: bool = False,
    ) -> InstallationResult:
        """Install into a new managed environment, optionally offline."""
        started = time.perf_counter()
        environment = self._environment_path(spec)
        interpreter = self._interpreter_path(environment)
        created_here = False
        constraints_path = None

        try:
            wheelhouse_path = None
            if offline and wheelhouse is None:
                raise ValueError("Offline installation requires a wheelhouse.")
            if wheelhouse is not None:
                wheelhouse_path = Path(wheelhouse).expanduser().resolve(strict=True)
                if not wheelhouse_path.is_dir():
                    raise ValueError("Wheelhouse must be a directory.")
                if not any(wheelhouse_path.glob("*.whl")):
                    raise ValueError("Wheelhouse contains no wheel files.")

            inspection = self.inspect_dependency(spec)
            if inspection.status == "ready":
                return InstallationResult(
                    spec.identifier, True, "ready", str(environment),
                    installed_version=inspection.installed_version,
                    diagnostic="Existing compatible managed environment reused.",
                    duration_ms=round((time.perf_counter() - started) * 1000, 2),
                )
            if inspection.status != "not_installed":
                raise RuntimeError(
                    f"Refusing automatic installation: {inspection.status}: "
                    f"{inspection.diagnostic or 'manual review required'}"
                )

            self.runtime_root.mkdir(parents=True, exist_ok=True)
            environment.parent.mkdir(parents=True, exist_ok=True)
            if environment.exists():
                raise RuntimeError(
                    "Environment path appeared during installation; refusing to modify it."
                )

            selected_python = self._resolve_python_executable(spec)
            subprocess.run(
                [selected_python, "--version"],
                capture_output=True, text=True, timeout=15, check=True,
            )
            subprocess.run(
                [selected_python, "-m", "venv", str(environment)],
                capture_output=True, text=True, timeout=300, check=True,
            )
            created_here = True
            if not interpreter.is_file():
                raise RuntimeError("Virtual environment creation failed.")

            if spec.constraints:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", suffix=".txt",
                    prefix="frankenstein-constraints-",
                    dir=str(self.runtime_root), delete=False,
                    newline="\n",
                ) as handle:
                    handle.write("\n".join(spec.constraints) + "\n")
                    constraints_path = Path(handle.name)

            command = [
                str(interpreter), "-m", "pip", "install",
                "--disable-pip-version-check", "--no-input",
            ]
            if constraints_path is not None:
                command.extend(["--constraint", str(constraints_path)])

            if offline:
                command.extend(["--no-index", "--find-links", str(wheelhouse_path)])
                source = f"offline-wheelhouse:{wheelhouse_path}"
            else:
                command.extend(["--index-url", "https://pypi.org/simple"])
                if wheelhouse_path is not None:
                    command.extend(["--find-links", str(wheelhouse_path)])
                source = "https://pypi.org/simple"

            command.append(spec.requirement)
            completed = subprocess.run(
                command, capture_output=True, text=True,
                timeout=spec.install_timeout_seconds, check=False,
                cwd=str(self.runtime_root),
            )
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout)[-4000:]
                raise RuntimeError(
                    f"pip installation failed ({completed.returncode}): {detail}"
                )

            verified = self._verify(spec, interpreter)
            if not verified.get("ok"):
                raise RuntimeError("Installation verification failed: " + str(verified))

            checked = subprocess.run(
                [str(interpreter), "-m", "pip", "check"],
                capture_output=True, text=True, timeout=60, check=False,
            )
            if checked.returncode != 0:
                raise RuntimeError(
                    "Dependency consistency check failed: "
                    + (checked.stdout + checked.stderr)[-3000:]
                )

            now = datetime.now(timezone.utc).isoformat()
            self._write_manifest(
                environment,
                {
                    "schema_version": 1,
                    "owner": self.OWNER,
                    "dependency_id": spec.identifier,
                    "distribution": spec.distribution,
                    "import_name": spec.import_name,
                    "version_specifier": spec.version_specifier,
                    "constraints": list(spec.constraints),
                    "installed_version": verified.get("version"),
                    "environment_path": str(environment.resolve()),
                    "source": source,
                    "created_at": now,
                    "updated_at": now,
                    "status": "ready",
                },
            )

            final_check = self.inspect_dependency(spec)
            if final_check.status != "ready":
                raise RuntimeError(
                    "Post-install verification failed: "
                    + str(final_check.diagnostic)
                )

            return InstallationResult(
                spec.identifier, True, "ready", str(environment),
                installed_version=verified.get("version"),
                diagnostic="Installed and recorded in ownership manifest.",
                duration_ms=round((time.perf_counter() - started) * 1000, 2),
            )

        except Exception as exc:
            if created_here:
                shutil.rmtree(environment, ignore_errors=True)
            return InstallationResult(
                spec.identifier, False, "failed", str(environment),
                diagnostic=f"{type(exc).__name__}: {exc}",
                duration_ms=round((time.perf_counter() - started) * 1000, 2),
            )
        finally:
            if constraints_path is not None:
                constraints_path.unlink(missing_ok=True)

    def get_runtime_adapter(self, identifier: str):
        """Return the registered adapter without activating it."""
        spec = self.registry.get(identifier)
        return self._runtime_adapters.get(spec.identifier)

    def _inspect_runtime(
        self,
        identifier: str,
    ) -> tuple[bool | None, bool | None, str | None]:
        """Inspect an integration runtime without starting it."""
        adapter = self._runtime_adapters.get(identifier)
        if adapter is None:
            return None, None, None
        try:
            state = adapter.inspect()
            if not isinstance(state, IntegrationRuntimeState):
                raise TypeError("Adapter inspect() must return IntegrationRuntimeState.")
            return state.active, state.healthy, state.diagnostic or None
        except Exception as exc:
            return (
                None,
                False,
                f"Runtime inspection failed: {type(exc).__name__}.",
            )

    def activate_integration(self, identifier: str) -> IntegrationStatus:
        """Explicitly activate an installed, enabled integration."""
        if self._closed:
            raise RuntimeError("EnvironmentManager is closed.")
        spec = self.registry.get(identifier)
        if not self.integration_activation_allowed(spec.identifier):
            raise PermissionError(
                f"Integration activation is disabled or policy is invalid: {identifier}"
            )

        status = self.inspect_integration(spec.identifier)
        if status.installed is not True:
            raise RuntimeError(
                f"Integration is not confirmed installed: {identifier}"
            )

        adapter = self._runtime_adapters.get(spec.identifier)
        if adapter is None:
            raise RuntimeError(
                f"No runtime adapter is registered for {identifier}."
            )

        adapter.activate()
        return self.inspect_integration(spec.identifier)

    def deactivate_integration(self, identifier: str) -> IntegrationStatus:
        """Explicitly stop an integration through its runtime adapter."""
        spec = self.registry.get(identifier)
        adapter = self._runtime_adapters.get(spec.identifier)
        if adapter is None:
            raise RuntimeError(
                f"No runtime adapter is registered for {identifier}."
            )
        adapter.deactivate()
        return self.inspect_integration(spec.identifier)

    def list_integrations(self) -> tuple[IntegrationSpec, ...]:
        return self.registry.list_all()

    def get_integration(self, identifier: str) -> IntegrationSpec:
        return self.registry.get(identifier)

    def inspect_integration(self, identifier: str) -> IntegrationStatus:
        """Report registration, installation, configured enablement and health."""
        spec = self.registry.get(identifier)
        enabled = self.integration_activation_allowed(spec.identifier)
        policy_diagnostic = self._integration_policy_error or ""
        active, runtime_healthy, runtime_diagnostic = self._inspect_runtime(spec.identifier)

        if not spec.dependencies:
            diagnostic = (
                "Installation and runtime health require an "
                "integration-specific installer and health check."
            )
            if policy_diagnostic:
                diagnostic = f"{policy_diagnostic}; {diagnostic}"
            if runtime_diagnostic:
                diagnostic = f"{diagnostic}; {runtime_diagnostic}"

            return IntegrationStatus(
                identifier=spec.identifier,
                registered=True,
                installed=None,
                enabled=enabled,
                enabled_by_default=spec.default_enabled,
                active=active,
                healthy=runtime_healthy,
                diagnostic=diagnostic,
            )

        inspections = tuple(
            self.inspect_dependency(dependency)
            for dependency in spec.dependencies
        )
        installed = all(item.status == "ready" for item in inspections)
        statuses = {item.status for item in inspections}
        healthy = (
            False if statuses & {"unhealthy", "incompatible", "unmanaged"}
            else True if statuses == {"ready"}
            else None
        )
        diagnostics = [
            f"{item.identifier}: {item.status}"
            + (f" ({item.diagnostic})" if item.diagnostic else "")
            for item in inspections
            if item.status != "ready"
        ]
        if runtime_healthy is False:
            healthy = False
        elif runtime_healthy is True and healthy is True:
            healthy = True
        elif runtime_healthy is not None and healthy is not False:
            healthy = None
        if policy_diagnostic:
            diagnostics.insert(0, policy_diagnostic)
        if runtime_diagnostic:
            diagnostics.append(runtime_diagnostic)

        return IntegrationStatus(
            identifier=spec.identifier,
            registered=True,
            installed=installed,
            enabled=enabled,
            enabled_by_default=spec.default_enabled,
            active=active,
            healthy=healthy,
            diagnostic="; ".join(diagnostics),
        )

    def diagnose_environment(self) -> EnvironmentDiagnosticSnapshot:
        """Collect dependency, integration, and service state without mutation."""
        dependencies = []
        for spec in self.registry.dependencies_for():
            try:
                dependencies.append(self.inspect_dependency(spec))
            except Exception as exc:
                dependencies.append(DependencyInspection(
                    identifier=spec.identifier,
                    status="unhealthy",
                    environment_path="",
                    diagnostic=f"Dependency inspection failed: {type(exc).__name__}.",
                ))
        integrations = []
        for spec in self.registry.list_all():
            try:
                integrations.append(self.inspect_integration(spec.identifier))
            except Exception as exc:
                integrations.append(IntegrationStatus(
                    identifier=spec.identifier,
                    registered=True,
                    enabled=False,
                    enabled_by_default=spec.default_enabled,
                    healthy=False,
                    diagnostic=f"Integration inspection failed: {type(exc).__name__}.",
                ))
        return EnvironmentDiagnosticSnapshot(
            dependencies=tuple(dependencies),
            integrations=tuple(integrations),
            services=self.services.diagnose_services(),
            closed=self._closed,
        )

    def diagnose_integrations(self) -> tuple[IntegrationStatus, ...]:
        """Return status for every registered integration."""
        return tuple(
            self.inspect_integration(spec.identifier)
            for spec in self.list_integrations()
        )

    def plan_installation(self, identifiers=None) -> tuple[dict, ...]:
        """Return a dry-run plan; never installs or modifies anything."""
        selected = (
            self.registry.default_install_candidates()
            if identifiers is None
            else tuple(self.registry.get(item) for item in identifiers)
        )

        plan = []
        for integration in selected:
            if not integration.dependencies:
                plan.append({
                    "integration": integration.identifier,
                    "integration_type": integration.integration_type,
                    "action": "requires_integration_installer",
                    "dependencies": (),
                    "optional": integration.optional,
                    "diagnostic": integration.install_notes,
                })
                continue

            dependency_plans = []
            for dependency in integration.dependencies:
                inspection = self.inspect_dependency(dependency)
                if inspection.status == "ready":
                    action = "reuse"
                elif inspection.status == "not_installed":
                    action = "create_isolated_environment_and_install"
                else:
                    action = "requires_repair_or_review"

                dependency_plans.append({
                    "identifier": dependency.identifier,
                    "requirement": dependency.requirement,
                    "status": inspection.status,
                    "action": action,
                    "environment_path": inspection.environment_path,
                    "diagnostic": inspection.diagnostic,
                })

            plan.append({
                "integration": integration.identifier,
                "integration_type": integration.integration_type,
                "action": "inspect_dependencies",
                "dependencies": tuple(dependency_plans),
                "optional": integration.optional,
                "diagnostic": integration.install_notes,
            })

        return tuple(plan)

    def ensure_integrations(
        self,
        identifiers=None,
        *,
        wheelhouse: str | Path | None = None,
        offline: bool = False,
    ) -> tuple[dict, ...]:
        """Install selected integrations, continuing after individual failures.

        With no identifiers, install all integrations marked default_install.
        Installation never changes activation policy.
        """
        selected = (
            tuple(
                spec.identifier
                for spec in self.registry.list_all()
                if spec.default_install
            )
            if identifiers is None
            else tuple(identifiers)
        )

        if len(selected) != len(set(item.casefold() for item in selected)):
            raise ValueError("Integration identifiers must not contain duplicates.")

        return tuple(
            self.ensure_integration(
                identifier,
                wheelhouse=wheelhouse,
                offline=offline,
            )
            for identifier in selected
        )

    def ensure_integration(
        self,
        identifier: str,
        *,
        wheelhouse: str | Path | None = None,
        offline: bool = False,
    ) -> dict:
        """Install or reuse declared dependencies without enabling activation."""
        spec = self.registry.get(identifier)

        if not spec.dependencies:
            return {
                "integration": spec.identifier,
                "success": False,
                "status": "requires_integration_installer",
                "enabled": self.integration_activation_allowed(spec.identifier),
                "dependencies": (),
                "diagnostic": (
                    spec.install_notes
                    or "This integration requires a dedicated installer."
                ),
            }

        results = []
        for dependency in spec.dependencies:
            result = self.ensure_dependency(
                dependency,
                wheelhouse=wheelhouse,
                offline=offline,
            )
            results.append(result)

        success = all(result.success for result in results)
        if success:
            status = "ready"
        elif any(result.success for result in results):
            status = "partial_failure"
        else:
            status = "failed"

        diagnostics = [
            f"{result.identifier}: {result.status}"
            + (f" ({result.diagnostic})" if result.diagnostic else "")
            for result in results
            if not result.success
        ]

        return {
            "integration": spec.identifier,
            "success": success,
            "status": status,
            "enabled": self.integration_activation_allowed(spec.identifier),
            "dependencies": tuple(results),
            "diagnostic": "; ".join(diagnostics),
        }



    def get_runtime_adapter(self, identifier: str) -> IntegrationRuntimeAdapter | None:
        """Return a registered adapter without activating it."""
        spec = self.registry.get(identifier)
        return self._runtime_adapters.get(spec.identifier)

    def close(self) -> None:
        """Deactivate every registered runtime, attempting all adapters."""
        if self._closed:
            return

        self._closed = True
        failures = []
        for identifier, adapter in tuple(self._runtime_adapters.items()):
            try:
                adapter.deactivate()
            except Exception as exc:
                failures.append(
                    f"{identifier}: {type(exc).__name__}: {exc}"
                )

        if failures:
            raise RuntimeError(
                "One or more integration runtimes failed to stop: "
                + "; ".join(failures)
            )

    def __enter__(self):
        if self._closed:
            raise RuntimeError("EnvironmentManager is closed.")
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        self.close()
        return False
