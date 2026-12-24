"""Handle-anchored provisioning for the private Windows supervision root.

The caller supplies an already-open, trusted parent directory handle and a
reviewed protected allow-list policy. This module creates exactly one new
child relative to that handle, applies and verifies its protected DACL through
the returned handle, and returns a lease retaining that same directory object.
It never creates parent directories or reopens the new root by pathname.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import hashlib
import hmac
import json
import os
from typing import Any

from integrations.windows_acl import (
    WindowsAclError,
    compile_protected_directory_dacl,
    protected_dacl_sddl_matches,
)
from integrations.windows_acl_handles import (
    WindowsDirectoryHandle,
    WindowsDirectoryIdentity,
    WindowsHandleAclAdapter,
)
from integrations.windows_service_provisioning import ProvisioningAclPolicy


# FILE_READ_ATTRIBUTES | FILE_TRAVERSE | SYNCHRONIZE | READ_CONTROL |
# WRITE_DAC | FILE_ADD_FILE | FILE_ADD_SUBDIRECTORY.
_ROOT_ACCESS = (
    0x00000001 | 0x00000080 | 0x00000020 | 0x00100000 | 0x00020000
    | 0x00040000 | 0x00000002 | 0x00000004
)


@dataclass(frozen=True, slots=True)
class WindowsSupervisionRootAttestation:
    path: str
    identity: WindowsDirectoryIdentity
    directory_dacl_sddl: str
    file_dacl_sddl: str


class WindowsSupervisionRootLease:
    """Retains the exact newly created and DACL-verified root handle."""

    def __init__(
        self,
        adapter: WindowsHandleAclAdapter,
        handle: WindowsDirectoryHandle,
        attestation: WindowsSupervisionRootAttestation,
    ) -> None:
        self._adapter = adapter
        self._handle = handle
        self.attestation = attestation
        self._closed = False

    @property
    def directory_handle(self) -> WindowsDirectoryHandle:
        if self._closed:
            raise WindowsAclError("Supervision root lease is closed.")
        return self._handle

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._handle.close()

    def __enter__(self) -> "WindowsSupervisionRootLease":
        if self._closed:
            raise WindowsAclError("Supervision root lease is closed.")
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


class WindowsSupervisionRootAttestationStore:
    """Persist installer-trusted root identity and ACL policy beside the root.

    The attestation lives in the already-trusted parent directory, not inside
    the directory whose identity it attests. The parent handle, identity and
    protected DACL are supplied by the installer/configuration authority.
    DPAPI protects the bounded record for the current user; file access is
    additionally constrained by the exact caller-supplied file DACL.
    """

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _READ_CONTROL = 0x00020000
    _FILE_READ_ATTRIBUTES = 0x00000080
    _SYNCHRONIZE = 0x00100000
    _MAX_BYTES = 16 * 1024

    def __init__(
        self,
        adapter: WindowsHandleAclAdapter,
        parent_handle: WindowsDirectoryHandle,
        *,
        expected_parent_identity: WindowsDirectoryIdentity,
        expected_parent_dacl_sddl: str,
        expected_file_dacl_sddl: str,
        win32crypt: Any | None = None,
    ) -> None:
        if not expected_parent_dacl_sddl or not expected_file_dacl_sddl:
            raise WindowsAclError("Trusted parent and attestation-file DACLs are required.")
        self._adapter = adapter
        self._parent = parent_handle
        self._parent_identity = expected_parent_identity
        self._parent_dacl = expected_parent_dacl_sddl
        self._file_dacl = expected_file_dacl_sddl
        self._win32crypt = win32crypt
        self._verify_parent()

    def _verify_parent(self) -> None:
        adapter = self._adapter
        if not adapter.handle_is_directory(self._parent):
            raise WindowsAclError("Attestation parent is not a directory.")
        if adapter.handle_is_reparse_point(self._parent):
            raise WindowsAclError("Attestation parent cannot be a reparse point.")
        if adapter.handle_identity(self._parent) != self._parent_identity:
            raise WindowsAclError("Attestation parent identity changed.")
        if not protected_dacl_sddl_matches(
            adapter.read_handle_dacl_sddl(self._parent), self._parent_dacl,
        ):
            raise WindowsAclError("Attestation parent DACL differs from trusted policy.")

    @staticmethod
    def _name(root_name: str) -> str:
        if (not isinstance(root_name, str) or not root_name
                or root_name in {".", ".."} or "/" in root_name or "\\" in root_name
                or ":" in root_name or "\x00" in root_name):
            raise WindowsAclError("Invalid supervision root name for attestation.")
        digest = hashlib.sha256(root_name.encode("utf-8")).hexdigest()
        return "supervision-root-" + digest + ".dpapi"

    @staticmethod
    def _entropy(root_path: Path) -> bytes:
        return hashlib.sha256(
            b"frankenstein-supervision-root-attestation-v1\\x00"
            + str(root_path).encode("utf-8")
        ).digest()

    def _crypt(self) -> Any:
        if self._win32crypt is not None:
            return self._win32crypt
        if os.name != "nt":
            raise OSError("Supervision-root attestation DPAPI is available only on Windows.")
        try:
            import win32crypt
        except ImportError as exc:
            raise RuntimeError("Install the optional Windows pywin32 dependencies for DPAPI.") from exc
        return win32crypt

    def _protect(self, payload: bytes, root_path: Path) -> bytes:
        try:
            value = self._crypt().CryptProtectData(
                payload, "Frankenstein supervision root attestation",
                self._entropy(root_path), None, None, 0x1,
            )
        except Exception as exc:
            raise WindowsAclError("DPAPI could not protect the supervision-root attestation.") from exc
        if not isinstance(value, bytes) or not value or len(value) > self._MAX_BYTES:
            raise WindowsAclError("DPAPI returned an invalid supervision-root attestation.")
        return value

    def _unprotect(self, protected: bytes, root_path: Path) -> bytes:
        if not isinstance(protected, bytes) or not protected or len(protected) > self._MAX_BYTES:
            raise WindowsAclError("Protected supervision-root attestation is empty or oversized.")
        try:
            _description, value = self._crypt().CryptUnprotectData(
                protected, self._entropy(root_path), None, None, 0x1,
            )
        except Exception as exc:
            raise WindowsAclError("DPAPI could not authenticate the supervision-root attestation.") from exc
        if not isinstance(value, bytes) or not value or len(value) > self._MAX_BYTES:
            raise WindowsAclError("Unprotected supervision-root attestation is invalid.")
        return value

    def _open_file(self, name: str, *, write: bool) -> Any:
        access = self._GENERIC_READ | self._READ_CONTROL | self._FILE_READ_ATTRIBUTES | self._SYNCHRONIZE
        if write:
            access |= self._GENERIC_WRITE
        handle = self._adapter.open_file_child(self._parent, name, desired_access=access)
        try:
            if self._adapter.file_handle_is_reparse_point(handle):
                raise WindowsAclError("Root attestation file is a reparse point.")
            if not self._adapter.file_handle_is_regular(handle):
                raise WindowsAclError("Root attestation target is not a regular file.")
            if not protected_dacl_sddl_matches(
                self._adapter.read_file_handle_dacl_sddl(handle), self._file_dacl,
            ):
                raise WindowsAclError("Root attestation file DACL differs from trusted policy.")
            return handle
        except BaseException:
            handle.close()
            raise

    @staticmethod
    def _read_fd(fd: int) -> bytes:
        # The handle adapter may expose a descriptor sharing the underlying
        # file position with its native handle. Always verify from byte zero.
        os.lseek(fd, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = WindowsSupervisionRootAttestationStore._MAX_BYTES + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 4096))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        value = b"".join(chunks)
        if len(value) > WindowsSupervisionRootAttestationStore._MAX_BYTES:
            raise WindowsAclError("Root attestation file exceeds its size limit.")
        return value

    def store(
        self, root_name: str, root_path: Path,
        attestation: WindowsSupervisionRootAttestation,
    ) -> str:
        if not isinstance(root_path, Path) or not root_path.is_absolute():
            raise WindowsAclError("Attested root path must be absolute.")
        if not isinstance(attestation, WindowsSupervisionRootAttestation):
            raise TypeError("attestation must be a WindowsSupervisionRootAttestation")
        if attestation.path != str(root_path) or root_path.name != root_name:
            raise WindowsAclError("Attestation does not match the requested root path and name.")
        if (type(attestation.identity.volume_serial) is not int
                or type(attestation.identity.file_index) is not int
                or attestation.identity.volume_serial < 0 or attestation.identity.file_index < 0
                or not attestation.directory_dacl_sddl or not attestation.file_dacl_sddl):
            raise WindowsAclError("Attestation identity or DACL fields are invalid.")
        self._verify_parent()
        payload = json.dumps({
            "version": 1, "path": attestation.path,
            "volume_serial": attestation.identity.volume_serial,
            "file_index": attestation.identity.file_index,
            "directory_dacl_sddl": attestation.directory_dacl_sddl,
            "file_dacl_sddl": attestation.file_dacl_sddl,
        }, sort_keys=True, separators=(",", ":")).encode("utf-8")
        protected = self._protect(payload, root_path)
        name = self._name(root_name)
        created = self._adapter.create_file_child(
            self._parent, name,
            desired_access=self._GENERIC_READ | self._GENERIC_WRITE
            | self._READ_CONTROL | self._FILE_READ_ATTRIBUTES | self._SYNCHRONIZE | 0x00040000,
        )
        try:
            if self._adapter.file_handle_is_reparse_point(created) or not self._adapter.file_handle_is_regular(created):
                raise WindowsAclError("Created root attestation is not a regular non-reparse file.")
            self._adapter.write_handle_dacl_sddl(created, self._file_dacl)
            if not protected_dacl_sddl_matches(
                self._adapter.read_file_handle_dacl_sddl(created), self._file_dacl,
            ):
                raise WindowsAclError("Created root attestation file DACL differs from policy.")
            identity = self._adapter.file_handle_identity(created)
            fd = self._adapter.file_handle_open_fd(created, os.O_RDWR)
            try:
                view = memoryview(protected)
                while view:
                    count = os.write(fd, view)
                    if count <= 0:
                        raise OSError("Root attestation write made no progress.")
                    view = view[count:]
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            created.close()
        self._verify_parent()
        reopened = self._open_file(name, write=False)
        try:
            if self._adapter.file_handle_identity(reopened) != identity:
                raise WindowsAclError("Root attestation file identity changed after creation.")
            fd = self._adapter.file_handle_open_fd(reopened, os.O_RDONLY)
            try:
                actual = self._read_fd(fd)
            finally:
                os.close(fd)
            if actual != protected:
                raise WindowsAclError("Root attestation durable read-back differs.")
        finally:
            reopened.close()
        return name

    def load(self, root_name: str, root_path: Path) -> WindowsSupervisionRootAttestation:
        if not isinstance(root_path, Path) or not root_path.is_absolute() or root_path.name != root_name:
            raise WindowsAclError("Requested supervision root path and name are invalid.")
        self._verify_parent()
        handle = self._open_file(self._name(root_name), write=False)
        try:
            fd = self._adapter.file_handle_open_fd(handle, os.O_RDONLY)
            try:
                protected = self._read_fd(fd)
            finally:
                os.close(fd)
        finally:
            handle.close()
        payload = self._unprotect(protected, root_path)
        def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise WindowsAclError("Root attestation contains duplicate fields.")
                result[key] = value
            return result
        try:
            value = json.loads(payload.decode("utf-8"), object_pairs_hook=unique)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise WindowsAclError("Root attestation payload is malformed.") from exc
        required = {"version", "path", "volume_serial", "file_index", "directory_dacl_sddl", "file_dacl_sddl"}
        if (not isinstance(value, dict) or set(value) != required
                or type(value["version"]) is not int or value["version"] != 1
                or value["path"] != str(root_path)
                or type(value["volume_serial"]) is not int or value["volume_serial"] < 0
                or type(value["file_index"]) is not int or value["file_index"] < 0
                or not isinstance(value["directory_dacl_sddl"], str) or not value["directory_dacl_sddl"]
                or not isinstance(value["file_dacl_sddl"], str) or not value["file_dacl_sddl"]):
            raise WindowsAclError("Root attestation payload fields are invalid.")
        return WindowsSupervisionRootAttestation(
            path=value["path"],
            identity=WindowsDirectoryIdentity(value["volume_serial"], value["file_index"]),
            directory_dacl_sddl=value["directory_dacl_sddl"],
            file_dacl_sddl=value["file_dacl_sddl"],
        )


class WindowsSupervisionRootProvisioner:
    """Create and secure one new supervision-root directory under a trusted parent."""

    def __init__(self, adapter: WindowsHandleAclAdapter) -> None:
        self._adapter = adapter


    def open_existing(
        self,
        *,
        parent_handle: WindowsDirectoryHandle,
        parent_identity: WindowsDirectoryIdentity,
        root_name: str,
        root_path: Path,
        attestation: WindowsSupervisionRootAttestation,
    ) -> WindowsSupervisionRootLease:
        """Reopen a previously provisioned root relative to a trusted parent.

        The expected identity and DACLs must come from trusted installer
        configuration/state, never from values read from the candidate root.
        This method does not create, repair, or weaken an existing directory.
        """
        adapter = self._adapter
        if not isinstance(root_path, Path) or not root_path.is_absolute():
            raise WindowsAclError("Supervision root path must be absolute.")
        if root_path.name != root_name or root_path.parent == root_path:
            raise WindowsAclError("Supervision root name and path do not agree.")
        if not isinstance(attestation, WindowsSupervisionRootAttestation):
            raise TypeError("attestation must be a WindowsSupervisionRootAttestation")
        if attestation.path != str(root_path):
            raise WindowsAclError("Trusted root attestation targets another path.")
        if not attestation.directory_dacl_sddl or not attestation.file_dacl_sddl:
            raise WindowsAclError("Trusted root attestation is incomplete.")
        if not adapter.handle_is_directory(parent_handle):
            raise WindowsAclError("Supervision root parent handle is not a directory.")
        if adapter.handle_is_reparse_point(parent_handle):
            raise WindowsAclError("Supervision root parent cannot be a reparse point.")
        if adapter.handle_identity(parent_handle) != parent_identity:
            raise WindowsAclError("Supervision root parent identity changed before open.")

        opened: WindowsDirectoryHandle | None = None
        try:
            opened = adapter.open_directory_child(
                parent_handle, root_name, final=True,
            )
            if not adapter.handle_is_directory(opened):
                raise WindowsAclError("Existing supervision root is not a directory.")
            if adapter.handle_is_reparse_point(opened):
                raise WindowsAclError("Existing supervision root is a reparse point.")
            if adapter.handle_identity(opened) != attestation.identity:
                raise WindowsAclError("Existing supervision root identity differs from trusted attestation.")
            actual_dacl = adapter.read_handle_dacl_sddl(opened)
            if not protected_dacl_sddl_matches(
                actual_dacl, attestation.directory_dacl_sddl,
            ):
                raise WindowsAclError("Existing supervision root DACL differs from trusted attestation.")
            if adapter.handle_identity(parent_handle) != parent_identity:
                raise WindowsAclError("Supervision root parent identity changed during open.")
            lease = WindowsSupervisionRootLease(adapter, opened, attestation)
            opened = None
            return lease
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Existing supervision root could not be reopened and verified."
            ) from exc
        finally:
            if opened is not None:
                opened.close()

    def create(
        self,
        *,
        parent_handle: WindowsDirectoryHandle,
        parent_identity: WindowsDirectoryIdentity,
        root_name: str,
        root_path: Path,
        policy: ProvisioningAclPolicy,
    ) -> WindowsSupervisionRootLease:
        adapter = self._adapter
        if not isinstance(root_path, Path) or not root_path.is_absolute():
            raise WindowsAclError("Supervision root path must be absolute.")
        if policy.path != root_path:
            raise WindowsAclError("Supervision root policy must target the exact requested path.")
        if root_path.name != root_name or root_path.parent == root_path:
            raise WindowsAclError("Supervision root name and path do not agree.")
        if not adapter.handle_is_directory(parent_handle):
            raise WindowsAclError("Supervision root parent handle is not a directory.")
        if adapter.handle_is_reparse_point(parent_handle):
            raise WindowsAclError("Supervision root parent cannot be a reparse point.")
        if adapter.handle_identity(parent_handle) != parent_identity:
            raise WindowsAclError("Supervision root parent identity changed before creation.")

        # Compile and validate all policy principals before making a filesystem change.
        compiled = compile_protected_directory_dacl(policy, adapter)
        if compiled.path != root_path:
            raise WindowsAclError("Compiled supervision-root policy targets another path.")

        created: WindowsDirectoryHandle | None = None
        try:
            created = adapter.create_directory_child(
                parent_handle, root_name, desired_access=_ROOT_ACCESS
            )
            if not adapter.handle_is_directory(created):
                raise WindowsAclError("Created supervision root is not a directory.")
            if adapter.handle_is_reparse_point(created):
                raise WindowsAclError("Created supervision root is a reparse point.")
            before = adapter.handle_identity(created)
            adapter.write_handle_dacl_sddl(created, compiled.sddl)
            actual = adapter.read_handle_dacl_sddl(created)
            after = adapter.handle_identity(created)
            if before != after:
                raise WindowsAclError("Supervision root identity changed during DACL application.")
            if not protected_dacl_sddl_matches(actual, compiled.sddl):
                raise WindowsAclError(
                    "Supervision root DACL read-back differs from the compiled allow-list "
                    f"(expected {compiled.sddl!r}; actual {actual!r})."
                )
            if adapter.handle_identity(parent_handle) != parent_identity:
                raise WindowsAclError("Supervision root parent identity changed during creation.")
            attestation = WindowsSupervisionRootAttestation(
                path=str(root_path),
                identity=after,
                directory_dacl_sddl=compiled.sddl,
                file_dacl_sddl=compiled.sddl.replace(";OICI;", ";;"),
            )
            lease = WindowsSupervisionRootLease(adapter, created, attestation)
            created = None
            return lease
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Supervision root creation or protection failed; the root is not trusted."
            ) from exc
        finally:
            if created is not None:
                created.close()
