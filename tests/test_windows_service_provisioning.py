from __future__ import annotations
import json
import pytest
from integrations.windows_service_provisioning import SERVICE_ACCOUNT, WindowsServiceProvisioningLayout

def test_layout_separates_machine_data_and_binary_roots(tmp_path):
    data, binaries = tmp_path / "ProgramData", tmp_path / "ProgramFiles"
    layout = WindowsServiceProvisioningLayout.from_machine_roots(data, binaries, user_profile_roots=())
    assert layout.service_data_root == data / "Frankenstein"
    assert layout.service_install_root == binaries / "Frankenstein"
    assert layout.credential_store_root == layout.service_data_root / "credential-store"
    assert layout.harness_root == layout.service_install_root / "harnesses"

def test_layout_rejects_relative_roots(tmp_path):
    with pytest.raises(ValueError, match="absolute"):
        WindowsServiceProvisioningLayout.from_machine_roots("relative", tmp_path / "ProgramFiles", user_profile_roots=())

def test_layout_rejects_nested_machine_roots(tmp_path):
    root = tmp_path / "ProgramData"
    with pytest.raises(ValueError, match="separate"):
        WindowsServiceProvisioningLayout.from_machine_roots(root, root / "Binaries", user_profile_roots=())

def test_layout_rejects_user_profile_roots(tmp_path):
    profile = tmp_path / "Users" / "someone"
    with pytest.raises(ValueError, match="user profile"):
        WindowsServiceProvisioningLayout.from_machine_roots(profile / "AppData", tmp_path / "ProgramFiles", user_profile_roots=(profile,))

def test_layout_rejects_symlinked_root(tmp_path):
    real = tmp_path / "real"; real.mkdir()
    link = tmp_path / "link"
    try: link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError): pytest.skip("Symlink creation unavailable.")
    with pytest.raises(ValueError, match="symbolic links"):
        WindowsServiceProvisioningLayout.from_machine_roots(link, tmp_path / "ProgramFiles", user_profile_roots=())

def test_manifest_is_non_secret_and_side_effect_free(tmp_path):
    layout = WindowsServiceProvisioningLayout.from_machine_roots(tmp_path / "ProgramData", tmp_path / "ProgramFiles", user_profile_roots=())
    manifest = layout.to_manifest()
    assert SERVICE_ACCOUNT == r"NT SERVICE\FrankensteinWorker"
    assert manifest["service"]["account"] == SERVICE_ACCOUNT
    assert manifest["credentials"]["backend"] == "service-identity-windows-credential-manager"
    assert manifest["credentials"]["interactive_user_credentials_migrated"] is False
    assert manifest["credentials"]["secret_values_in_manifest"] is False
    assert manifest["execution"] == {"creates_directories": False, "changes_acls": False, "creates_or_changes_service": False, "starts_service": False}
    rendered = json.dumps(manifest).casefold()
    assert '"password"' not in rendered and '"value"' not in rendered


def test_provisioning_plan_is_ordered_and_side_effect_free(tmp_path):
    from integrations.windows_service_provisioning import WindowsServiceProvisioningPlan

    layout = WindowsServiceProvisioningLayout.from_machine_roots(
        tmp_path / "ProgramData", tmp_path / "ProgramFiles", user_profile_roots=()
    )
    plan = WindowsServiceProvisioningPlan.from_layout(layout)
    manifest = plan.to_manifest()

    assert plan.directories[:6] == (
        layout.service_data_root,
        layout.config_root,
        layout.project_registry_root,
        layout.runtime_root,
        layout.global_resource_root,
        layout.credential_store_root,
    )
    assert len(plan.directories) == len(plan.acl_policies) == 9
    assert all(policy.inheritance == "protected" for policy in plan.acl_policies)
    assert all(policy.deny_unlisted_principals for policy in plan.acl_policies)
    assert all("BUILTIN\\Administrators" in policy.principals for policy in plan.acl_policies)
    assert all(policy.service_rights == "full-control" for policy in plan.acl_policies[:6])
    assert all(policy.service_rights == "read-execute" for policy in plan.acl_policies[6:])
    assert plan.service_account == SERVICE_ACCOUNT
    assert plan.service_password is None
    assert plan.service_installation_enabled is False
    assert manifest["execution"] == {
        "creates_directories": False,
        "changes_acls": False,
        "creates_or_changes_service": False,
        "starts_service": False,
    }
    assert len(manifest["blocked_gates"]) == 5
    assert not layout.service_data_root.exists()
    assert not layout.service_install_root.exists()



