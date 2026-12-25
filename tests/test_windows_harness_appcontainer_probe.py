from __future__ import annotations

import ctypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from windows_harness_appcontainer_probe import _build_environment_block


def _raw_block(block: object) -> bytes:
    return ctypes.string_at(ctypes.addressof(block), ctypes.sizeof(block))


def test_environment_block_includes_appcontainer_profile_paths():
    block, keys = _build_environment_block(
        r"C:\Windows\System32",
        r"C:\Users\Tester\AppData\Local\Packages\Probe\AC",
    )
    raw = _raw_block(block)
    text = raw.decode("utf-16-le")

    assert block._type_ is ctypes.c_wchar
    assert ctypes.sizeof(ctypes.c_wchar) == 2
    assert keys == [
        "LOCALAPPDATA", "PATH", "SYSTEMROOT", "TEMP", "TMP", "WINDIR",
    ]
    assert text == (
        r"LOCALAPPDATA=C:\Users\Tester\AppData\Local\Packages\Probe\AC"
        "\0PATH=C:\\Windows\\System32"
        "\0SYSTEMROOT=C:\\Windows"
        "\0TEMP=C:\\Users\\Tester\\AppData\\Local\\Packages\\Probe\\AC\\Temp"
        "\0TMP=C:\\Users\\Tester\\AppData\\Local\\Packages\\Probe\\AC\\Temp"
        "\0WINDIR=C:\\Windows"
        "\0\0"
    )
    assert raw.endswith(b"\0\0\0\0")


def test_environment_block_supports_empty_explicit_environment():
    block, keys = _build_environment_block(
        r"C:\Windows\System32",
        r"C:\Users\Tester\AppData\Local\Packages\Probe\AC",
        (),
    )
    raw = _raw_block(block)

    assert keys == []
    assert raw == b"\0\0\0\0"


def test_environment_block_supports_single_systemroot_entry():
    block, keys = _build_environment_block(
        r"C:\Windows\System32",
        r"C:\Users\Tester\AppData\Local\Packages\Probe\AC",
        ("SYSTEMROOT",),
    )
    raw = _raw_block(block)
    text = raw.decode("utf-16-le")

    assert keys == ["SYSTEMROOT"]
    assert text == "SYSTEMROOT=C:\\Windows\0\0"
    assert raw.endswith(b"\0\0\0\0")
