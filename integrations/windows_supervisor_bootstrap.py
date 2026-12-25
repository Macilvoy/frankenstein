"""Strict one-shot payload contract for detached Windows supervisor startup.

The payload is transported only over an explicitly inherited bootstrap channel.
It must never be written to disk, logged, or copied into a process command line.
"""
from __future__ import annotations

import base64
import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence


BOOTSTRAP_VERSION = 1
MAX_BOOTSTRAP_BYTES = 1_048_576
_MAX_ARGUMENTS = 4096
_MAX_ENVIRONMENT = 4096
_MAX_STRING_BYTES = 262_144
_MAX_REDACTION_BYTES = 262_144
_ROOT_ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}")
_HARNESS_ID_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_WORKER_ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}")


class SupervisorBootstrapError(ValueError):
    """A detached supervisor bootstrap message is invalid."""


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SupervisorBootstrapError("Bootstrap JSON contains a duplicate field.")
        result[key] = value
    return result


def _json_bytes(value: Any) -> bytes:
    try:
        raw = json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
            allow_nan=False,
        ).encode("utf-8", errors="strict")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise SupervisorBootstrapError("Bootstrap payload is not valid bounded JSON data.") from exc
    if not raw or len(raw) > MAX_BOOTSTRAP_BYTES:
        raise SupervisorBootstrapError("Bootstrap payload exceeds the one-megabyte limit.")
    return raw


def _require_text(value: Any, name: str, *, max_bytes: int = _MAX_STRING_BYTES) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise SupervisorBootstrapError(f"{name} must be a non-empty NUL-free string.")
    try:
        size = len(value.encode("utf-8", errors="strict"))
    except UnicodeError as exc:
        raise SupervisorBootstrapError(f"{name} is not valid Unicode.") from exc
    if size > max_bytes:
        raise SupervisorBootstrapError(f"{name} exceeds its size limit.")
    return value


def _require_uuid(value: Any, name: str) -> str:
    text = _require_text(value, name, max_bytes=36)
    try:
        parsed = uuid.UUID(text)
    except (ValueError, AttributeError) as exc:
        raise SupervisorBootstrapError(f"{name} must be a UUID.") from exc
    if str(parsed) != text.lower():
        raise SupervisorBootstrapError(f"{name} must use canonical UUID notation.")
    return str(parsed)


def _require_hex_uuid(value: Any, name: str) -> str:
    text = _require_text(value, name, max_bytes=32)
    if not re.fullmatch(r"[0-9a-f]{32}", text):
        raise SupervisorBootstrapError(f"{name} must be a lowercase 32-character UUID hex value.")
    return text


