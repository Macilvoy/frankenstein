from __future__ import annotations

"""Read-only static inspection of the installed Hermes Windows launcher.

Run from the repository root:
    .\.venv\Scripts\python.exe scripts\windows_hermes_launcher_inspect.py

This script does not launch Hermes, change ACLs, create profiles, or write files.
It fingerprints the launcher and interpreter, parses basic PE metadata, extracts
the embedded shebang, and inspects the Python entry-point text.
"""

import hashlib
import json
import os
import re
import struct
import sys
from pathlib import Path
from typing import Any


def _file_metadata(path: Path) -> dict[str, Any]:
    info = path.stat()
    data = path.read_bytes()
    return {
        "path": str(path),
        "exists": True,
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "sha256": hashlib.sha256(data).hexdigest(),
        "file_attributes": getattr(info, "st_file_attributes", None),
        "first_16_bytes_hex": data[:16].hex(),
    }


def _pe_metadata(data: bytes) -> dict[str, Any]:
    if len(data) < 64 or data[:2] != b"MZ":
        return {"is_pe": False, "reason": "Missing DOS MZ signature"}
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 24 > len(data) or data[pe_offset:pe_offset + 4] != b"PE\0\0":
        return {"is_pe": False, "reason": "Missing or truncated PE header"}
    machine, section_count, timestamp, _, _, optional_size, characteristics = (
        struct.unpack_from("<HHIIIHH", data, pe_offset + 4)
    )
    optional_offset = pe_offset + 24
    optional_magic = (
        struct.unpack_from("<H", data, optional_offset)[0]
        if optional_size >= 2 and optional_offset + 2 <= len(data)
        else None
    )
    subsystem = (
        struct.unpack_from("<H", data, optional_offset + 68)[0]
        if optional_size >= 70 and optional_offset + 70 <= len(data)
        else None
    )
    section_offset = optional_offset + optional_size
    sections = []
    for index in range(section_count):
        offset = section_offset + index * 40
        if offset + 40 > len(data):
            break
        name = data[offset:offset + 8].split(b"\0", 1)[0].decode(
            "ascii", errors="replace"
        )
        virtual_size, virtual_address, raw_size, raw_offset = struct.unpack_from(
            "<IIII", data, offset + 8
        )
        sections.append({
            "name": name,
            "virtual_size": virtual_size,
            "virtual_address": virtual_address,
            "raw_size": raw_size,
            "raw_offset": raw_offset,
        })
    machine_names = {
        0x014C: "x86",
        0x8664: "x64",
        0xAA64: "ARM64",
    }
    return {
        "is_pe": True,
        "pe_offset": pe_offset,
        "machine": machine,
        "machine_name": machine_names.get(machine, "unknown"),
        "section_count": section_count,
        "timestamp": timestamp,
        "optional_header_magic": optional_magic,
        "optional_header_kind": {
            0x10B: "PE32",
            0x20B: "PE32+",
        }.get(optional_magic, "unknown"),
        "subsystem": subsystem,
        "characteristics": characteristics,
        "sections": sections,
    }


def _embedded_interpreter_references(data: bytes) -> list[str]:
    candidates: set[str] = set()
    for match in re.finditer(rb"#!([^\r\n\x00]{1,1024})", data):
        candidates.add(match.group(1).decode("utf-8", errors="replace").strip())
    for match in re.finditer(
        rb"(?i)(?:[A-Z]:\\|\\\\)[ -~]{1,500}?python(?:w)?\.exe(?:[ -~]{0,80})",
        data,
    ):
        candidates.add(match.group(0).decode("ascii", errors="replace").strip())
    return sorted(candidates)


def inspect() -> dict[str, Any]:
    if os.name != "nt":
        raise RuntimeError("This diagnostic is supported only on Windows")
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise RuntimeError("LOCALAPPDATA is unavailable")

    root = Path(local_app_data) / "hermes"
    launcher = root / "bin" / "hermes.exe"
    agent_root = root / "hermes-agent"
    entrypoint = agent_root / "hermes"

    launcher_data = launcher.read_bytes()
    entrypoint_data = entrypoint.read_bytes()
    launcher_text = entrypoint_data.decode("utf-8-sig", errors="replace")
    shebang = next(
        (line for line in launcher_text.splitlines() if line.startswith("#!")),
        None,
    )
    first_lines = launcher_text.splitlines()[:40]

    path_chain = [
        root,
        root / "bin",
        agent_root,
        entrypoint,
    ]
    runtime_references = _embedded_interpreter_references(launcher_data)
    runtime_paths = []
    for reference in runtime_references:
        candidate = reference.split(" -", 1)[0].strip().strip('"')
        if re.match(r"^[A-Za-z]:\\", candidate):
            runtime_paths.append(Path(candidate))
    for candidate in runtime_paths:
        path_chain.extend([candidate.parent, candidate])

    unique_paths = []
    seen: set[str] = set()
    for path in path_chain:
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            try:
                info = path.stat()
                unique_paths.append({
                    "path": str(path),
                    "exists": True,
                    "is_directory": path.is_dir(),
                    "size": info.st_size,
                    "file_attributes": getattr(info, "st_file_attributes", None),
                })
            except OSError as exc:
                unique_paths.append({
                    "path": str(path),
                    "exists": False,
                    "error": f"{type(exc).__name__}: {exc}",
                })

    files = {
        "launcher": _file_metadata(launcher),
        "entrypoint": _file_metadata(entrypoint),
    }
    for candidate in runtime_paths:
        if candidate.is_file():
            files["embedded_interpreter"] = _file_metadata(candidate)
            break

    return {
        "probe": "windows_hermes_launcher_static_inspection",
        "read_only": True,
        "launched_processes": False,
        "acl_changes": False,
        "launcher": {
            **files["launcher"],
            "pe": _pe_metadata(launcher_data),
            "embedded_interpreter_references": runtime_references,
        },
        "entrypoint": {
            **files["entrypoint"],
            "shebang": shebang,
            "first_40_lines": first_lines,
        },
        "embedded_interpreter": files.get("embedded_interpreter"),
        "path_chain_metadata": unique_paths,
        "scope": (
            "Static file inspection only. Does not establish effective AppContainer "
            "access, process behavior, helper-process behavior, network access, or "
            "the exact path responsible for the launcher's runtime error."
        ),
    }


def main() -> int:
    try:
        result = inspect()
    except Exception as exc:
        print(json.dumps({
            "probe": "windows_hermes_launcher_static_inspection",
            "passed": False,
            "error": f"{type(exc).__name__}: {exc}",
        }, indent=2, sort_keys=True))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
