"""Initialize the installed virtual-environment site configuration in a base Python child.

Windows venv python.exe is a redirector, so detached supervisors use the
corresponding base interpreter. PYTHONPATH alone does not process .pth files;
site.addsitedir() reproduces the venv site initialization, including pywin32's
bootstrap path setup, before importing the security-sensitive entrypoint.
"""
from __future__ import annotations

import site
import sys
from pathlib import Path
from typing import Sequence


class WindowsSupervisorPythonBootstrapError(RuntimeError):
    """The detached supervisor could not initialize its Python environment."""


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments:
        raise WindowsSupervisorPythonBootstrapError(
            "The virtual-environment site-packages path is required."
        )
    site_packages = Path(arguments.pop(0))
    if not site_packages.is_absolute() or not site_packages.is_dir():
        raise WindowsSupervisorPythonBootstrapError(
            "The virtual-environment site-packages directory is unavailable."
        )
    site.addsitedir(str(site_packages))
    from integrations.windows_supervisor_entrypoint import main as entrypoint_main
    return entrypoint_main(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