@dataclass(frozen=True, slots=True)
class SupervisorBootstrapRequest:
    """Ephemeral launch inputs consumed exactly once by the supervisor."""

    nonce: str
    parent_pid: int
    task_id: str
    attempt_id: str
    harness_id: str
    worker_id: str
    root_id: str
    command: tuple[str, ...]
    working_directory: str
    environment: Mapping[str, str]
    output_limit_bytes: int
    redaction_profile: str
    redaction_material: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "nonce", _require_uuid(self.nonce, "nonce"))
        object.__setattr__(self, "task_id", _require_uuid(self.task_id, "task_id"))
        object.__setattr__(self, "attempt_id", _require_uuid(self.attempt_id, "attempt_id"))
        if type(self.parent_pid) is not int or self.parent_pid <= 0 or self.parent_pid > 0xFFFFFFFF:
            raise SupervisorBootstrapError("parent_pid must be a positive Windows PID.")
        if not isinstance(self.harness_id, str) or not _HARNESS_ID_RE.fullmatch(self.harness_id):
            raise SupervisorBootstrapError("harness_id is invalid.")
        if not isinstance(self.worker_id, str) or not _WORKER_ID_RE.fullmatch(self.worker_id):
            raise SupervisorBootstrapError("worker_id is invalid.")
        if not isinstance(self.root_id, str) or not _ROOT_ID_RE.fullmatch(self.root_id):
            raise SupervisorBootstrapError("root_id is invalid.")
        if isinstance(self.command, (str, bytes)) or not isinstance(self.command, Sequence):
            raise SupervisorBootstrapError("command must be an argument sequence.")
        if not self.command or len(self.command) > _MAX_ARGUMENTS:
            raise SupervisorBootstrapError("command argument count is outside the allowed range.")
        for argument in self.command:
            _require_text(argument, "command argument")
        cwd = _require_text(self.working_directory, "working_directory")
        if not (cwd.startswith("\\\\") or re.match(r"^[A-Za-z]:\\", cwd)):
            raise SupervisorBootstrapError("working_directory must be an absolute Windows path.")
        if type(self.output_limit_bytes) is not int or not 1 <= self.output_limit_bytes <= 1_073_741_824:
            raise SupervisorBootstrapError("output_limit_bytes is outside the allowed range.")
        _require_text(self.redaction_profile, "redaction_profile", max_bytes=128)
        if not isinstance(self.environment, Mapping) or len(self.environment) > _MAX_ENVIRONMENT:
            raise SupervisorBootstrapError("environment must be a bounded mapping.")
        env: dict[str, str] = {}
        for key, value in self.environment.items():
            _require_text(key, "environment key", max_bytes=32_767)
            if "=" in key:
                raise SupervisorBootstrapError("environment keys cannot contain '='.")
            if not isinstance(value, str) or "\x00" in value:
                raise SupervisorBootstrapError("environment values must be NUL-free strings.")
            _require_text(value, "environment value", max_bytes=_MAX_STRING_BYTES)
            env[key] = value
        if not isinstance(self.redaction_material, Mapping) or len(self.redaction_material) > 4096:
            raise SupervisorBootstrapError("redaction_material must be a bounded mapping.")
        material: dict[str, str] = {}
        for key, value in self.redaction_material.items():
            _require_text(key, "redaction material key", max_bytes=256)
            _require_text(value, "redaction material value", max_bytes=4096)
            material[key] = value
        if len(_json_bytes({"environment": env, "redaction_material": material})) > (
            MAX_BOOTSTRAP_BYTES - 16_384
        ):
            raise SupervisorBootstrapError("Environment and redaction material leave no room for the bootstrap envelope.")
        object.__setattr__(self, "command", tuple(self.command))
        object.__setattr__(self, "environment", env)
        object.__setattr__(self, "redaction_material", material)

    def to_json(self) -> bytes:
        return _json_bytes({
            "version": BOOTSTRAP_VERSION,
            "nonce": self.nonce,
            "parent_pid": self.parent_pid,
            "task_id": self.task_id,
            "attempt_id": self.attempt_id,
            "harness_id": self.harness_id,
            "worker_id": self.worker_id,
            "root_id": self.root_id,
            "command": list(self.command),
            "working_directory": self.working_directory,
            "environment": dict(self.environment),
            "output_limit_bytes": self.output_limit_bytes,
            "redaction_profile": self.redaction_profile,
            "redaction_material": dict(self.redaction_material),
        })

    @classmethod
    def from_json(cls, raw: bytes) -> "SupervisorBootstrapRequest":
        if not isinstance(raw, bytes) or not raw or len(raw) > MAX_BOOTSTRAP_BYTES:
            raise SupervisorBootstrapError("Bootstrap frame is empty or exceeds one megabyte.")
        try:
            payload = json.loads(
                raw.decode("utf-8", errors="strict"),
                object_pairs_hook=_reject_duplicate_pairs,
                parse_constant=lambda _value: (_ for _ in ()).throw(
                    SupervisorBootstrapError("Non-finite JSON numbers are forbidden.")
                ),
            )
        except SupervisorBootstrapError:
            raise
        except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            raise SupervisorBootstrapError("Bootstrap frame is not valid UTF-8 JSON.") from exc
        expected = {
            "version", "nonce", "parent_pid", "task_id", "attempt_id",
            "harness_id", "worker_id", "root_id", "command",
            "working_directory", "environment", "output_limit_bytes",
            "redaction_profile", "redaction_material",
        }
        if not isinstance(payload, dict) or set(payload) != expected:
            raise SupervisorBootstrapError("Bootstrap fields do not match the versioned schema.")
        if type(payload["version"]) is not int or payload["version"] != BOOTSTRAP_VERSION:
            raise SupervisorBootstrapError("Unsupported bootstrap protocol version.")
        if not isinstance(payload["command"], list):
            raise SupervisorBootstrapError("command must be a JSON array.")
        return cls(
            nonce=payload["nonce"], parent_pid=payload["parent_pid"],
            task_id=payload["task_id"], attempt_id=payload["attempt_id"],
            harness_id=payload["harness_id"], worker_id=payload["worker_id"],
            root_id=payload["root_id"], command=tuple(payload["command"]),
            working_directory=payload["working_directory"],
            environment=payload["environment"],
            output_limit_bytes=payload["output_limit_bytes"],
            redaction_profile=payload["redaction_profile"],
            redaction_material=payload["redaction_material"],
        )


