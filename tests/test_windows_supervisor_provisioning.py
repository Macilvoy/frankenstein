from __future__ import annotations

from pathlib import Path


def test_supervisor_provisioning_module_compiles_and_is_create_once():
    source = Path("integrations/windows_supervisor_provisioning.py").read_text(encoding="utf-8")
    compile(source, "integrations/windows_supervisor_provisioning.py", "exec")
    assert "open_directory_anchored(base, adapter)" in source
    assert "WindowsSupervisionRootProvisioner(adapter).create(" in source
    assert "WindowsSupervisionRootAttestationStore(" in source
    assert "load_trusted_deployment_config(" in source
    assert "except BaseException:" in source
    assert "Never repair or adopt" not in source  # The operation is create-only, not a repair path.


def test_supervisor_provisioning_is_explicit_worker_cli_action():
    source = Path("core/cli.py").read_text(encoding="utf-8")
    assert '"provision-supervisor"' in source
    assert "provision_current_user_supervisor_deployment(root_id=args.root_id)" in source
    assert "Use these exact arguments for worker install and worker run:" in source
