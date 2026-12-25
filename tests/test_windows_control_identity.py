from __future__ import annotations

from datetime import timedelta

import pytest

from integrations.windows_control_identity import WindowsProcessTokenPrincipalProvider


def test_windows_process_token_provider_mints_short_lived_sid_principal():
    provider = WindowsProcessTokenPrincipalProvider(
        sid_resolver=lambda: "S-1-5-21-100",
        assertion_lifetime=timedelta(seconds=30),
    )

    principal = provider.resolve_current_principal()

    assert principal.issuer == "windows-local-process-token"
    assert principal.subject == "sid:S-1-5-21-100"
    assert principal.provider_id == "windows-process-token"
    assert principal.authentication_method == "windows-process-access-token"
    assert principal.assurance_level == "local-process-token"
    assert timedelta(0) < principal.expires_at - principal.authenticated_at <= timedelta(seconds=30)


@pytest.mark.parametrize("sid", [
    "", "operator", "S-2-5-18", "S-1-5", "S-1-not-a-sid", "S-1-" + "1" * 200,
    "S-1-5-4294967296", "S-1-281474976710656", "S-1-5-01",
    "S-1-5-" + "-".join(["1"] * 16),
])
def test_windows_process_token_provider_rejects_invalid_sid(sid):
    provider = WindowsProcessTokenPrincipalProvider(sid_resolver=lambda: sid)
    with pytest.raises(ValueError):
        provider.resolve_current_principal()


@pytest.mark.parametrize("lifetime", [timedelta(0), timedelta(seconds=-1), timedelta(minutes=6)])
def test_windows_process_token_provider_rejects_unsafe_assertion_lifetime(lifetime):
    with pytest.raises(ValueError):
        WindowsProcessTokenPrincipalProvider(
            sid_resolver=lambda: "S-1-5-21-100",
            assertion_lifetime=lifetime,
        )


def test_native_sid_resolver_uses_correct_windows_api_libraries_and_releases_handles(monkeypatch):
    import ctypes
    from types import SimpleNamespace

    import integrations.windows_control_identity as identity

    calls = {"close": 0, "free": 0, "open": 0, "query": 0}
    sid_storage = ctypes.create_string_buffer(16)
    sid_text_storage = ctypes.create_unicode_buffer("S-1-5-21-100")

    class Function:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    def open_token(process, access, output):
        calls["open"] += 1
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(456)
        return 1

    def token_info(token, info_class, buffer, length, required):
        calls["query"] += 1
        ctypes.cast(required, ctypes.POINTER(ctypes.c_uint32))[0] = 16
        if buffer is None:
            return 0
        record = ctypes.cast(buffer, ctypes.POINTER(identity._TokenUser)).contents
        record.user.sid = ctypes.cast(sid_storage, ctypes.c_void_p).value
        return 1

    def convert_sid(sid, output):
        ctypes.cast(output, ctypes.POINTER(ctypes.c_wchar_p))[0] = ctypes.cast(
            sid_text_storage, ctypes.c_wchar_p,
        )
        return 1

    kernel32 = SimpleNamespace(
        GetCurrentProcess=Function(lambda: 123),
        CloseHandle=Function(lambda token: calls.__setitem__("close", calls["close"] + 1) or 1),
        LocalFree=Function(lambda pointer: calls.__setitem__("free", calls["free"] + 1) or None),
    )
    advapi32 = SimpleNamespace(
        OpenProcessToken=Function(open_token),
        GetTokenInformation=Function(token_info),
        ConvertSidToStringSidW=Function(convert_sid),
    )
    monkeypatch.setattr(identity, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: {
        "kernel32": kernel32, "advapi32": advapi32,
    }[name], raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 122, raising=False)

    assert identity._resolve_current_process_user_sid() == "S-1-5-21-100"
    assert calls == {"close": 1, "free": 1, "open": 1, "query": 2}


