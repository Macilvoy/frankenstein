"""Read-only layout contract for future Windows SCM provisioning."""
from __future__ import annotations
import os
from dataclasses import dataclass
from pathlib import Path

SERVICE_NAME = "FrankensteinWorker"
SERVICE_ACCOUNT = r"NT SERVICE\FrankensteinWorker"
SERVICE_SID_TYPE = "unrestricted"

def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False

def _reject_symlink_components(path: Path) -> None:
    for part in (path, *path.parents):
        if part.is_symlink():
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

@dataclass(frozen=True, slots=True)
class ProvisioningAclPolicy:
    """Reviewable allow-list for one protected machine-wide directory."""

    path: Path
    principals: tuple[str, ...]
    service_rights: str
    inheritance: str = "protected"
    deny_unlisted_principals: bool = True


@dataclass(frozen=True, slots=True)
class WindowsServiceProvisioningPlan:
    """Side-effect-free ordered plan; deliberately not an installer."""

    layout: WindowsServiceProvisioningLayout
    directories: tuple[Path, ...]
    acl_policies: tuple[ProvisioningAclPolicy, ...]
    service_name: str = SERVICE_NAME
    service_account: str = SERVICE_ACCOUNT
    service_sid_type: str = SERVICE_SID_TYPE
    service_start_type: str = "demand"
    service_password: None = None
    service_installation_enabled: bool = False

    @classmethod
    def from_layout(cls, layout: WindowsServiceProvisioningLayout):
        private = (
            layout.service_data_root,
            layout.config_root,
            layout.project_registry_root,
            layout.runtime_root,
            layout.global_resource_root,
            layout.credential_store_root,
        )
        binaries = (
            layout.service_install_root,
            layout.service_host_root,
            layout.harness_root,
        )
        principals = ("SYSTEM", "BUILTIN\\Administrators", SERVICE_ACCOUNT)
        policies = tuple(
            ProvisioningAclPolicy(path, principals, "full-control")
            for path in private
        ) + tuple(
            ProvisioningAclPolicy(path, principals, "read-execute")
            for path in binaries
        )
        return cls(
            layout=layout,
            directories=private + binaries,
            acl_policies=policies,
        )

    def to_manifest(self) -> dict[str, object]:
        """Serialize intended operations without touching the machine."""
        return {
            "version": 1,
            "service": {
                "name": self.service_name,
                "account": self.service_account,
                "password": None,
                "sid_type": self.service_sid_type,
                "start_type": self.service_start_type,
                "installation_enabled": self.service_installation_enabled,
            },
            "directories": [str(path) for path in self.directories],
            "acl_policies": [
                {
                    "path": str(policy.path),
                    "principals": list(policy.principals),
                    "service_rights": policy.service_rights,
                    "inheritance": policy.inheritance,
                    "deny_unlisted_principals": policy.deny_unlisted_principals,
                }
                for policy in self.acl_policies
            ],
            "execution": {
                "creates_directories": False,
                "changes_acls": False,
                "creates_or_changes_service": False,
                "starts_service": False,
            },
            "blocked_gates": [
                "installable pywin32 service executable and registration contract",
                "Windows ACL apply-and-read-back backend",
                "SCM service SID and recovery configuration backend",
                "transaction journal and verified rollback backend",
                "service-profile data and credential provisioning",
            ],
        }



    def open_transaction_session(
        self, transaction_id: str, *, journal_directory, guard, journal_policy
    ):
        """Open a separately protected journal session for this read-only plan."""
        return WindowsServiceProvisioningTransaction.open_verified(
            self,
            transaction_id,
            journal_directory=journal_directory,
            guard=guard,
            journal_policy=journal_policy,
        )


class WindowsServiceProvisioningTransaction:
    """Plan-bound, verified journal session with read-only operator methods.

    This facade deliberately exposes no resource mutation or journal append
    methods. A future installer must add separately authorized execution
    capabilities rather than treating journal access as mutation authority.
    """

    def __init__(self, plan: WindowsServiceProvisioningPlan, journal) -> None:
        self._plan = plan
        self._journal = journal

    @classmethod
    def open_verified(
        cls,
        plan: WindowsServiceProvisioningPlan,
        transaction_id: str,
        *,
        journal_directory,
        guard,
        journal_policy,
    ) -> "WindowsServiceProvisioningTransaction":
        from integrations.windows_provisioning_journal import (
            WindowsProvisioningJournal,
        )

        if not isinstance(plan, WindowsServiceProvisioningPlan):
            raise ValueError("A reviewed Windows provisioning plan is required.")
        directory = Path(journal_directory).expanduser()
        if not directory.is_absolute():
            raise ValueError("Provisioning journal directory must be absolute.")
        directory = Path(os.path.normpath(str(directory)))
        for managed in plan.directories:
            managed = Path(os.path.normpath(str(managed)))
            if _within(directory, managed) or _within(managed, directory):
                raise ValueError(
                    "Provisioning journal store must be separate from managed resource directories."
                )
        journal = WindowsProvisioningJournal.open_verified_store(
            directory,
            transaction_id,
            guard=guard,
            policy=journal_policy,
        )
        return cls(plan, journal)

    @property
    def transaction_id(self) -> str:
        return self._journal.transaction_id

    def read_events(self) -> tuple[dict, ...]:
        """Return validated journal events without changing transaction state."""
        return self._journal.read()

    def recovery_plan(self, observed_values):
        """Return the journal's non-mutating compare-before-restore assessment."""
        return self._journal.recovery_plan(observed_values)

    def recovery_snapshot(self, observed_values):
        """Return events and assessments from one locked journal snapshot."""
        return self._journal.recovery_snapshot(observed_values)

    def resource_definitions(self):
        """Return resource paths from validated, hash-chained intent records."""
        return self._journal.resource_definitions()

    def close(self) -> None:
        self._journal.close()

    def __enter__(self) -> "WindowsServiceProvisioningTransaction":
        self._journal.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()
