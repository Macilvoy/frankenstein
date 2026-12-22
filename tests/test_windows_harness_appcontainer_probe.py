from __future__ import annotations

import ctypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from windows_harness_appcontainer_probe import _build_environment_block


def _raw_block(block: object) -> bytes:
    return ctypes.string_at(ctypes.addressof(block), ctypes.sizeof(block))


def test_environment_block_preserves_all_entries_and_double_nul_terminator():
    block, keys = _build_environment_block(r"C:\Windows\System32")
    assert block._type_ is ctypes.c_wchar
    assert ctypes.sizeof(ctypes.c_wchar) == 2
    raw = _raw_block(block)
    text = raw.decode("utf-16-le")

    assert keys == ["PATH", "SYSTEMROOT", "WINDIR"]
    assert text == (
        r"PATH=C:\Windows\System32"
        "\0SYSTEMROOT=C:\\Windows"
        "\0WINDIR=C:\\Windows"
        "\0\0"
    )
    assert raw.endswith(b"\0\0\0\0")


def test_environment_block_supports_empty_explicit_environment():
    block, keys = _build_environment_block(r"C:\Windows\System32", ())
    raw = _raw_block(block)

    assert keys == []
    assert raw == b"\0\0\0\0"


def test_environment_block_supports_single_systemroot_entry():
    block, keys = _build_environment_block(
        r"C:\Windows\System32", ("SYSTEMROOT",),
    )
    raw = _raw_block(block)
    text = raw.decode("utf-16-le")

    assert keys == ["SYSTEMROOT"]
    assert text == "SYSTEMROOT=C:\\Windows\0\0"
    assert raw.endswith(b"\0\0\0\0")
