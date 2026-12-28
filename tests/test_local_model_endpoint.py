from __future__ import annotations

import json

import pytest

from integrations.local_model_endpoint import (
    LocalModelDiscoveryError,
    LocalOpenAIModelDiscovery,
    parse_local_model_catalog,
)


def test_selects_the_only_model_and_preserves_advertised_limits():
    model = parse_local_model_catalog({
        "object": "list",
        "data": [{
            "id": "unsloth/Qwen4-32B-GGUF",
            "display_name": "Qwen4 32B",
            "context_length": 32768,
            "max_output_tokens": 4096,
        }],
    })
    assert model.identifier == "unsloth/Qwen4-32B-GGUF"
    assert model.display_name == "Qwen4 32B"
    assert model.context_window == 32768
    assert model.max_output_tokens == 4096
    assert model.local is True


def test_selects_explicitly_active_model_from_multiple_entries():
    model = parse_local_model_catalog({
        "data": [
            {"id": "model/old", "loaded": False},
            {"id": "model/current", "active": True},
        ],
    })
    assert model.identifier == "model/current"


def test_multiple_models_require_explicit_or_server_active_selection():
    payload = {"data": [{"id": "model/a"}, {"id": "model/b"}]}
    with pytest.raises(LocalModelDiscoveryError, match="multiple models"):
        parse_local_model_catalog(payload)
    selected = parse_local_model_catalog(payload, preferred_model_id="model/b")
    assert selected.identifier == "model/b"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"data": []},
        {"data": [{"id": ""}]},
        {"data": [{"id": "bad\nmodel"}]},
    ],
)
def test_rejects_invalid_or_empty_model_catalogs(payload):
    with pytest.raises(LocalModelDiscoveryError):
        parse_local_model_catalog(payload)



def test_unsloth_catalog_prefers_loaded_model_and_rejects_unloaded_override():
    payload = {
        "data": [
            {"id": "model/downloaded", "loaded": False},
            {"id": "model/current", "loaded": True},
        ],
    }
    assert parse_local_model_catalog(payload).identifier == "model/current"
    with pytest.raises(LocalModelDiscoveryError, match="not currently loaded"):
        parse_local_model_catalog(payload, preferred_model_id="model/downloaded")


def test_catalog_with_only_unloaded_models_has_no_active_selection():
    with pytest.raises(LocalModelDiscoveryError, match="no currently loaded"):
        parse_local_model_catalog({
            "data": [{"id": "model/downloaded", "loaded": False}],
        })

def test_endpoint_discovery_sends_key_only_as_authorization_header(monkeypatch):
    captured = {}

    class Response:
        status = 200

        def getheader(self, name):
            return "application/json" if name.casefold() == "content-type" else None

        def read(self, limit):
            captured["read_limit"] = limit
            return json.dumps({
                "data": [{"id": "model/from-server", "context_window": 24576}],
            }).encode()

    class Connection:
        def __init__(self, host, port, timeout):
            captured.update(host=host, port=port, timeout=timeout)

        def request(self, method, path, headers):
            captured.update(method=method, path=path, headers=headers)

        def getresponse(self):
            return Response()

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr("integrations.local_model_endpoint.http.client.HTTPConnection", Connection)
    selected = LocalOpenAIModelDiscovery().discover("secret-test-key")
    assert selected.descriptor.identifier == "model/from-server"
    assert captured["headers"]["Authorization"] == "Bearer secret-test-key"
    assert captured["path"] == "/v1/models"
    assert captured["port"] == 8888
    assert captured["closed"] is True


def test_discovery_rejects_non_loopback_endpoint():
    with pytest.raises(ValueError, match="loopback"):
        LocalOpenAIModelDiscovery(host="192.0.2.10")
