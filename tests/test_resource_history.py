import json

import pytest

from core.resources.history import (
    ResourceLockHistory,
    ResourceLockHistoryError,
)


def test_prepare_and_commit_history_entry(tmp_path):
    history = ResourceLockHistory(tmp_path / "history")
    before = b"# original lock\nresources: []\n"
    after = b"# updated lock\nresources: [updated]\n"

    entry = history.prepare_transition(
        before,
        after,
        operation="activate",
        summary=({"resource_id": "workflow.example"},),
    )

    assert entry.status == "prepared"
    assert history.read_snapshot(entry.history_id, after=False) == before
    assert history.read_snapshot(entry.history_id, after=True) == after

    committed = history.mark_committed(entry.history_id)
    assert committed.status == "committed"
    assert history.get_entry(entry.history_id).status == "committed"


def test_history_detects_snapshot_corruption(tmp_path):
    history = ResourceLockHistory(tmp_path / "history")
    entry = history.prepare_transition(
        b"before",
        b"after",
        operation="activate",
    )

    (tmp_path / "history" / entry.history_id / "before.yaml").write_bytes(
        b"tampered"
    )

    with pytest.raises(ResourceLockHistoryError, match="checksum"):
        history.get_entry(entry.history_id)


def test_history_lists_entries_in_timestamp_order(tmp_path):
    history = ResourceLockHistory(tmp_path / "history")
    first = history.prepare_transition(b"a", b"b", operation="activate")
    second = history.prepare_transition(
        b"b", b"c",
        operation="rollback",
        parent_history_id=first.history_id,
    )

    entries = history.list_entries()

    assert {entry.history_id for entry in entries} == {
        first.history_id, second.history_id
    }
    assert all(entry.status == "prepared" for entry in entries)


def test_history_rejects_invalid_ids_and_operations(tmp_path):
    history = ResourceLockHistory(tmp_path / "history")

    with pytest.raises(ResourceLockHistoryError, match="history ID"):
        history.get_entry("../outside")

    with pytest.raises(ResourceLockHistoryError, match="operation"):
        history.prepare_transition(b"a", b"b", operation="delete")


def test_history_rejects_malformed_record_fields(tmp_path):
    history = ResourceLockHistory(tmp_path / "history")
    entry = history.prepare_transition(b"before", b"after", operation="activate")

    path = tmp_path / "history" / entry.history_id / "record.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["unexpected"] = True
    path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(ResourceLockHistoryError, match="record fields"):
        history.get_entry(entry.history_id)


def test_history_rejects_invalid_commit_marker(tmp_path):
    history = ResourceLockHistory(tmp_path / "history")
    entry = history.prepare_transition(b"before", b"after", operation="activate")
    history.mark_committed(entry.history_id)

    path = tmp_path / "history" / entry.history_id / "committed.json"
    marker = json.loads(path.read_text(encoding="utf-8"))
    marker["committed_at"] = "not-a-timestamp"
    path.write_text(json.dumps(marker), encoding="utf-8")

    with pytest.raises(ResourceLockHistoryError, match="timestamp"):
        history.get_entry(entry.history_id)


def test_history_rejects_symlinked_snapshot(tmp_path):
    history = ResourceLockHistory(tmp_path / "history")
    entry = history.prepare_transition(b"before", b"after", operation="activate")

    directory = tmp_path / "history" / entry.history_id
    snapshot = directory / "before.yaml"
    external = tmp_path / "external-snapshot.yaml"
    external.write_bytes(b"before")
    snapshot.unlink()

    try:
        snapshot.symlink_to(external)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")

    with pytest.raises(ResourceLockHistoryError, match="regular file"):
        history.get_entry(entry.history_id)

def test_history_marks_prepared_entry_abandoned(tmp_path):
    history = ResourceLockHistory(tmp_path / "history")
    entry = history.prepare_transition(b"before", b"after", operation="activate")

    abandoned = history.mark_abandoned(entry.history_id)

    assert abandoned.status == "abandoned"
    assert history.get_entry(entry.history_id).status == "abandoned"
    assert history.mark_abandoned(entry.history_id).status == "abandoned"
    assert history.read_snapshot(entry.history_id, after=False) == b"before"
    assert history.read_snapshot(entry.history_id, after=True) == b"after"


def test_history_cannot_abandon_committed_entry(tmp_path):
    history = ResourceLockHistory(tmp_path / "history")
    entry = history.prepare_transition(b"before", b"after", operation="activate")
    history.mark_committed(entry.history_id)

    with pytest.raises(ResourceLockHistoryError, match="committed"):
        history.mark_abandoned(entry.history_id)

    assert not (
        tmp_path / "history" / entry.history_id / "resolution.json"
    ).exists()


def test_history_rejects_conflicting_terminal_markers(tmp_path):
    history = ResourceLockHistory(tmp_path / "history")
    entry = history.prepare_transition(b"before", b"after", operation="activate")
    history.mark_committed(entry.history_id)

    resolution = {
        "history_id": entry.history_id,
        "resolution": "abandoned",
        "resolved_at": "2026-12-12T00:00:00+00:00",
    }
    path = tmp_path / "history" / entry.history_id / "resolution.json"
    path.write_text(json.dumps(resolution), encoding="utf-8")

    with pytest.raises(ResourceLockHistoryError, match="Conflicting"):
        history.get_entry(entry.history_id)


def test_history_rejects_malformed_resolution_marker(tmp_path):
    history = ResourceLockHistory(tmp_path / "history")
    entry = history.prepare_transition(b"before", b"after", operation="activate")
    history.mark_abandoned(entry.history_id)

    path = tmp_path / "history" / entry.history_id / "resolution.json"
    marker = json.loads(path.read_text(encoding="utf-8"))
    marker["resolution"] = "committed"
    path.write_text(json.dumps(marker), encoding="utf-8")

    with pytest.raises(ResourceLockHistoryError, match="Unsupported"):
        history.get_entry(entry.history_id)



def test_history_rejects_symlinked_project_history_parent(tmp_path):
    external = tmp_path / "external"
    external.mkdir()

    project_metadata = tmp_path / "project" / ".frankenstein"
    project_metadata.mkdir(parents=True)

    try:
        (project_metadata / "history").symlink_to(
            external, target_is_directory=True
        )
    except (OSError, NotImplementedError):
        pytest.skip("Directory symlinks are unavailable.")

    history = ResourceLockHistory(
        project_metadata / "history" / "resource-lock"
    )

    with pytest.raises(ResourceLockHistoryError):
        history.prepare_transition(
            b"before",
            b"after",
            operation="activate",
        )

def test_history_rejects_symlinked_project_checkout_parent(tmp_path):
    external_checkout = tmp_path / "external-checkout"
    (external_checkout / ".frankenstein").mkdir(parents=True)

    project_link = tmp_path / "project-link"

    try:
        project_link.symlink_to(
            external_checkout,
            target_is_directory=True,
        )
    except (OSError, NotImplementedError):
        pytest.skip("Directory symlinks are unavailable.")

    history = ResourceLockHistory(
        project_link / ".frankenstein" / "history" / "resource-lock"
    )

    with pytest.raises(ResourceLockHistoryError):
        history.prepare_transition(
            b"before",
            b"after",
            operation="activate",
        )

    assert not (
        external_checkout / ".frankenstein" / "history"
    ).exists()