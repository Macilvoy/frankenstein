from __future__ import annotations

import json
from dataclasses import asdict
from math import isfinite
from typing import Any, Mapping

from core.context.models import (
    ContextCacheMetrics,
    ContextItem,
    ContextOptimizationMetrics,
    ContextProvenance,
    ContextResult,
    ProviderDiagnostic,
)

CONTEXT_PAYLOAD_CONTRACT = "frankenstein.context"
CONTEXT_PAYLOAD_VERSION = 1


class ContextPayloadError(ValueError):
    """Raised when a serialized context payload is invalid or unsupported."""


def _json_compatible(value: Any) -> Any:
    """Convert dataclass output into native JSON-compatible values."""
    if isinstance(value, dict):
        return {key: _json_compatible(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_compatible(item) for item in value]
    return value


def context_result_to_payload(result: ContextResult) -> dict[str, Any]:
    """Convert a context result into a versioned, JSON-compatible envelope."""
    if not isinstance(result, ContextResult):
        raise TypeError("result must be a ContextResult.")

    payload = _json_compatible(asdict(result))
    return {
        "contract": CONTEXT_PAYLOAD_CONTRACT,
        "version": CONTEXT_PAYLOAD_VERSION,
        "result": payload,
    }


def context_result_to_json(result: ContextResult) -> str:
    """Serialize a context result deterministically as UTF-8-compatible JSON."""
    try:
        return json.dumps(
            context_result_to_payload(result),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError) as exc:
        raise ContextPayloadError(f"Context serialization failed: {exc}") from exc


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ContextPayloadError(f"{label} must be an object.")
    if any(not isinstance(key, str) for key in value):
        raise ContextPayloadError(f"{label} contains a non-string key.")
    return value


def _string(value: Any, label: str, *, optional: bool = False) -> str | None:
    if optional and value is None:
        return None
    if not isinstance(value, str):
        raise ContextPayloadError(f"{label} must be a string.")
    return value


def _integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContextPayloadError(f"{label} must be an integer.")
    return value


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContextPayloadError(f"{label} must be numeric.")
    result = float(value)
    if not isfinite(result):
        raise ContextPayloadError(f"{label} must be finite.")
    return result


def _boolean(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ContextPayloadError(f"{label} must be a boolean.")
    return value


def _sequence(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise ContextPayloadError(f"{label} must be an array.")
    return value


def _keys(data: Mapping[str, Any], required: set[str], allowed: set[str], label: str) -> None:
    missing = required - data.keys()
    unknown = data.keys() - allowed
    if missing:
        raise ContextPayloadError(f"{label} is missing fields: {sorted(missing)}")
    if unknown:
        raise ContextPayloadError(f"{label} has unsupported fields: {sorted(unknown)}")


def _read_provenance(value: Any) -> ContextProvenance:
    data = _mapping(value, "provenance")
    allowed = {
        "source_category", "source_name", "project_id",
        "checkout_location_id", "resource_id", "package_path",
        "content_path", "external_record_id", "data_class",
    }
    _keys(data, {"source_category", "source_name"}, allowed, "provenance")
    return ContextProvenance(
        source_category=_string(data["source_category"], "source_category"),
        source_name=_string(data["source_name"], "source_name"),
        project_id=_string(data.get("project_id"), "project_id", optional=True),
        checkout_location_id=_string(data.get("checkout_location_id"), "checkout_location_id", optional=True),
        resource_id=_string(data.get("resource_id"), "resource_id", optional=True),
        package_path=_string(data.get("package_path"), "package_path", optional=True),
        content_path=_string(data.get("content_path"), "content_path", optional=True),
        external_record_id=_string(data.get("external_record_id"), "external_record_id", optional=True),
        data_class=_string(data.get("data_class"), "data_class", optional=True),
    )


def _read_item(value: Any) -> ContextItem:
    data = _mapping(value, "context item")
    allowed = {"id", "category", "title", "content", "provenance", "original_content"}
    _keys(data, {"id", "category", "title", "content", "provenance"}, allowed, "context item")
    return ContextItem(
        id=_string(data["id"], "item.id"),
        category=_string(data["category"], "item.category"),
        title=_string(data["title"], "item.title"),
        content=_string(data["content"], "item.content"),
        provenance=_read_provenance(data["provenance"]),
        original_content=_string(data.get("original_content"), "item.original_content", optional=True),
    )


def _read_optimization(value: Any) -> ContextOptimizationMetrics:
    data = _mapping(value, "optimization")
    allowed = {
        "original_estimated_tokens", "final_estimated_tokens",
        "deduplicated_items", "omitted_items", "budget_exceeded",
        "optimization_ms", "compressed_items", "rejected_compressions",
        "compression_attempted_items", "compression_tokens_saved", "compression_ms",
    }
    _keys(data, set(), allowed, "optimization")
    integer_fields = allowed - {"budget_exceeded", "optimization_ms", "compression_ms"}
    values = {key: _integer(data.get(key, 0), key) for key in integer_fields}
    values["budget_exceeded"] = _boolean(data.get("budget_exceeded", False), "budget_exceeded")
    values["optimization_ms"] = _number(data.get("optimization_ms", 0.0), "optimization_ms")
    values["compression_ms"] = _number(data.get("compression_ms", 0.0), "compression_ms")
    return ContextOptimizationMetrics(**values)


def _read_diagnostic(value: Any) -> ProviderDiagnostic:
    data = _mapping(value, "provider diagnostic")
    allowed = {
        "category", "status", "message", "required",
        "records_received", "records_admitted",
        "records_rejected_scope", "records_rejected_invalid",
    }
    _keys(data, {"category", "status", "message"}, allowed, "provider diagnostic")
    return ProviderDiagnostic(
        category=_string(data["category"], "diagnostic.category"),
        status=_string(data["status"], "diagnostic.status"),
        message=_string(data["message"], "diagnostic.message"),
        required=_boolean(data.get("required", False), "diagnostic.required"),
        records_received=_integer(data.get("records_received", 0), "diagnostic.records_received"),
        records_admitted=_integer(data.get("records_admitted", 0), "diagnostic.records_admitted"),
        records_rejected_scope=_integer(data.get("records_rejected_scope", 0), "diagnostic.records_rejected_scope"),
        records_rejected_invalid=_integer(data.get("records_rejected_invalid", 0), "diagnostic.records_rejected_invalid"),
    )


def _read_cache_metrics(value: Any) -> ContextCacheMetrics:
    data = _mapping(value, "cache_metrics")
    allowed = {"entries", "bytes", "hits", "misses", "evictions"}
    _keys(data, set(), allowed, "cache_metrics")
    return ContextCacheMetrics(**{
        key: _integer(data.get(key, 0), key) for key in allowed
    })


def context_result_from_payload(payload: Any) -> ContextResult:
    """Validate and reconstruct a context result from a versioned envelope."""
    envelope = _mapping(payload, "payload")
    _keys(envelope, {"contract", "version", "result"}, {"contract", "version", "result"}, "payload")

    if envelope["contract"] != CONTEXT_PAYLOAD_CONTRACT:
        raise ContextPayloadError("Unrecognized context payload contract.")
    if envelope["version"] != CONTEXT_PAYLOAD_VERSION:
        raise ContextPayloadError(
            f"Unsupported context payload version: {envelope['version']!r}"
        )

    data = _mapping(envelope["result"], "result")
    allowed = {
        "task_id", "project_id", "checkout_location_id", "execution_role",
        "items", "token_budget", "optimization", "provider_diagnostics",
        "cache_metrics",
    }
    _keys(
        data,
        {"task_id", "project_id", "checkout_location_id", "execution_role", "items"},
        allowed,
        "result",
    )

    budget = data.get("token_budget")
    if budget is not None:
        budget = _integer(budget, "token_budget")
        if budget <= 0:
            raise ContextPayloadError("token_budget must be positive.")

    return ContextResult(
        task_id=_string(data["task_id"], "task_id"),
        project_id=_string(data["project_id"], "project_id", optional=True),
        checkout_location_id=_string(data["checkout_location_id"], "checkout_location_id", optional=True),
        execution_role=_string(data["execution_role"], "execution_role", optional=True),
        items=tuple(_read_item(item) for item in _sequence(data["items"], "items")),
        token_budget=budget,
        optimization=_read_optimization(data.get("optimization", {})),
        provider_diagnostics=tuple(
            _read_diagnostic(item)
            for item in _sequence(data.get("provider_diagnostics", []), "provider_diagnostics")
        ),
        cache_metrics=_read_cache_metrics(data.get("cache_metrics", {})),
    )


def context_result_from_json(serialized: str) -> ContextResult:
    """Parse and validate a serialized context result."""
    if not isinstance(serialized, str):
        raise TypeError("serialized must be a string.")
    try:
        payload = json.loads(serialized)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ContextPayloadError(f"Invalid context JSON: {exc}") from exc
    return context_result_from_payload(payload)
