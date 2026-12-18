from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker


class ConfigError(Exception):
    """Raised when a configuration cannot be loaded or validated."""


SCHEMA_DIR = Path(__file__).resolve().parents[2] / "config" / "schemas"

SCHEMA_FILES = {
    "project": "project.schema.json",
    "roles": "roles.schema.json",
    "resource": "resource.schema.json",
    "resource-lock": "resource-lock.schema.json",
    "project-registry": "project-registry.schema.json",
    "credential-references": "credential-references.schema.json",
    "credential-audit-event": "credential-audit-event.schema.json",
    "credential-audit-archive": "credential-audit-archive.schema.json",
    "credential-authorization-policy": "credential-authorization-policy.schema.json",
    "credential-audit-retention": "credential-audit-retention.schema.json",
    "orchestration-database": "orchestration-database.schema.json",
}


def _validate_object(data: Any, path: Path) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ConfigError(
            f"Configuration '{path}' must contain a JSON/YAML object."
        )
    return data


def load_json(path: str | Path) -> dict[str, Any]:
    """Load a JSON object from disk."""
    config_path = Path(path)

    try:
        with config_path.open("r", encoding="utf-8-sig") as file:
            data = json.load(file)
    except OSError as exc:
        raise ConfigError(
            f"Cannot read configuration '{config_path}': {exc}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"Invalid JSON in '{config_path}' at line {exc.lineno}, "
            f"column {exc.colno}: {exc.msg}"
        ) from exc

    return _validate_object(data, config_path)


def load_yaml(path: str | Path) -> dict[str, Any]:
    """Load a YAML object safely from disk."""
    config_path = Path(path)

    try:
        with config_path.open("r", encoding="utf-8-sig") as file:
            data = yaml.safe_load(file)
    except OSError as exc:
        raise ConfigError(
            f"Cannot read configuration '{config_path}': {exc}"
        ) from exc
    except yaml.YAMLError as exc:
        raise ConfigError(
            f"Invalid YAML in '{config_path}': {exc}"
        ) from exc

    return _validate_object(data, config_path)


def validate_config(
    data: dict[str, Any],
    config_type: str,
    *,
    source: str | Path = "<memory>",
) -> None:
    """Validate configuration data against its registered JSON schema."""
    schema_name = SCHEMA_FILES.get(config_type)
    if schema_name is None:
        supported = ", ".join(sorted(SCHEMA_FILES))
        raise ConfigError(
            f"Unknown configuration type '{config_type}'. "
            f"Supported types: {supported}"
        )

    schema_path = SCHEMA_DIR / schema_name
    try:
        schema = load_json(schema_path)
        validator = Draft202012Validator(
            schema,
            format_checker=FormatChecker(),
        )
        errors = sorted(
            validator.iter_errors(data),
            key=lambda error: list(map(str, error.absolute_path)),
        )
    except ConfigError:
        raise
    except Exception as exc:
        raise ConfigError(
            f"Cannot load schema '{schema_path}': {exc}"
        ) from exc

    if errors:
        details = "\n".join(
            f"- {'.'.join(map(str, error.absolute_path)) or '<root>'}: "
            f"{error.message}"
            for error in errors
        )
        raise ConfigError(
            f"Invalid {config_type} configuration '{source}':\n{details}"
        )


def load_config(
    path: str | Path,
    config_type: str,
) -> dict[str, Any]:
    """Load and validate a JSON or YAML configuration file."""
    config_path = Path(path)
    suffix = config_path.suffix.lower()

    if suffix == ".json":
        data = load_json(config_path)
    elif suffix in {".yaml", ".yml"}:
        data = load_yaml(config_path)
    else:
        raise ConfigError(
            f"Unsupported configuration format '{suffix}' in '{config_path}'."
        )

    validate_config(data, config_type, source=config_path)
    return data
