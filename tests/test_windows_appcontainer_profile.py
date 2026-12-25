from __future__ import annotations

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

    def create_profile(self, name):
        self.created.append(name)
        if self.error:
            raise self.error
        return self.sid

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
