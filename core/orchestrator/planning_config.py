"""Strict user-supplied role and routing configuration.

Routing measurements are deliberately mandatory: capability discovery never
fabricates quality, latency, cost, or locality values.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from core.orchestrator.planning import RoleDefinition, RoutingCandidate


class PlanningConfigurationError(ValueError):
    """Invalid or incomplete orchestration planning configuration."""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PlanningConfigurationError(
                f"Duplicate planning configuration key: {key!r}"
            )
        result[key] = value
    return result


def _require_keys(value: dict[str, Any], required: set[str], optional: set[str], label: str):
    missing = required - value.keys()
    extra = value.keys() - required - optional
    if missing or extra:
        details = []
        if missing:
            details.append("missing " + ", ".join(sorted(missing)))
        if extra:
            details.append("unknown " + ", ".join(sorted(extra)))
        raise PlanningConfigurationError(f"{label}: " + "; ".join(details))


def load_planning_configuration(path: str | Path):
    """Load validated role definitions and explicit per-target routing profiles."""
    config_path = Path(path)
    try:
        data = json.loads(
            config_path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=lambda value: (_ for _ in ()).throw(
                PlanningConfigurationError(f"Invalid numeric constant: {value}")
            ),
        )
    except OSError as exc:
        raise PlanningConfigurationError(
            f"Cannot read planning configuration {config_path}: {exc}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise PlanningConfigurationError(
            f"Invalid planning configuration JSON at line {exc.lineno}, column {exc.colno}"
        ) from exc

    if not isinstance(data, dict):
        raise PlanningConfigurationError("Planning configuration root must be an object.")
    _require_keys(
        data,
        {"schema_version", "roles", "routing_profiles"},
        {"required_context_tokens"},
        "planning configuration",
    )
    if (
        isinstance(data["schema_version"], bool)
        or not isinstance(data["schema_version"], int)
        or data["schema_version"] != 1
    ):
        raise PlanningConfigurationError("Unsupported planning configuration schema_version.")
    context_tokens = data.get("required_context_tokens", 0)
    if (
        isinstance(context_tokens, bool)
        or not isinstance(context_tokens, int)
        or context_tokens < 0
    ):
        raise PlanningConfigurationError("required_context_tokens must be a non-negative integer.")

    raw_roles = data["roles"]
    raw_profiles = data["routing_profiles"]
    if not isinstance(raw_roles, list) or not isinstance(raw_profiles, list):
        raise PlanningConfigurationError("roles and routing_profiles must be arrays.")

    roles = []
    role_ids = set()
    for index, item in enumerate(raw_roles):
        label = f"roles[{index}]"
        if not isinstance(item, dict):
            raise PlanningConfigurationError(f"{label} must be an object.")
        _require_keys(item, {"id", "capabilities"}, {"task_types", "priority", "description"}, label)
        if not isinstance(item["id"], str) or not item["id"].strip():
            raise PlanningConfigurationError(f"{label}.id must be a non-empty string.")
        for field in ("capabilities", "task_types"):
            if field in item and (
                not isinstance(item[field], list)
                or any(not isinstance(value, str) or not value.strip() for value in item[field])
            ):
                raise PlanningConfigurationError(f"{label}.{field} must be an array of non-empty strings.")
            if field in item and len({value.casefold() for value in item[field]}) != len(item[field]):
                raise PlanningConfigurationError(f"{label}.{field} values must be unique.")
        priority = item.get("priority", 0)
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise PlanningConfigurationError(f"{label}.priority must be an integer.")
        description = item.get("description", "")
        if not isinstance(description, str):
            raise PlanningConfigurationError(f"{label}.description must be a string.")
        role_key = item["id"].casefold()
        if role_key in role_ids:
            raise PlanningConfigurationError(f"{label}.id duplicates another role.")
        role_ids.add(role_key)
        roles.append(RoleDefinition(
            id=item["id"],
            capabilities=frozenset(item["capabilities"]),
            task_types=frozenset(item.get("task_types", [])),
            priority=priority,
            description=description,
        ))

    profiles = []
    seen = set()
    for index, item in enumerate(raw_profiles):
        label = f"routing_profiles[{index}]"
        if not isinstance(item, dict):
            raise PlanningConfigurationError(f"{label} must be an object.")
        _require_keys(
            item,
            {"harness_id", "model_id", "quality_score", "latency_seconds", "estimated_cost", "local"},
            {"metadata"},
            label,
        )
        for field in ("harness_id", "model_id"):
            if not isinstance(item[field], str) or not item[field].strip():
                raise PlanningConfigurationError(f"{label}.{field} must be a non-empty string.")
        for field in ("quality_score", "latency_seconds", "estimated_cost"):
            value = item[field]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise PlanningConfigurationError(f"{label}.{field} must be a finite number.")
        if not isinstance(item["local"], bool):
            raise PlanningConfigurationError(f"{label}.local must be boolean.")
        metadata = item.get("metadata", {})
        if not isinstance(metadata, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in metadata.items()
        ):
            raise PlanningConfigurationError(f"{label}.metadata must contain string values.")
        identity = (item["harness_id"].casefold(), item["model_id"].casefold())
        if identity in seen:
            raise PlanningConfigurationError(f"{label} duplicates a routing target.")
        seen.add(identity)
        try:
            profiles.append(RoutingCandidate(
                harness_id=item["harness_id"],
                model_id=item["model_id"],
                quality_score=float(item["quality_score"]),
                latency_seconds=float(item["latency_seconds"]),
                estimated_cost=float(item["estimated_cost"]),
                local=item["local"],
                metadata=metadata,
            ))
        except (TypeError, ValueError) as exc:
            raise PlanningConfigurationError(f"{label}: {exc}") from exc

    if not roles:
        raise PlanningConfigurationError("No roles configured; add at least one reviewed role.")
    if not profiles:
        raise PlanningConfigurationError(
            "No routing profiles configured; add measured profiles for discovered targets."
        )
    return tuple(roles), tuple(profiles), context_tokens
