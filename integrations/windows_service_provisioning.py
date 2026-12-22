"""Read-only layout contract for future Windows SCM provisioning."""
from __future__ import annotations
import os
from dataclasses import dataclass
from pathlib import Path

SERVICE_NAME = "FrankensteinWorker"
SERVICE_ACCOUNT = r"NT SERVICE\\FrankensteinWorker"
SERVICE_SID_TYPE = "unrestricted"

def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False

def _reject_symlink_components(path: Path) -> None:
    for part in (path, *path.parents):
        if part.exists() and part.is_symlink():
            raise ValueError("Provisioning roots cannot contain symbolic links.")

@dataclass(frozen=True, slots=True)
class WindowsServiceProvisioningLayout:
    program_data_root: Path
    program_files_root: Path
    service_data_root: Path
    service_install_root: Path
    config_root: Path
    project_registry_root: Path
    runtime_root: Path
    global_resource_root: Path
    credential_store_root: Path
    service_host_root: Path
    harness_root: Path

    @classmethod
    def from_machine_roots(cls, program_data_root, program_files_root, *, user_profile_roots=None):
        data = Path(program_data_root).expanduser()
        binaries = Path(program_files_root).expanduser()
        if not data.is_absolute() or not binaries.is_absolute():
            raise ValueError("ProgramData and ProgramFiles roots must be absolute.")
        data, binaries = Path(os.path.normpath(str(data))), Path(os.path.normpath(str(binaries)))
        if data == binaries or _within(data, binaries) or _within(binaries, data):
            raise ValueError("ProgramData and ProgramFiles roots must be separate.")
        profiles = user_profile_roots
        if profiles is None:
            profiles = tuple(v for v in (os.environ.get("USERPROFILE"), os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA")) if v)
        for value in profiles:
            profile = Path(value).expanduser()
            if profile.is_absolute():
                profile = Path(os.path.normpath(str(profile)))
                if _within(data, profile) or _within(binaries, profile):
                    raise ValueError("Machine provisioning roots cannot be inside a user profile.")
        _reject_symlink_components(data)
        _reject_symlink_components(binaries)
        service_data, service_install = data / "Frankenstein", binaries / "Frankenstein"
        return cls(data, binaries, service_data, service_install,
            service_data / "config", service_data / "project-registry",
            service_data / "runtime", service_data / "global-resources",
            service_data / "credential-store", service_install / "service",
            service_install / "harnesses")

    def to_manifest(self) -> dict[str, object]:
        """Return review-only intent. This method performs no filesystem or SCM operation."""
        return {
            "version": 1,
            "service": {"name": SERVICE_NAME, "account": SERVICE_ACCOUNT, "sid_type": SERVICE_SID_TYPE, "start_type": "demand"},
            "paths": {
                "service_data_root": str(self.service_data_root), "config_root": str(self.config_root),
                "project_registry_root": str(self.project_registry_root), "runtime_root": str(self.runtime_root),
                "global_resource_root": str(self.global_resource_root), "credential_store_root": str(self.credential_store_root),
                "service_install_root": str(self.service_install_root), "service_host_root": str(self.service_host_root),
                "harness_root": str(self.harness_root),
            },
            "acl_intent": {
                "private_data": {"principals": ["SYSTEM", "BUILTIN\\Administrators", SERVICE_ACCOUNT], "service_rights": "full-control", "inheritance": "protected"},
                "installed_binaries": {"principals": ["SYSTEM", "BUILTIN\\Administrators", SERVICE_ACCOUNT], "service_rights": "read-execute", "inheritance": "protected"},
                "interactive_user_access": "none-by-default",
                "harness_checkout_access": "separate-explicit-per-project-approval",
            },
            "credentials": {"backend": "service-identity-windows-credential-manager", "interactive_user_credentials_migrated": False, "secret_values_in_manifest": False, "explicit_provisioning_required": True},
            "execution": {"creates_directories": False, "changes_acls": False, "creates_or_changes_service": False, "starts_service": False},
        }