@dataclass(frozen=True, slots=True)
class SupervisorBootstrapReady:
    """Nonce-bound readiness plus an ephemeral capability over inherited pipes."""

    nonce: str
    supervisor_pid: int
    execution_id: str
    endpoint_id: str
    capability: bytes = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "nonce", _require_uuid(self.nonce, "nonce"))
        object.__setattr__(self, "execution_id", _require_hex_uuid(self.execution_id, "execution_id"))
        object.__setattr__(self, "endpoint_id", _require_hex_uuid(self.endpoint_id, "endpoint_id"))
        if type(self.supervisor_pid) is not int or self.supervisor_pid <= 0 or self.supervisor_pid > 0xFFFFFFFF:
            raise SupervisorBootstrapError("supervisor_pid must be a positive Windows PID.")
        if not isinstance(self.capability, bytes) or len(self.capability) != 32:
            raise SupervisorBootstrapError("Readiness capability must contain exactly 32 bytes.")

    def to_json(self) -> bytes:
        return _json_bytes({
            "version": BOOTSTRAP_VERSION,
            "kind": "ready",
            "nonce": self.nonce,
            "supervisor_pid": self.supervisor_pid,
            "execution_id": self.execution_id,
            "endpoint_id": self.endpoint_id,
            "capability": base64.urlsafe_b64encode(self.capability).decode("ascii"),
        })

    @classmethod
    def from_json(cls, raw: bytes, *, expected_nonce: str) -> "SupervisorBootstrapReady":
        if not isinstance(raw, bytes) or not raw or len(raw) > 4096:
            raise SupervisorBootstrapError("Ready acknowledgement is empty or oversized.")
        try:
            payload = json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=_reject_duplicate_pairs)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise SupervisorBootstrapError("Ready acknowledgement is invalid JSON.") from exc
        expected = {"version", "kind", "nonce", "supervisor_pid", "execution_id", "endpoint_id", "capability"}
        if not isinstance(payload, dict) or set(payload) != expected:
            raise SupervisorBootstrapError("Ready acknowledgement fields are invalid.")
        if type(payload["version"]) is not int or payload["version"] != BOOTSTRAP_VERSION or payload["kind"] != "ready":
            raise SupervisorBootstrapError("Ready acknowledgement version or kind is invalid.")
        encoded = payload["capability"]
        if not isinstance(encoded, str):
            raise SupervisorBootstrapError("Readiness capability encoding is invalid.")
        try:
            capability = base64.b64decode(encoded.encode("ascii"), altchars=b"-_", validate=True)
        except (ValueError, UnicodeError):
            raise SupervisorBootstrapError("Readiness capability encoding is invalid.") from None
        ready = cls(
            nonce=payload["nonce"], supervisor_pid=payload["supervisor_pid"],
            execution_id=payload["execution_id"], endpoint_id=payload["endpoint_id"],
            capability=capability,
        )
        if ready.nonce != _require_uuid(expected_nonce, "expected_nonce"):
            raise SupervisorBootstrapError("Ready acknowledgement nonce does not match this launch.")
        return ready