def test_native_sid_resolver_fails_closed_outside_windows(monkeypatch):
    import integrations.windows_control_identity as identity

    monkeypatch.setattr(identity, "os", type("OS", (), {"name": "posix"})())
    with pytest.raises(OSError, match="available only on Windows"):
        identity._resolve_current_process_user_sid()


def test_native_sid_resolver_closes_process_token_when_token_query_fails(monkeypatch):
    import ctypes
    from types import SimpleNamespace

    import integrations.windows_control_identity as identity

    calls = {"close": 0}

    class Function:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    def open_token(process, access, output):
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(789)
        return 1

    def token_info(token, info_class, buffer, length, required):
        ctypes.cast(required, ctypes.POINTER(ctypes.c_uint32))[0] = 16
        return 0

    kernel32 = SimpleNamespace(
        GetCurrentProcess=Function(lambda: 123),
        CloseHandle=Function(lambda token: calls.__setitem__("close", calls["close"] + 1) or 1),
        LocalFree=Function(lambda pointer: None),
    )
    advapi32 = SimpleNamespace(
        OpenProcessToken=Function(open_token),
        GetTokenInformation=Function(token_info),
        ConvertSidToStringSidW=Function(lambda sid, output: 0),
    )
    monkeypatch.setattr(identity, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: {
        "kernel32": kernel32, "advapi32": advapi32,
    }[name], raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 122, raising=False)

    with pytest.raises(OSError, match="Could not read"):
        identity._resolve_current_process_user_sid()
    assert calls["close"] == 1


@pytest.mark.parametrize(
    ("free_result", "close_result", "message"),
    [(1, 1, "release the converted"), (None, 0, "close the Windows process token")],
)
def test_native_sid_resolver_fails_closed_when_native_cleanup_fails(
    monkeypatch, free_result, close_result, message,
):
    import ctypes
    from types import SimpleNamespace

    import integrations.windows_control_identity as identity

    calls = {"close": 0}
    sid_storage = ctypes.create_string_buffer(16)
    sid_text_storage = ctypes.create_unicode_buffer("S-1-5-21-100")

    class Function:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    def open_token(process, access, output):
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(987)
        return 1

    def token_info(token, info_class, buffer, length, required):
        ctypes.cast(required, ctypes.POINTER(ctypes.c_uint32))[0] = 16
        if buffer is None:
            return 0
        record = ctypes.cast(buffer, ctypes.POINTER(identity._TokenUser)).contents
        record.user.sid = ctypes.cast(sid_storage, ctypes.c_void_p).value
        return 1

    def convert_sid(sid, output):
        ctypes.cast(output, ctypes.POINTER(ctypes.c_wchar_p))[0] = ctypes.cast(
            sid_text_storage, ctypes.c_wchar_p,
        )
        return 1

    kernel32 = SimpleNamespace(
        GetCurrentProcess=Function(lambda: 123),
        CloseHandle=Function(
            lambda token: calls.__setitem__("close", calls["close"] + 1) or close_result
        ),
        LocalFree=Function(lambda pointer: free_result),
    )
    advapi32 = SimpleNamespace(
        OpenProcessToken=Function(open_token),
        GetTokenInformation=Function(token_info),
        ConvertSidToStringSidW=Function(convert_sid),
    )
    monkeypatch.setattr(identity, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: {
        "kernel32": kernel32, "advapi32": advapi32,
    }[name], raising=False)
    errors = iter((122, 5))
    monkeypatch.setattr(ctypes, "get_last_error", lambda: next(errors, 5), raising=False)

    with pytest.raises(OSError, match=message):
        identity._resolve_current_process_user_sid()
    assert calls["close"] == 1



