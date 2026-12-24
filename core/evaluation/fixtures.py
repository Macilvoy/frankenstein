from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
from types import MappingProxyType
from typing import Callable, Iterable

from core.evaluation.contracts import EvaluationExperiment, EvaluationWorkload


_MAX_FIXTURE_JSON_BYTES = 1024 * 1024
_MAX_PROMPT_CHARS = 200_000
_MAX_CONTEXT_BYTES = 2 * 1024 * 1024
_MAX_CONTEXT_FILES = 100
_MAX_FIXTURES = 10000


def _is_link_or_junction(path: Path) -> bool:
    junction_check = getattr(path, "is_junction", None)
    return path.is_symlink() or (callable(junction_check) and junction_check())


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate evaluation fixture JSON keys are not permitted.")
        result[key] = value
    return result


@dataclass(frozen=True, slots=True)
class EvaluationFixture:
    """Local-only executable workload material; never written to evaluation tables."""

    fixture_id: str
    workload_id: str
    dataset_version: str
    prompt: str
    context_files: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        for name in ("fixture_id", "workload_id", "dataset_version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value):
                raise ValueError(f"{name} must be a bounded identifier.")
        if not isinstance(self.prompt, str) or not self.prompt.strip() or len(self.prompt) > _MAX_PROMPT_CHARS:
            raise ValueError("prompt must be non-empty and within the fixture size limit.")
        try:
            self.prompt.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("prompt must contain valid Unicode text.") from exc
        if not isinstance(self.context_files, tuple) or len(self.context_files) > _MAX_CONTEXT_FILES:
            raise ValueError("context_files must be a bounded tuple.")
        seen = set()
        total_bytes = 0
        for item in self.context_files:
            if not isinstance(item, tuple) or len(item) != 2:
                raise ValueError("Each context file must be a (relative_path, content) pair.")
            relative_path, content = item
            path = PurePosixPath(relative_path) if isinstance(relative_path, str) else None
            if (
                path is None or path.is_absolute() or not path.parts
                or any(part in {"", ".", ".."} for part in path.parts)
                or path.as_posix() != relative_path
                or "\\" in relative_path or ":" in relative_path
                or any(ord(char) < 32 or ord(char) == 127 for char in relative_path)
                or relative_path in seen
            ):
                raise ValueError("Context file paths must be unique safe relative POSIX paths.")
            if not isinstance(content, str):
                raise TypeError("Context file content must be UTF-8 text.")
            seen.add(relative_path)
            try:
                total_bytes += len(content.encode("utf-8"))
            except UnicodeEncodeError as exc:
                raise ValueError("Context content must contain valid Unicode text.") from exc
        if total_bytes > _MAX_CONTEXT_BYTES:
            raise ValueError("Total fixture context exceeds the size limit.")

    @property
    def fingerprint(self) -> str:
        payload = {
            "fixture_id": self.fixture_id,
            "workload_id": self.workload_id,
            "dataset_version": self.dataset_version,
            "prompt": self.prompt,
            "context_files": list(self.context_files),
        }
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        return sha256(encoded).hexdigest()


class EvaluationFixtureRegistry:
    """Immutable in-memory registry of local fixtures pinned to workload versions."""

    __slots__ = ("_workloads", "_fixtures", "_by_workload")

    def __setattr__(self, name, value):
        raise AttributeError("Evaluation fixture registry is immutable.")

    def __init__(
        self,
        workloads: Iterable[EvaluationWorkload],
        fixtures: Iterable[EvaluationFixture],
    ) -> None:
        workload_map = {}
        for workload in workloads:
            if not isinstance(workload, EvaluationWorkload):
                raise TypeError("All registered workloads must be EvaluationWorkload values.")
            key = (workload.workload_id, workload.dataset_version)
            if key in workload_map:
                raise ValueError("Workload ID/version references must be unique.")
            workload_map[key] = workload
        fixture_map = {}
        grouped: dict[tuple[str, str], list[EvaluationFixture]] = {}
        for fixture in fixtures:
            if not isinstance(fixture, EvaluationFixture):
                raise TypeError("All fixtures must be EvaluationFixture values.")
            key = (fixture.workload_id, fixture.dataset_version)
            if key not in workload_map:
                raise ValueError("A fixture references an unregistered workload version.")
            if len(fixture_map) >= _MAX_FIXTURES:
                raise ValueError("The fixture registry cannot contain more than 10000 fixtures.")
            if fixture.fixture_id in fixture_map:
                raise ValueError("Fixture identifiers must be unique.")
            fixture_map[fixture.fixture_id] = fixture
            grouped.setdefault(key, []).append(fixture)
        if not fixture_map:
            raise ValueError("At least one executable evaluation fixture is required.")
        object.__setattr__(self, "_workloads", MappingProxyType(workload_map))
        object.__setattr__(self, "_fixtures", MappingProxyType(fixture_map))
        object.__setattr__(self, "_by_workload", MappingProxyType({
            key: tuple(sorted(items, key=lambda item: item.fixture_id))
            for key, items in grouped.items()
        }))

    @property
    def fingerprints(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            (fixture.fixture_id, fixture.fingerprint)
            for fixture in sorted(self._fixtures.values(), key=lambda item: item.fixture_id)
        )

    @property
    def workload_versions(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(self._workloads))

    def get(self, fixture_id: str) -> EvaluationFixture:
        try:
            return self._fixtures[fixture_id]
        except KeyError:
            raise KeyError("Evaluation fixture was not found.") from None

    def select(self, workload: EvaluationWorkload, task_id: str) -> EvaluationFixture:
        if not isinstance(workload, EvaluationWorkload):
            raise TypeError("workload must be an EvaluationWorkload.")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string.")
        key = (workload.workload_id, workload.dataset_version)
        if key not in self._workloads or self._workloads[key] != workload:
            raise ValueError("The requested workload is not registered in this fixture set.")
        choices = self._by_workload.get(key, ())
        if not choices:
            raise KeyError("No executable fixture is registered for this workload version.")
        selector = int.from_bytes(sha256(task_id.encode("utf-8")).digest()[:8], "big")
        return choices[selector % len(choices)]


def load_evaluation_fixtures(
    directory: str | Path,
    workloads: Iterable[EvaluationWorkload],
) -> EvaluationFixtureRegistry:
    """Load bounded local JSON fixtures without persisting prompt/context content."""
    root = Path(directory)
    if _is_link_or_junction(root) or not root.is_dir():
        raise ValueError("The evaluation fixture directory must be a real existing directory.")
    root = root.resolve(strict=True)
    workload_snapshot = tuple(workloads)
    workload_map = {
        (item.workload_id, item.dataset_version): item for item in workload_snapshot
    }
    fixtures = []
    fixture_paths = sorted(root.glob("*.json"))
    if len(fixture_paths) > _MAX_FIXTURES:
        raise ValueError("The fixture directory contains too many fixture definitions.")
    for fixture_path in fixture_paths:
        if _is_link_or_junction(fixture_path) or not fixture_path.is_file():
            raise ValueError("Fixture entries must be regular non-symlink files.")
        if fixture_path.stat().st_size > _MAX_FIXTURE_JSON_BYTES:
            raise ValueError("An evaluation fixture JSON file exceeds the size limit.")
        try:
            payload = json.loads(
                fixture_path.read_text(encoding="utf-8"),
                object_pairs_hook=_reject_duplicate_keys,
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("An evaluation fixture file is unreadable or invalid JSON.") from exc
        if not isinstance(payload, dict) or set(payload) != {
            "fixture_id", "workload_id", "dataset_version", "prompt", "context_files",
        }:
            raise ValueError("Fixture JSON must contain exactly the supported fields.")
        if any(
            not isinstance(payload[name], str)
            for name in ("fixture_id", "workload_id", "dataset_version", "prompt")
        ):
            raise ValueError("Fixture identifiers and prompt must be strings.")
        workload_key = (payload["workload_id"], payload["dataset_version"])
        if workload_key not in workload_map:
            raise ValueError("Fixture JSON references an unknown workload version.")
        context_paths = payload["context_files"]
        if not isinstance(context_paths, list) or len(context_paths) > _MAX_CONTEXT_FILES:
            raise ValueError("context_files must be a bounded JSON array.")
        context = []
        total_bytes = 0
        for relative in context_paths:
            if not isinstance(relative, str):
                raise ValueError("Context file references must be strings.")
            pure = PurePosixPath(relative)
            if (
                pure.is_absolute() or not pure.parts
                or any(part in {"", ".", ".."} for part in pure.parts)
                or pure.as_posix() != relative
                or "\\" in relative or ":" in relative
                or any(ord(char) < 32 or ord(char) == 127 for char in relative)
            ):
                raise ValueError("Context file references must remain inside the fixture directory.")
            candidate = root.joinpath(*pure.parts)
            current = root
            for part in pure.parts:
                current = current / part
                if _is_link_or_junction(current):
                    raise ValueError("Symlinked fixture context files are not permitted.")
            resolved = candidate.resolve(strict=True)
            if not resolved.is_relative_to(root) or not resolved.is_file():
                raise ValueError("Fixture context file must be a regular file within the fixture directory.")
            size = resolved.stat().st_size
            if size < 0 or size > _MAX_CONTEXT_BYTES - total_bytes:
                raise ValueError("Total fixture context exceeds the size limit.")
            data = resolved.read_bytes()
            if len(data) != size:
                raise ValueError("Fixture context changed while it was being loaded.")
            total_bytes += size
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("Fixture context files must contain UTF-8 text.") from exc
            context.append((relative, text))
        fixtures.append(EvaluationFixture(
            fixture_id=payload["fixture_id"],
            workload_id=payload["workload_id"],
            dataset_version=payload["dataset_version"],
            prompt=payload["prompt"],
            context_files=tuple(context),
        ))
    return EvaluationFixtureRegistry(workload_snapshot, fixtures)


class FixtureEvaluationExecutor:
    """Bind a fixture registry to an injected native-harness execution callback."""

    __slots__ = ("_registry", "_executor")

    def __setattr__(self, name, value):
        raise AttributeError("Fixture evaluation executor is immutable.")

    def __init__(
        self,
        registry: EvaluationFixtureRegistry,
        executor: Callable[[EvaluationFixture, str, str, str], object],
    ) -> None:
        if not isinstance(registry, EvaluationFixtureRegistry):
            raise TypeError("registry must be an EvaluationFixtureRegistry.")
        if not callable(executor):
            raise TypeError("executor must be callable.")
        object.__setattr__(self, "_registry", registry)
        object.__setattr__(self, "_executor", executor)

    def validate_experiment(self, experiment: EvaluationExperiment) -> None:
        if not isinstance(experiment, EvaluationExperiment):
            raise TypeError("experiment must be an EvaluationExperiment.")
        if tuple(sorted(experiment.workload_versions)) != self._registry.workload_versions:
            raise ValueError("The fixture registry workload versions must exactly match the experiment.")
        if tuple(sorted(experiment.fixture_fingerprints)) != self._registry.fingerprints:
            raise ValueError("The experiment must pin every executable fixture fingerprint exactly.")

    def __call__(
        self,
        workload: EvaluationWorkload,
        variant: str,
        task_id: str,
        run_id: str,
    ):
        fixture = self._registry.select(workload, task_id)
        return self._executor(fixture, variant, task_id, run_id)
