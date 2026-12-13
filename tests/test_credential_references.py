import pytest
import yaml

from core.credentials import (
    CredentialReference,
    CredentialReferenceError,
    CredentialReferenceRegistry,
    credential_references_from_data,
    load_credential_references,
)


VALID_DATA = {
    "schema_version": 1,
    "credentials": {
        "openai": {
            "scope": "project",
            "provider": "env",
            "key": "OPENAI_API_KEY",
            "type": "api_key",
            "metadata": {
                "description": "OpenAI credential",
                "tags": ["llm", "api"],
            },
        },
        "github": {
            "scope": "user-global",
            "provider": "os_credential_store",
            "key": "frankenstein/github",
        },
    },
}


def test_constructs_registry_from_valid_data():
    registry = credential_references_from_data(VALID_DATA)

    assert len(registry) == 2
    assert registry.get("openai").provider == "env"
    assert registry.get("github").scope == "user-global"


def test_reference_is_immutable():
    reference = credential_references_from_data(VALID_DATA).get("openai")

    with pytest.raises(AttributeError):
        reference.key = "OTHER_KEY"


def test_metadata_is_immutable():
    reference = credential_references_from_data(VALID_DATA).get("openai")

    with pytest.raises(TypeError):
        reference.metadata["description"] = "changed"

    assert reference.metadata["tags"] == ("llm", "api")


def test_registry_is_immutable():
    registry = credential_references_from_data(VALID_DATA)

    with pytest.raises(AttributeError):
        registry.references = ()


def test_unknown_reference_raises_key_error():
    registry = credential_references_from_data(VALID_DATA)

    with pytest.raises(KeyError):
        registry.get("missing")


def test_direct_reference_construction_rejects_invalid_id():
    with pytest.raises(CredentialReferenceError):
        CredentialReference(
            id="../outside",
            scope="project",
            provider="env",
            key="API_KEY",
        )


def test_direct_reference_construction_rejects_invalid_scope():
    with pytest.raises(CredentialReferenceError):
        CredentialReference(
            id="example",
            scope="global",
            provider="env",
            key="API_KEY",
        )


def test_direct_reference_construction_rejects_invalid_provider():
    with pytest.raises(CredentialReferenceError):
        CredentialReference(
            id="example",
            scope="project",
            provider="shell",
            key="API_KEY",
        )


def test_direct_reference_construction_rejects_control_characters():
    with pytest.raises(CredentialReferenceError):
        CredentialReference(
            id="example",
            scope="project",
            provider="env",
            key="API_KEY\nINJECTED",
        )


def test_loads_yaml_registry(tmp_path):
    path = tmp_path / "credentials.yaml"
    path.write_text(yaml.safe_dump(VALID_DATA), encoding="utf-8")

    registry = load_credential_references(path)

    assert registry.get("openai").key == "OPENAI_API_KEY"


def test_load_rejects_inline_secret(tmp_path):
    data = {
        "schema_version": 1,
        "credentials": {
            "openai": {
                "scope": "project",
                "provider": "env",
                "key": "OPENAI_API_KEY",
                "value": "must-not-be-accepted",
            }
        },
    }
    path = tmp_path / "credentials.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(CredentialReferenceError):
        load_credential_references(path)


def test_empty_registry_loads():
    registry = credential_references_from_data(
        {"schema_version": 1, "credentials": {}}
    )

    assert len(registry) == 0
