"""Discover the model currently served by a local OpenAI-compatible endpoint.

The endpoint's authenticated /v1/models catalog is the source of truth. This
module never persists credentials or model selections and deliberately fails
closed when the server exposes multiple models without identifying one as
active.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
from dataclasses import dataclass
from typing import Mapping

from integrations.contracts import ModelDescriptor

DEFAULT_LOCAL_MODEL_HOST = "127.0.0.1"
DEFAULT_LOCAL_MODEL_PORT = 49994
DEFAULT_LOCAL_MODEL_TIMEOUT_SECONDS = 5.0
MAX_LOCAL_MODEL_CATALOG_BYTES = 1024 * 1024


class LocalModelDiscoveryError(RuntimeError):
    """Safe failure to identify the model currently served by the local endpoint."""


@dataclass(frozen=True, slots=True)
class LocalModelSelection:
    """One unambiguous model selection returned by the local endpoint."""

    descriptor: ModelDescriptor
    endpoint_host: str
    endpoint_port: int


def _positive_integer(row: Mapping[str, object], names: tuple[str, ...]) -> int | None:
    for name in names:
        value = row.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 10_000_000:
            return value
    return None


def _safe_identifier(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    identifier = value.strip()
    if not identifier or len(identifier) > 512:
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in identifier):
        return None
    return identifier


def _parse_descriptor(row: object) -> ModelDescriptor | None:
    if not isinstance(row, dict):
        return None
    identifier = _safe_identifier(row.get("id"))
    if identifier is None:
        return None
    display_name = _safe_identifier(row.get("display_name")) or _safe_identifier(row.get("name")) or identifier
    context_window = _positive_integer(
        row,
        ("context_window", "context_length", "max_model_len", "n_ctx", "contextWindow"),
    )
    max_output_tokens = _positive_integer(
        row,
        ("max_output_tokens", "max_completion_tokens", "maxTokens"),
    )
    try:
        return ModelDescriptor(
            identifier=identifier,
            provider="local-openai-compatible",
            display_name=display_name,
            context_window=context_window,
            max_output_tokens=max_output_tokens,
            local=True,
        )
    except (TypeError, ValueError):
        return None


def parse_local_model_catalog(
    payload: object,
    *,
    preferred_model_id: str | None = None,
) -> ModelDescriptor:
    """Select one active model; never guess from an ambiguous multi-model catalog."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise LocalModelDiscoveryError("Local model endpoint returned an invalid model catalog.")

    models: list[tuple[ModelDescriptor, Mapping[str, object]]] = []
    seen: set[str] = set()
    for row in payload["data"]:
        descriptor = _parse_descriptor(row)
        if descriptor is None:
            continue
        key = descriptor.identifier.casefold()
        if key in seen:
            continue
        seen.add(key)
        assert isinstance(row, Mapping)
        models.append((descriptor, row))

    activity_fields = ("active", "loaded", "is_active")
    has_activity_metadata = any(
        any(field in row for field in activity_fields)
        for _descriptor, row in models
    )
    active = [
        descriptor
        for descriptor, row in models
        if any(row.get(field) is True for field in activity_fields)
    ]

    if preferred_model_id is not None:
        preferred = _safe_identifier(preferred_model_id)
        if preferred is None:
            raise LocalModelDiscoveryError("Configured local model selection is invalid.")
        matches = [
            (descriptor, row)
            for descriptor, row in models
            if descriptor.identifier.casefold() == preferred.casefold()
        ]
        if len(matches) != 1:
            raise LocalModelDiscoveryError("Configured local model is not present in the endpoint catalog.")
        descriptor, row = matches[0]
        if has_activity_metadata and not any(row.get(field) is True for field in activity_fields):
            raise LocalModelDiscoveryError(
                "Configured local model is advertised but is not currently loaded."
            )
        return descriptor

    if len(active) == 1:
        return active[0]
    if len(active) > 1:
        raise LocalModelDiscoveryError(
            "Local model endpoint reports multiple active models; configure an explicit selection."
        )
    if has_activity_metadata:
        raise LocalModelDiscoveryError(
            "Local model endpoint reports no currently loaded model."
        )
    if len(models) == 1:
        return models[0][0]
    if not models:
        raise LocalModelDiscoveryError("Local model endpoint reports no usable models.")
    raise LocalModelDiscoveryError(
        "Local model endpoint reports multiple models but does not identify the active model; "
        "configure an explicit local model selection."
    )


class LocalOpenAIModelDiscovery:
    """Read the active model from an authenticated loopback /v1/models endpoint."""

    def __init__(
        self,
        *,
        host: str = DEFAULT_LOCAL_MODEL_HOST,
        port: int = DEFAULT_LOCAL_MODEL_PORT,
        timeout_seconds: float = DEFAULT_LOCAL_MODEL_TIMEOUT_SECONDS,
        max_response_bytes: int = MAX_LOCAL_MODEL_CATALOG_BYTES,
    ) -> None:
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except (TypeError, ValueError):
            loopback = False
        if not loopback:
            raise ValueError("Local model discovery requires a loopback IP address.")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Local model endpoint port is invalid.")
        if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or not 0.1 <= timeout_seconds <= 30:
            raise ValueError("Local model discovery timeout is invalid.")
        if type(max_response_bytes) is not int or not 1024 <= max_response_bytes <= MAX_LOCAL_MODEL_CATALOG_BYTES:
            raise ValueError("Local model catalog response budget is invalid.")
        self.host = host
        self.port = port
        self.timeout_seconds = float(timeout_seconds)
        self.max_response_bytes = max_response_bytes

    def discover(
        self,
        api_key: str,
        *,
        preferred_model_id: str | None = None,
    ) -> LocalModelSelection:
        if not isinstance(api_key, str) or not api_key.strip() or len(api_key) > 16_384:
            raise LocalModelDiscoveryError("Local model endpoint credential is unavailable.")
        connection = http.client.HTTPConnection(
            self.host,
            self.port,
            timeout=self.timeout_seconds,
        )
        try:
            connection.request(
                "GET",
                "/v1/models",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Accept": "application/json",
                },
            )
            response = connection.getresponse()
            if response.status != 200:
                raise LocalModelDiscoveryError(
                    f"Local model endpoint model discovery failed (HTTP {response.status})."
                )
            content_type = (response.getheader("Content-Type") or "").casefold()
            if "application/json" not in content_type:
                raise LocalModelDiscoveryError("Local model endpoint returned a non-JSON model catalog.")
            raw = response.read(self.max_response_bytes + 1)
            if len(raw) > self.max_response_bytes:
                raise LocalModelDiscoveryError("Local model catalog exceeded its response budget.")
            try:
                payload = json.loads(raw.decode("utf-8", errors="strict"))
            except (UnicodeError, json.JSONDecodeError):
                raise LocalModelDiscoveryError("Local model endpoint returned invalid catalog JSON.") from None
            descriptor = parse_local_model_catalog(
                payload,
                preferred_model_id=preferred_model_id,
            )
            return LocalModelSelection(
                descriptor=descriptor,
                endpoint_host=self.host,
                endpoint_port=self.port,
            )
        except LocalModelDiscoveryError:
            raise
        except (OSError, http.client.HTTPException, TimeoutError):
            raise LocalModelDiscoveryError("Local model endpoint is unavailable for model discovery.") from None
        finally:
            connection.close()
