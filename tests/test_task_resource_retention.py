from __future__ import annotations

import hashlib
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from core.orchestrator.models import TaskResourceReference
from core.orchestrator.repositories import PostgresTaskRepository, RepositoryError
from core.resources.task_store import TaskResourceStore


class _Cursor:
    def __init__(self, rows, database):
        self.rows = rows
        self.database = database

    def execute(self, query, params=None):
        self.database.last_query = query

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _Connection:
    def __init__(self, rows, database):
        self.cursor_instance = _Cursor(rows, database)

    def cursor(self):
        return self.cursor_instance

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _Database:
    settings = SimpleNamespace(schema="public")

    def __init__(self, rows):
        self.rows = rows
        self.purposes = []
        self.last_query = None

    @contextmanager
    def connect(self, *, purpose):
        self.purposes.append(purpose)
        yield _Connection(self.rows, self)


def _pin():
    content = "Pinned task resource."
    return {
        "id": "task.workflow",
        "type": "workflow",
        "version": "1.0.0",
        "checksum": hashlib.sha256(content.encode()).hexdigest(),
    }


def _repository(rows):
    database = _Database(rows)
    return PostgresTaskRepository(database), database


def test_task_resource_reference_inventory_returns_only_task_ids_and_pins():
    repository, database = _repository([
        ("task-001", {
            "request": "private task description",
            "task_resources": [_pin()],
        }),
        ("task-002", {
            "request": "another private description",
            "task_resources": [],
        }),
    ])

    result = repository.list_task_resource_references()

    assert result == (
        ("task-001", (TaskResourceReference(**_pin()),)),
        ("task-002", ()),
    )
    assert database.purposes == ["task.resource.retention.inventory"]
    assert "private" not in repr(result)
    normalized_query = " ".join(database.last_query.lower().split())
    assert "select id, request from" in normalized_query
    assert "where" not in normalized_query
    assert "status" not in normalized_query


def test_task_resource_reference_inventory_keeps_parent_and_child_pins_separate():
    parent_content = "Parent workflow."
    child_content = "Child instruction."
    parent_pin = {
        "id": "parent.workflow",
        "type": "workflow",
        "version": "1.0.0",
        "checksum": hashlib.sha256(parent_content.encode()).hexdigest(),
    }
    child_pin = {
        "id": "child.instructions",
        "type": "instruction",
        "version": "2.0.0",
        "checksum": hashlib.sha256(child_content.encode()).hexdigest(),
    }
    repository, _ = _repository([
        ("parent-task", {"request": "parent", "task_resources": [parent_pin]}),
        ("child-task", {"request": "child", "task_resources": [child_pin]}),
    ])

    result = repository.list_task_resource_references()

    assert result == (
        ("parent-task", (TaskResourceReference(**parent_pin),)),
        ("child-task", (TaskResourceReference(**child_pin),)),
    )


def test_task_resource_reference_inventory_fails_closed_on_malformed_request():
    repository, _ = _repository([("task-001", {"task_resources": "not-a-list"})])

    with pytest.raises(RepositoryError, match="inventory failed"):
        repository.list_task_resource_references()


def test_task_resource_reference_inventory_fails_closed_on_invalid_pin():
    repository, _ = _repository([("task-001", {
        "request": "private",
        "task_resources": [{"id": "bad", "type": "unknown", "version": "1", "checksum": "x"}],
    })])

    with pytest.raises(RepositoryError, match="inventory failed"):
        repository.list_task_resource_references()



def _store_reference(content="Unreferenced content."):
    return TaskResourceReference(
        id="task.instructions",
        type="instruction",
        version="1.0.0",
        checksum=hashlib.sha256(content.encode()).hexdigest(),
    )


def test_task_store_inventory_reports_valid_unreferenced_package(tmp_path):
    store = TaskResourceStore(tmp_path / "store")
    reference = _store_reference()
    store.install("task-001", reference, "Unreferenced content.")

    orphaned, problems = store.scan_inventory(())

    assert orphaned == (("task-001", reference),)
    assert problems == ()


def test_task_store_inventory_reports_replaced_version_as_unreferenced(tmp_path):
    store = TaskResourceStore(tmp_path / "store")
    old_content = "Previously pinned workflow."
    new_content = "Replacement workflow."
    old_reference = TaskResourceReference(
        id="task.workflow",
        type="workflow",
        version="1.0.0",
        checksum=hashlib.sha256(old_content.encode()).hexdigest(),
    )
    new_reference = TaskResourceReference(
        id="task.workflow",
        type="workflow",
        version="2.0.0",
        checksum=hashlib.sha256(new_content.encode()).hexdigest(),
    )
    store.install("task-001", old_reference, old_content)
    store.install("task-001", new_reference, new_content)

    orphaned, problems = store.scan_inventory(
        (("task-001", new_reference),)
    )

    assert orphaned == (("task-001", old_reference),)
    assert problems == ()
    assert store.resolve("task-001", new_reference).content == new_content


def test_task_store_inventory_detects_unresolved_staging_directory(tmp_path):
    store = TaskResourceStore(tmp_path / "store")
    staging = (
        store.root / "task-001" / "instructions" / "task.instructions" / ".staging-partial"
    )
    staging.mkdir(parents=True)

    orphaned, problems = store.scan_inventory(())

    assert orphaned == ()
    assert any("staging" in problem.lower() for problem in problems)


def test_task_store_inventory_detects_malformed_package_directory(tmp_path):
    store = TaskResourceStore(tmp_path / "store")
    package = store.root / "task-001" / "instructions" / "task.instructions" / "1.0.0"
    package.mkdir(parents=True)
    (package / "unexpected.txt").write_text("not a package", encoding="utf-8")

    orphaned, problems = store.scan_inventory(())

    assert orphaned == ()
    assert any("missing or unexpected files" in problem for problem in problems)


def test_task_store_inventory_detects_tampered_package_content(tmp_path):
    store = TaskResourceStore(tmp_path / "store")
    reference = _store_reference()
    installed = store.install("task-001", reference, "Unreferenced content.")
    installed.content_path.write_text("tampered", encoding="utf-8")

    orphaned, problems = store.scan_inventory(())

    assert orphaned == ()
    assert any("checksum mismatch" in problem.lower() for problem in problems)


def test_task_store_inventory_detects_symlinked_package_file(tmp_path):
    store = TaskResourceStore(tmp_path / "store")
    reference = _store_reference()
    installed = store.install("task-001", reference, "Unreferenced content.")
    content_path = installed.content_path
    original = content_path.read_text(encoding="utf-8")
    content_path.unlink()
    outside = tmp_path / "outside.md"
    outside.write_text(original, encoding="utf-8")
    try:
        content_path.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is not permitted in this environment.")

    orphaned, problems = store.scan_inventory(())

    assert orphaned == ()
    assert any("unsafe file" in problem.lower() for problem in problems)


def test_task_store_inventory_accepts_empty_store(tmp_path):
    store = TaskResourceStore(tmp_path / "store")

    orphaned, problems = store.scan_inventory(())

    assert orphaned == ()
    assert problems == ()
