from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from core.context.models import ContextRequest, ContextRetrievalMetrics
from core.context.cache import RepositoryFileCache
from core.projects.runtime import ProjectRuntime


SKIP_DIRECTORIES = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules",
    "dist", "build", ".next", ".tox", ".idea", ".vscode",
})

SENSITIVE_DIRECTORIES = frozenset({
    ".ssh", ".aws", ".azure", ".gnupg", ".kube",
    ".docker", ".terraform", ".pulumi",
})

SENSITIVE_FILENAMES = frozenset({
    ".netrc", ".npmrc", ".pypirc", ".git-credentials",
    "credentials", "credentials.json", "secrets", "secrets.json",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "identity", "identity.json", "service-account.json",
})

SENSITIVE_SUFFIXES = frozenset({
    ".pem", ".key", ".p12", ".pfx", ".p7b", ".p7c",
    ".p8", ".ppk", ".jks", ".keystore", ".kdbx",
})


def _is_sensitive_file(relative: Path) -> bool:
    """Reject common credential-bearing paths before reading their content."""
    parts = tuple(part.casefold() for part in relative.parts)
    if any(part in SENSITIVE_DIRECTORIES for part in parts[:-1]):
        return True

    name = relative.name.casefold()

    if name.startswith(".env"):
        return True

    if name in SENSITIVE_FILENAMES:
        return True

    if Path(name).suffix.casefold() in SENSITIVE_SUFFIXES:
        return True

    if name.startswith("terraform.tfstate"):
        return True

    if name.endswith((".secret", ".secrets", ".credentials")):
        return True

    return False


STOP_WORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "then",
    "into", "when", "where", "what", "how", "are", "was", "were",
    "will", "would", "should", "could", "can", "you", "your",
    "project", "file", "files", "make", "implement", "update",
})

# Prefer likely source, documentation and configuration files when the
# bounded content-ranking window must be selected from a large repository.
CONTENT_PRIORITY_SUFFIXES = {
    ".py": 0, ".pyi": 0, ".js": 0, ".jsx": 0, ".ts": 0, ".tsx": 0,
    ".rs": 0, ".go": 0, ".java": 0, ".cs": 0, ".cpp": 0, ".h": 0,
    ".c": 0, ".hpp": 0, ".verse": 0, ".vue": 0, ".svelte": 0,
    ".md": 1, ".rst": 1, ".txt": 1,
    ".json": 2, ".yaml": 2, ".yml": 2, ".toml": 2, ".ini": 2,
    ".cfg": 2, ".xml": 2,
}


@dataclass(frozen=True)
class RetrievedFile:
    path: Path
    relative_path: str
    content: str
    size_bytes: int


@dataclass(frozen=True)
class RetrievalLimits:
    max_files: int = 12
    max_file_bytes: int = 64 * 1024
    max_total_bytes: int = 256 * 1024
    max_scanned_files: int = 5000
    max_ranking_candidates: int = 48
    max_ranking_bytes: int = 1024 * 1024

    def __post_init__(self) -> None:
        if min(
            self.max_files,
            self.max_file_bytes,
            self.max_total_bytes,
            self.max_scanned_files,
            self.max_ranking_candidates,
            self.max_ranking_bytes,
        ) <= 0:
            raise ValueError("All retrieval limits must be positive.")


