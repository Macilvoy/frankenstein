from __future__ import annotations

import threading
from collections import OrderedDict
from pathlib import Path


class RepositoryFileCache:
    """Bounded, checkout-isolated LRU cache of decoded repository files."""

    def __init__(
        self,
        *,
        max_entries: int = 256,
        max_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        if max_entries <= 0 or max_bytes <= 0:
            raise ValueError("Cache limits must be positive.")

        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._entries: OrderedDict[
            tuple[str, str],
            tuple[tuple[int, int, int, int, int], str, int],
        ] = OrderedDict()
        self._bytes = 0
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._lock = threading.RLock()

    @staticmethod
    def _identity(
        path: Path,
        root: Path,
    ) -> tuple[tuple[str, str], tuple[int, int, int, int, int]]:
        resolved_root = root.resolve()
        resolved_path = path.resolve(strict=True)
        relative = resolved_path.relative_to(resolved_root).as_posix()
        stat = resolved_path.stat()

        key = (str(resolved_root).casefold(), relative.casefold())
        fingerprint = (
            stat.st_dev, stat.st_ino, stat.st_size,
            stat.st_mtime_ns, stat.st_ctime_ns,
        )
        return key, fingerprint

    def read(
        self,
        path: Path,
        root: Path,
        *,
        max_file_bytes: int,
    ) -> tuple[str, int] | None:
        try:
            key, fingerprint = self._identity(path, root)
        except (OSError, RuntimeError, ValueError):
            with self._lock:
                self._misses += 1
            return None

        if fingerprint[2] > max_file_bytes:
            with self._lock:
                self._misses += 1
            return None

        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[0] == fingerprint:
                self._hits += 1
                self._entries.move_to_end(key)
                return entry[1], entry[2]
            self._misses += 1

        try:
            raw = path.read_bytes()
            if len(raw) > max_file_bytes or b"\x00" in raw:
                return None

            content = raw.decode("utf-8")
            _, after = self._identity(path, root)
            if after != fingerprint:
                return None
        except (OSError, UnicodeDecodeError, RuntimeError, ValueError):
            return None

        size = len(raw)
        if size > self.max_bytes:
            return content, size

        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._bytes -= previous[2]

            self._entries[key] = (fingerprint, content, size)
            self._bytes += size

            while (
                len(self._entries) > self.max_entries
                or self._bytes > self.max_bytes
            ):
                _, evicted = self._entries.popitem(last=False)
                self._bytes -= evicted[2]
                self._evictions += 1

        return content, size

    def invalidate(self, source_root: str | Path | None = None) -> int:
        with self._lock:
            if source_root is None:
                count = len(self._entries)
                self._entries.clear()
                self._bytes = 0
                return count

            prefix = str(Path(source_root).resolve()).casefold()
            keys = [key for key in self._entries if key[0] == prefix]

            for key in keys:
                entry = self._entries.pop(key)
                self._bytes -= entry[2]

            return len(keys)

    @property
    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._entries),
                "bytes": self._bytes,
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
            }
