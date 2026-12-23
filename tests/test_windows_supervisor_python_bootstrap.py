from pathlib import Path
from types import SimpleNamespace

import pytest

from integrations import windows_supervisor_python_bootstrap as bootstrap


def test_bootstrap_processes_venv_site_configuration_before_entrypoint_import(
    tmp_path, monkeypatch,
):
    site_packages = tmp_path / "Lib" / "site-packages"
    site_packages.mkdir(parents=True)
    events = []
    monkeypatch.setattr(
        bootstrap.site, "addsitedir",
        lambda value: events.append(("site", value)),
    )
    entrypoint = SimpleNamespace(
        main=lambda argv: events.append(("entrypoint", argv)) or 0,
    )
    monkeypatch.setitem(
        __import__("sys").modules,
        "integrations.windows_supervisor_entrypoint",
        entrypoint,
    )

    result = bootstrap.main([
        str(site_packages), "--deployment-config", "deployment.json",
    ])

    assert result == 0
    assert events == [
        ("site", str(site_packages)),
        ("entrypoint", ["--deployment-config", "deployment.json"]),
    ]


def test_bootstrap_rejects_missing_or_relative_site_packages(tmp_path):
    with pytest.raises(bootstrap.WindowsSupervisorPythonBootstrapError):
        bootstrap.main([])
    with pytest.raises(bootstrap.WindowsSupervisorPythonBootstrapError):
        bootstrap.main(["relative-site-packages"])
    with pytest.raises(bootstrap.WindowsSupervisorPythonBootstrapError):
        bootstrap.main([str(tmp_path / "missing")])
