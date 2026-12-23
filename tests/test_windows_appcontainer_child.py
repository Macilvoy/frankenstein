from __future__ import annotations

from integrations.windows_appcontainer_child import WindowsAppContainerChildProcess


class FakeProfile:
    name = "frankenstein-" + "a" * 32
    package_sid = "S-1-15-2-123-456"

    def __init__(self, events):
        self.events = events

    def close(self):
        self.events.append("profile-close")


class FakeChild:
    pid = 42
    job_handle = 77
    stdout = object()
    stderr = object()
    resumed = False

    def __init__(self, events):
        self.events = events

    def close(self):
        self.events.append("child-close")

    def resume(self):
        self.events.append("resume")

    def poll_exit_code(self):
        return None

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        return 0

    def cancel(self):
        return 0


def test_appcontainer_child_passes_package_sid_and_deletes_profile_after_child():
    events = []
    profile = FakeProfile(events)
    child = FakeChild(events)
    calls = {}

    def profile_factory(execution_id):
        calls["execution_id"] = execution_id
        return profile

    def child_factory(command, *, cwd, environment, appcontainer_sid):
        calls["child"] = (command, cwd, dict(environment), appcontainer_sid)
        return child

    wrapped = WindowsAppContainerChildProcess.create_suspended(
        ["harness.exe"], cwd="C:/work", environment={"A": "B"},
        execution_id="a" * 32,
        profile_factory=profile_factory, child_factory=child_factory,
    )
    assert wrapped.pid == 42
    assert wrapped.job_handle == 77
    assert wrapped.package_sid == profile.package_sid
    assert calls["execution_id"] == "a" * 32
    assert calls["child"][3] == profile.package_sid
    wrapped.resume()
    wrapped.close()
    wrapped.close()
    assert events == ["resume", "child-close", "profile-close"]


def test_profile_is_closed_if_child_creation_fails():
    events = []
    profile = FakeProfile(events)

    def fail_child(*args, **kwargs):
        raise OSError("create failed")

    try:
        WindowsAppContainerChildProcess.create_suspended(
            ["harness.exe"], cwd="C:/work", environment={},
            execution_id="a" * 32,
            profile_factory=lambda _execution_id: profile,
            child_factory=fail_child,
        )
    except OSError as exc:
        assert str(exc) == "create failed"
    else:
        raise AssertionError("expected child creation failure")
    assert events == ["profile-close"]


def test_profile_is_retained_when_child_teardown_is_uncertain():
    events = []
    profile = FakeProfile(events)

    class UncertainChild(FakeChild):
        def close(self):
            events.append("child-close")
            raise OSError("job close uncertain")

    wrapped = WindowsAppContainerChildProcess(profile, UncertainChild(events))
    try:
        wrapped.close()
    except OSError:
        pass
    else:
        raise AssertionError("expected teardown failure")
    assert events == ["child-close"]