def test_native_sid_resolver_rejects_successful_token_open_without_handle(monkeypatch):
    import ctypes
    from types import SimpleNamespace

    import integrations.windows_control_identity as identity

    class Function:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    kernel32 = SimpleNamespace(
        GetCurrentProcess=Function(lambda: 123),
        CloseHandle=Function(lambda _handle: 1),
        LocalFree=Function(lambda _pointer: None),
    )
    advapi32 = SimpleNamespace(
        OpenProcessToken=Function(lambda process, access, output: 1),
        GetTokenInformation=Function(lambda *args: pytest.fail("must not query a null token")),
        ConvertSidToStringSidW=Function(lambda *args: pytest.fail("must not convert a null token")),
    )
    monkeypatch.setattr(identity, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: {
        "kernel32": kernel32, "advapi32": advapi32,
    }[name], raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 6, raising=False)

    with pytest.raises(OSError, match="Could not open the current process token"):
        identity._resolve_current_process_user_sid()



@pytest.mark.parametrize("close_result", [1, 0])
def test_native_sid_resolver_closes_partially_returned_handle_when_token_open_fails(
    monkeypatch, close_result,
):
    import ctypes
    from types import SimpleNamespace

    import integrations.windows_control_identity as identity

    calls = {"close": 0}

    class Function:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    def open_token(process, access, output):
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(654)
        return 0

    kernel32 = SimpleNamespace(
        GetCurrentProcess=Function(lambda: 123),
        CloseHandle=Function(
            lambda token: calls.__setitem__("close", calls["close"] + 1) or close_result
        ),
        LocalFree=Function(lambda _pointer: None),
    )
    advapi32 = SimpleNamespace(
        OpenProcessToken=Function(open_token),
        GetTokenInformation=Function(lambda *args: pytest.fail("must not query a failed token open")),
        ConvertSidToStringSidW=Function(lambda *args: pytest.fail("must not convert a failed token open")),
    )
    monkeypatch.setattr(identity, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: {
        "kernel32": kernel32, "advapi32": advapi32,
    }[name], raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)

    with pytest.raises(OSError, match="Could not open the current process token") as captured:
        identity._resolve_current_process_user_sid()
    assert captured.value.args[0] == 5
    assert calls["close"] == 1



def test_native_sid_resolver_rejects_unexpected_success_from_token_user_sizing_call(monkeypatch):
    import ctypes
    from types import SimpleNamespace

    import integrations.windows_control_identity as identity

    calls = {"close": 0, "information": 0}

    class Function:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    def get_token_information(token, info_class, buffer, size, required):
        calls["information"] += 1
        ctypes.cast(required, ctypes.POINTER(ctypes.c_uint32))[0] = ctypes.c_uint32(64)
        return 1

    kernel32 = SimpleNamespace(
        GetCurrentProcess=Function(lambda: 123),
        CloseHandle=Function(lambda token: calls.__setitem__("close", calls["close"] + 1) or 1),
        LocalFree=Function(lambda _pointer: None),
    )
    advapi32 = SimpleNamespace(
        OpenProcessToken=Function(
            lambda process, access, output: (
                ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p)).__setitem__(0, ctypes.c_void_p(654))
                or 1
            )
        ),
        GetTokenInformation=Function(get_token_information),
        ConvertSidToStringSidW=Function(lambda *args: pytest.fail("must not convert after invalid sizing result")),
    )
    monkeypatch.setattr(identity, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: {
        "kernel32": kernel32, "advapi32": advapi32,
    }[name], raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: identity._ERROR_INSUFFICIENT_BUFFER, raising=False)

    with pytest.raises(OSError, match="Could not size the Windows TokenUser record"):
        identity._resolve_current_process_user_sid()
    assert calls == {"close": 1, "information": 1}



def test_windows_process_token_provider_freezes_identity_source_and_lifetime():
    from dataclasses import FrozenInstanceError

    provider = WindowsProcessTokenPrincipalProvider(sid_resolver=lambda: "S-1-5-21-100")
    with pytest.raises(FrozenInstanceError):
        provider._sid_resolver = lambda: "S-1-5-21-200"
    with pytest.raises(FrozenInstanceError):
        provider._assertion_lifetime = timedelta(minutes=5)

    assert provider.resolve_current_principal().subject == "sid:S-1-5-21-100"
