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
