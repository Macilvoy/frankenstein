"""Validation for execution identifiers used in managed storage paths."""
from __future__ import annotations

import re


_EXECUTION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def validate_execution_id(value: object) -> str:
    """Require a bounded, single path-component execution identity."""
    if (
        not isinstance(value, str)
        or value in {".", ".."}
        or _EXECUTION_ID_PATTERN.fullmatch(value) is None
    ):
        raise ValueError("execution_id must be a safe, non-empty path component")
    return value
