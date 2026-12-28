from __future__ import annotations

import os

import pytest

from integrations.windows_appcontainer_profile import (
    WindowsAppContainerProfile,
    WindowsAppContainerProfileError,
)


class FakeProfileApi:
    def __init__(self, sid="S-1-15-2-123-456", error=None):
        self.sid = sid
        self.error = error
        self.created = []
        self.deleted = []
        self.task_created = []
        self.folder_path = os.path.abspath("AppContainerLocalState")

    def create_profile(self, name):
        self.created.append(name)
        if self.error:
            raise self.error
        return self.sid

    def create_or_open_profile(self, name):
        self.task_created.append(name)
        if self.error:
            raise self.error
        return self.sid

    def get_appcontainer_folder_path(self, package_sid):
        assert package_sid == self.sid
        return self.folder_path

    def delete_profile(self, name):
        self.deleted.append(name)


def test_profile_uses_execution_scoped_name_and_deletes_once():
    api = FakeProfileApi()
    profile = WindowsAppContainerProfile.create("a" * 32, api=api)
    assert profile.name == "frankenstein-" + "a" * 32
    assert profile.package_sid == api.sid
    profile.close()
    profile.close()
    assert api.created == [profile.name]
    assert api.deleted == [profile.name]


@pytest.mark.parametrize("execution_id", ["../bad", "A" * 32, "short", None])
def test_profile_rejects_invalid_execution_id_before_native_creation(execution_id):
    api = FakeProfileApi()
    with pytest.raises(WindowsAppContainerProfileError):
        WindowsAppContainerProfile.create(execution_id, api=api)
    assert api.created == []


def test_profile_rejects_invalid_sid_and_attempts_cleanup():
    api = FakeProfileApi(sid="S-1-5-21-1")
    with pytest.raises(WindowsAppContainerProfileError, match="package SID"):
        WindowsAppContainerProfile.create("b" * 32, api=api)
    assert api.deleted == ["frankenstein-" + "b" * 32]


def test_existing_profile_collision_fails_closed():
    api = FakeProfileApi(error=WindowsAppContainerProfileError("already exists"))
    with pytest.raises(WindowsAppContainerProfileError, match="already exists"):
        WindowsAppContainerProfile.create("c" * 32, api=api)
    assert api.deleted == []



def test_task_profile_is_stable_and_retained_until_explicit_delete():
    api = FakeProfileApi()
    task_id = "task-123"
    profile = WindowsAppContainerProfile.create_for_task(task_id, api=api)

    assert profile.name.startswith("frankenstein-task-")
    assert len(profile.name.rsplit("-", 1)[-1]) == 32
    assert profile.package_sid == api.sid
    assert profile.local_app_data_path == api.folder_path

    profile.close()
    profile.close()
    assert api.task_created == [profile.name]
    assert api.deleted == []

    WindowsAppContainerProfile.delete_for_task(task_id, api=api)
    assert api.deleted == [profile.name]


@pytest.mark.parametrize("task_id", ["", "../bad", "x" * 257, None])
def test_task_profile_rejects_invalid_task_id_before_native_creation(task_id):
    api = FakeProfileApi()
    with pytest.raises(WindowsAppContainerProfileError):
        WindowsAppContainerProfile.create_for_task(task_id, api=api)
    assert api.task_created == []
