import pytest

from core.credentials import (
    CredentialReference,
    CredentialReferenceError,
    CredentialReferenceRegistry,
    EnvironmentCredentialProvider,
)
from core.credentials.scope import (
    CredentialProviderRegistry,
    CredentialScopeError,
    CredentialScopeResolver,
)


def ref(scope, credential_id="shared", key="TEST_SECRET"):
    return CredentialReference(
        id=credential_id,
        scope=scope,
        provider="env",
        key=key,
    )


def registry(*references):
    return CredentialReferenceRegistry(tuple(references))


def make_resolver():
    return CredentialScopeResolver(
        user_registry=registry(ref("user-global")),
        project_registries={
            "project-a": registry(ref("project")),
            "project-b": registry(ref("project", key="OTHER_SECRET")),
        },
    )


def test_scope_precedence_is_task_then_session_then_project_then_global():
    resolver = make_resolver()
    task = registry(ref("task"))
    session = registry(ref("session"))

    assert resolver.resolve(
        "shared",
        allowed_scopes=("user-global", "project", "session", "task"),
        project_id="project-a",
        task_registry=task,
        session_registry=session,
    ).scope == "task"

    assert resolver.resolve(
        "shared",
        allowed_scopes=("user-global", "project", "session"),
        project_id="project-a",
        session_registry=session,
    ).scope == "session"

    assert resolver.resolve(
        "shared",
        allowed_scopes=("user-global", "project"),
        project_id="project-a",
    ).scope == "project"

    assert resolver.resolve(
        "shared",
        allowed_scopes=("user-global",),
        project_id="project-a",
    ).scope == "user-global"


def test_project_registry_is_isolated_by_stable_project_id():
    resolver = make_resolver()

    result = resolver.resolve(
        "shared",
        allowed_scopes=("project",),
        project_id="project-b",
    )

    assert result.key == "OTHER_SECRET"


def test_other_project_registry_is_never_searched():
    resolver = make_resolver()

    with pytest.raises(CredentialScopeError):
        resolver.resolve(
            "shared",
            allowed_scopes=("project",),
            project_id="project-c",
        )


def test_global_is_not_an_implicit_fallback():
    resolver = make_resolver()

    with pytest.raises(CredentialScopeError):
        resolver.resolve(
            "shared",
            allowed_scopes=("project",),
            project_id="project-c",
        )


def test_global_requires_explicit_scope_permission():
    resolver = make_resolver()

    with pytest.raises(CredentialScopeError):
        resolver.resolve("shared", allowed_scopes=())


def test_missing_project_id_does_not_expose_project_credentials():
    resolver = make_resolver()

    with pytest.raises(CredentialScopeError):
        resolver.resolve("shared", allowed_scopes=("project",))


def test_task_and_session_registries_are_explicit_inputs():
    resolver = make_resolver()

    with pytest.raises(CredentialScopeError):
        resolver.resolve("shared", allowed_scopes=("task",))

    result = resolver.resolve(
        "shared",
        allowed_scopes=("task",),
        task_registry=registry(ref("task")),
    )
    assert result.scope == "task"


def test_scope_registry_mismatch_fails_closed():
    resolver = CredentialScopeResolver(
        user_registry=registry(ref("project"))
    )

    with pytest.raises(CredentialScopeError):
        resolver.resolve("shared", allowed_scopes=("user-global",))


@pytest.mark.parametrize("scopes", ["project", None, ("invalid",), ("project", "project")])
def test_invalid_scope_permissions_are_rejected(scopes):
    resolver = make_resolver()

    with pytest.raises(CredentialScopeError):
        resolver.resolve("shared", allowed_scopes=scopes)


def test_provider_registry_dispatches_by_exact_id():
    provider = EnvironmentCredentialProvider({"TEST_SECRET": "value"})
    providers = CredentialProviderRegistry([provider])

    assert providers.get("env") is provider
    assert providers.provider_ids == ("env",)


def test_provider_registry_rejects_duplicate_ids():
    first = EnvironmentCredentialProvider({})
    second = EnvironmentCredentialProvider({})

    with pytest.raises(CredentialScopeError):
        CredentialProviderRegistry([first, second])


def test_provider_registry_rejects_unknown_provider():
    providers = CredentialProviderRegistry()

    with pytest.raises(CredentialScopeError):
        providers.get("unknown")


def test_provider_registry_rejects_invalid_provider():
    with pytest.raises(CredentialScopeError):
        CredentialProviderRegistry([object()])


@pytest.mark.parametrize(
    "bad_reference",
    [
        object(),
        None,
        "invalid",
    ],
)
def test_reference_registry_rejects_invalid_entries(bad_reference):
    with pytest.raises(CredentialReferenceError):
        CredentialReferenceRegistry((bad_reference,))


@pytest.mark.parametrize(
    "field,value",
    [
        ("scope", []),
        ("scope", {}),
        ("provider", []),
        ("provider", {}),
    ],
)
def test_reference_rejects_unhashable_scope_and_provider(field, value):
    arguments = {
        "id": "test.credential",
        "scope": "project",
        "provider": "env",
        "key": "TEST_SECRET",
    }
    arguments[field] = value

    with pytest.raises(CredentialReferenceError):
        CredentialReference(**arguments)