def test_provisioning_plan_opens_plan_bound_verified_journal_session(tmp_path):
    from types import SimpleNamespace

    from integrations.windows_service_provisioning import (
        WindowsServiceProvisioningPlan,
    )

    layout = WindowsServiceProvisioningLayout.from_machine_roots(
        tmp_path / "ProgramData", tmp_path / "ProgramFiles", user_profile_roots=()
    )
    plan = WindowsServiceProvisioningPlan.from_layout(layout)
    journal_directory = tmp_path / "dedicated-journal"
    journal_directory.mkdir()
    (journal_directory / "provisioning.lock").write_bytes(b"")
    (journal_directory / "provisioning.jsonl").write_bytes(b"")

    class Lease:
        def __init__(self):
            self.attestation = SimpleNamespace(path=str(journal_directory))
            self.closed = False
            self.opened = set()

        @property
        def file_handles(self):
            return tuple(self.opened)

        def open_file(self, name):
            assert name in {"provisioning.lock", "provisioning.jsonl"}
            self.opened.add(name)

        def open_file_descriptor(self, name, flags):
            assert name in self.opened
            return __import__("os").open(
                journal_directory / name,
                flags | getattr(__import__("os"), "O_BINARY", 0),
            )

        def close(self):
            self.closed = True

    lease = Lease()

    class Guard:
        def open_verified(self, policy):
            assert policy.path == journal_directory
            return lease

    session = plan.open_transaction_session(
        "tx-plan-bound",
        journal_directory=journal_directory,
        guard=Guard(),
        journal_policy=SimpleNamespace(path=journal_directory),
    )
    assert session.transaction_id == "tx-plan-bound"
    assert session.read_events() == ()
    assert session.recovery_plan({}) == ()
    assert not lease.closed
    session.close()
    assert lease.closed
    with pytest.raises(RuntimeError, match="session is closed"):
        session.read_events()


@pytest.mark.parametrize("journal_location", ["inside", "ancestor"])
def test_provisioning_plan_rejects_journal_store_overlapping_managed_roots(
    tmp_path, journal_location
):
    from integrations.windows_service_provisioning import (
        WindowsServiceProvisioningPlan,
    )

    layout = WindowsServiceProvisioningLayout.from_machine_roots(
        tmp_path / "ProgramData", tmp_path / "ProgramFiles", user_profile_roots=()
    )
    plan = WindowsServiceProvisioningPlan.from_layout(layout)
    managed = layout.service_data_root
    journal_directory = (
        managed / "journal"
        if journal_location == "inside"
        else managed.parent
    )

    class Guard:
        def open_verified(self, policy):
            pytest.fail("The guard must not be called for an overlapping journal path.")

    with pytest.raises(ValueError, match="separate from managed"):
        plan.open_transaction_session(
            "tx-overlap",
            journal_directory=journal_directory,
            guard=Guard(),
            journal_policy=object(),
        )


def test_provisioning_transaction_facade_does_not_expose_journal_append(tmp_path):
    from integrations.windows_service_provisioning import (
        WindowsServiceProvisioningPlan,
    )

    layout = WindowsServiceProvisioningLayout.from_machine_roots(
        tmp_path / "ProgramData", tmp_path / "ProgramFiles", user_profile_roots=()
    )
    plan = WindowsServiceProvisioningPlan.from_layout(layout)
    journal_directory = tmp_path / "dedicated-journal"
    journal_directory.mkdir()
    (journal_directory / "provisioning.lock").write_bytes(b"")
    (journal_directory / "provisioning.jsonl").write_bytes(b"")

    class Lease:
        attestation = type("Attestation", (), {"path": str(journal_directory)})()

        @property
        def file_handles(self):
            return ("provisioning.lock", "provisioning.jsonl")

        def open_file_descriptor(self, name, flags):
            import os
            return os.open(
                journal_directory / name,
                flags | getattr(os, "O_BINARY", 0),
            )

        def close(self):
            pass

    class Guard:
        def open_verified(self, policy):
            return Lease()

    session = plan.open_transaction_session(
        "tx-read-only",
        journal_directory=journal_directory,
        guard=Guard(),
        journal_policy=type("Policy", (), {"path": journal_directory})(),
    )
    assert not hasattr(session, "append")
    assert not hasattr(session, "journal")
    session.close()