class RepositoryRetriever:
    """Bounded, deterministic retrieval from a pinned project source root."""

    def __init__(
        self,
        limits: RetrievalLimits | None = None,
        *,
        file_cache: RepositoryFileCache | None = None,
    ) -> None:
        self.limits = limits or RetrievalLimits()
        self.file_cache = file_cache or RepositoryFileCache()

    def retrieve_with_metrics(
        self,
        request: ContextRequest,
        runtime: ProjectRuntime,
    ) -> tuple[tuple[RetrievedFile, ...], ContextRetrievalMetrics]:
        """Retrieve files and return diagnostics scoped to this request."""
        files = tuple(self.iter_retrieve(request, runtime))
        root = runtime.config.source_root.resolve()

        requested: list[str] = []
        seen: set[str] = set()
        for raw_path in request.requested_paths:
            candidate = Path(raw_path)
            if candidate.is_absolute() or ".." in candidate.parts:
                continue
            key = candidate.as_posix().casefold()
            if key not in seen:
                seen.add(key)
                requested.append(key)

        found = 0
        for key in requested:
            try:
                resolved = (root / key).resolve(strict=True)
                resolved.relative_to(root)
                if resolved.is_file():
                    found += 1
            except (OSError, RuntimeError, ValueError):
                continue

        retrieved_paths = {item.relative_path.casefold() for item in files}
        retrieved_requested = sum(key in retrieved_paths for key in requested)

        return files, ContextRetrievalMetrics(
            requested_path_count=len(requested),
            requested_paths_found=found,
            requested_paths_retrieved=retrieved_requested,
            retrieved_file_count=len(files),
            retrieved_bytes=sum(item.size_bytes for item in files),
        )

    def retrieve(
        self,
        request: ContextRequest,
        runtime: ProjectRuntime,
    ) -> tuple[RetrievedFile, ...]:
        """Compatibility API returning all files within the configured limits."""
        return tuple(self.iter_retrieve(request, runtime))

    def iter_retrieve(
        self,
        request: ContextRequest,
        runtime: ProjectRuntime,
    ):
        """Retrieve bounded files ranked by path and content relevance."""
        root = runtime.config.source_root.resolve()
        candidates: list[Path] = []
        seen: set[Path] = set()

        def add_candidate(candidate: Path) -> None:
            try:
                resolved = candidate.resolve(strict=True)
                relative = resolved.relative_to(root)
            except (OSError, RuntimeError, ValueError):
                return
            if not resolved.is_file() or resolved in seen:
                return
            if (
                any(part in SKIP_DIRECTORIES for part in relative.parts)
                or _is_sensitive_file(relative)
            ):
                return
            try:
                if resolved.stat().st_size > self.limits.max_file_bytes:
                    return
            except OSError:
                return
            seen.add(resolved)
            candidates.append(resolved)

        for relative in request.requested_paths:
            candidate = Path(relative)
            if candidate.is_absolute() or ".." in candidate.parts:
                continue
            add_candidate(root / candidate)
            if len(candidates) >= self.limits.max_files:
                break

        if len(candidates) < self.limits.max_files:
            terms = self._terms(
                request.task_description + " " + " ".join(request.context_requirements)
            )
            if terms:
                discovered = []
                scanned = 0

                for directory, dirnames, filenames in os.walk(root):
                    dirnames[:] = sorted(
                        name for name in dirnames
                        if name not in SKIP_DIRECTORIES and not name.startswith(".")
                    )
                    for filename in filenames:
                        scanned += 1
                        if scanned > self.limits.max_scanned_files:
                            break
                        candidate = Path(directory) / filename
                        try:
                            resolved = candidate.resolve(strict=True)
                            relative = resolved.relative_to(root).as_posix()
                            if (
                                not resolved.is_file()
                                or resolved in seen
                                or any(
                                    part in SKIP_DIRECTORIES
                                    for part in Path(relative).parts
                                )
                                or _is_sensitive_file(Path(relative))
                                or resolved.stat().st_size > self.limits.max_file_bytes
                            ):
                                continue
                        except (OSError, RuntimeError, ValueError):
                            continue
                        score = len(
                            terms & self._terms(relative.replace("/", " "))
                        )
                        discovered.append((score, relative, resolved))
                    if scanned > self.limits.max_scanned_files:
                        break

                discovered.sort(
                    key=lambda item: (
                        -item[0],
                        CONTENT_PRIORITY_SUFFIXES.get(item[2].suffix.casefold(), 3),
                        item[1].casefold(),
                    )
                )
                ranked = []
                ranking_bytes = 0

                for path_score, relative, candidate in discovered[
                    :self.limits.max_ranking_candidates
                ]:
                    remaining = self.limits.max_ranking_bytes - ranking_bytes
                    if remaining <= 0:
                        break
                    cached = self.file_cache.read(
                        candidate,
                        root,
                        max_file_bytes=min(self.limits.max_file_bytes, remaining),
                    )
                    if cached is None:
                        continue
                    content, size = cached
                    ranking_bytes += size
                    content_score = self._relevance_score(terms, content)
                    relevance_score = path_score * 5 + content_score * 2
                    if relevance_score <= 0:
                        continue
                    ranked.append((
                        relevance_score,
                        path_score,
                        content_score,
                        relative,
                        candidate,
                    ))

                # Progressive relevance ranking: strong path matches lead,
                # then content matches and repeated term evidence.
                ranked.sort(
                    key=lambda item: (
                        -item[0],
                        -item[1],
                        -item[2],
                        item[3].casefold(),
                    )
                )
                for _, _, _, _, candidate in ranked:
                    if len(candidates) >= self.limits.max_files:
                        break
                    add_candidate(candidate)

        total_bytes = 0
        yielded_files = 0
        for path in candidates:
            if yielded_files >= self.limits.max_files:
                break
            remaining = self.limits.max_total_bytes - total_bytes
            if remaining <= 0:
                break
            cached = self.file_cache.read(
                path,
                root,
                max_file_bytes=min(self.limits.max_file_bytes, remaining),
            )
            if cached is None:
                continue
            content, size = cached
            if total_bytes + size > self.limits.max_total_bytes:
                continue
            yield RetrievedFile(
                path=path,
                relative_path=path.relative_to(root).as_posix(),
                content=content,
                size_bytes=size,
            )
            total_bytes += size
            yielded_files += 1

    @staticmethod
    def _relevance_score(terms: set[str], content: str) -> int:
        """Score distinct matches and bounded term frequency."""
        if not terms:
            return 0
        words = re.findall(r"[a-zA-Z0-9_]{3,}", content.casefold())
        counts: dict[str, int] = {}
        for word in words:
            if word in terms:
                counts[word] = counts.get(word, 0) + 1
        distinct_matches = len(counts)
        frequency = sum(min(count, 3) for count in counts.values())
        return distinct_matches * 3 + min(frequency, 12)

    @staticmethod
    def _terms(value: str) -> set[str]:
        return {
            term
            for term in re.findall(r"[a-zA-Z0-9_]{3,}", value.casefold())
            if term not in STOP_WORDS
        }
