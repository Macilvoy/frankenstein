"""Trusted-handle access to completed Windows supervisor output spools."""

from __future__ import annotations

import os
from typing import Any

from integrations.windows_acl import protected_dacl_sddl_matches

from integrations.windows_process_supervision import (
    SupervisorManifest,
    SupervisorManifestError,
)
from integrations.windows_supervisor_capture import (
    RedactedOutputSpool,
)


class WindowsSupervisorSpoolStore:
    """Open manifest-relative spool files without resolving paths from the process CWD.

    The retained root handle and each traversed directory are checked for
    identity/type/reparse status and the expected inherited DACL. The leaf is
    opened parent-relative with OPEN_REPARSE_POINT by the native adapter.
    """

    _GENERIC_READ = 0x80000000
    _READ_CONTROL = 0x00020000
    _FILE_READ_ATTRIBUTES = 0x00000080
    _FILE_TRAVERSE = 0x00000020
    _SYNCHRONIZE = 0x00100000

    def __init__(
        self,
        adapter: Any,
        directory_handle: Any,
        *,
        expected_directory_identity: Any,
        expected_directory_dacl_sddl: str,
        expected_file_dacl_sddl: str,
    ) -> None:
        if not expected_directory_dacl_sddl or not expected_file_dacl_sddl:
            raise SupervisorManifestError("Spool root and file DACL policies are required.")
        self._adapter = adapter
        self._directory = directory_handle
        self._directory_identity = expected_directory_identity
        self._directory_dacl = expected_directory_dacl_sddl
        self._file_dacl = expected_file_dacl_sddl
        self._verify_root()

    def _verify_root(self) -> None:
        if not self._adapter.handle_is_directory(self._directory):
            raise SupervisorManifestError("Spool root is not a directory.")
        if self._adapter.handle_is_reparse_point(self._directory):
            raise SupervisorManifestError("Spool root is a reparse point.")
        if self._adapter.handle_identity(self._directory) != self._directory_identity:
            raise SupervisorManifestError("Spool root identity changed.")
        if not protected_dacl_sddl_matches(
            self._adapter.read_handle_dacl_sddl(self._directory), self._directory_dacl,
        ):
            raise SupervisorManifestError("Spool root DACL changed.")

    def open_completed(self, manifest: SupervisorManifest) -> RedactedOutputSpool:
        """Open and validate the terminal spool named by an authenticated manifest."""
        if not isinstance(manifest, SupervisorManifest):
            raise TypeError("manifest must be a SupervisorManifest")
        # The manifest is create-once and therefore records the initial
        # execution identity (normally state="starting"). Terminal state is
        # established independently by the authenticated append-only journal.
        # Requiring a terminal manifest here would make immutable manifests
        # impossible to reconcile after a successful execution.
        self._verify_root()
        parts = manifest.output_relative_path.split("/")
        if not parts or any(not part or part in {".", ".."} or ":" in part for part in parts):
            raise SupervisorManifestError("Manifest output path is not a safe relative path.")

        directory_handles: list[Any] = []
        parent = self._directory
        file_handle = None
        stream = None
        try:
            for component in parts[:-1]:
                child = self._adapter.open_directory_child_readonly(
                    parent, component,
                )
                directory_handles.append(child)
                if not self._adapter.handle_is_directory(child):
                    raise SupervisorManifestError("Spool path component is not a directory.")
                if self._adapter.handle_is_reparse_point(child):
                    raise SupervisorManifestError("Spool path component is a reparse point.")
                if not protected_dacl_sddl_matches(
                    self._adapter.read_handle_dacl_sddl(child), self._directory_dacl,
                ):
                    raise SupervisorManifestError("Spool path directory DACL does not match policy.")
                parent = child

            leaf_access = (
                self._GENERIC_READ | self._READ_CONTROL
                | self._FILE_READ_ATTRIBUTES | self._SYNCHRONIZE
            )
            file_handle = self._adapter.open_file_child(
                parent, parts[-1], desired_access=leaf_access,
            )
            if self._adapter.file_handle_is_reparse_point(file_handle):
                raise SupervisorManifestError("Output spool is a reparse point.")
            if not self._adapter.file_handle_is_regular(file_handle):
                raise SupervisorManifestError("Output spool is not a regular file.")
            if not protected_dacl_sddl_matches(
                self._adapter.read_file_handle_dacl_sddl(file_handle), self._file_dacl,
            ):
                raise SupervisorManifestError("Output spool DACL does not match policy.")
            fd = self._adapter.file_handle_open_fd(file_handle, os.O_RDONLY)
            stream = os.fdopen(fd, "rb")
            capture = RedactedOutputSpool.open_completed(
                stream, max_output_bytes=manifest.output_limit_bytes,
            )
            # The manifest is immutable and is written before child launch, so
            # its capture_sequence is the initial checkpoint (normally zero).
            # The finalized sequence is recovered from the spool footer and
            # committed with the authenticated journal digest in PostgreSQL.
            return capture
        except BaseException:
            if stream is not None and not stream.closed:
                stream.close()
            raise
        finally:
            if file_handle is not None:
                file_handle.close()
            for handle in reversed(directory_handles):
                handle.close()
