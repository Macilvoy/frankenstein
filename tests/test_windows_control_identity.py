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


@pytest.mark.parametrize("sid", ["", "operator", "S-2-5-18", "S-1-" + "1" * 200])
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
