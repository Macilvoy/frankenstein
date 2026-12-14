from __future__ import annotations

import re
from typing import Protocol


# Exact values that semantic compression must preserve, in order.
_PROTECTED_PATTERNS = (
    re.compile(r"https?://[^\s<>()]+", re.IGNORECASE),
    re.compile(r"`[^`]+`"),
    re.compile(r"\b[A-Fa-f0-9]{8}-[A-Fa-f0-9-]{27,}\b"),
    re.compile(r"\b\d+(?:\.\d+)?(?:%|ms|s|KB|MB|GB)?\b"),
    re.compile(r"(?<!\w)[A-Za-z]:\\[^\s<>\"|]+"),
    re.compile(r"(?<!\w)/(?:[\w.@+-]+/)+[\w.@+-]*"),
    re.compile(
        r"\b(?:TS|AGENT|CODE|MEM|REASON|JSON|FRONTIER)-\d{3}\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+){1,}\b"),
    re.compile(r"(?<!\w)--[A-Za-z][\w-]*"),
    re.compile(r"\bv?\d+\.\d+(?:\.\d+)?(?:[-+][\w.-]+)?\b"),
)


_CRITICAL_LANGUAGE = re.compile(
    r"\b(?:must\s+not|must|shall\s+not|shall|should\s+not|should|"
    r"may\s+not|cannot|can't|never|not|without|unless|except|only|"
    r"required|optional|prohibited|forbidden|fail\s+closed|fail\s+open|"
    r"deny|allow|reject|preserve|retain|delete|remove|encrypt|"
    r"authenticate|authorize)\b",
    re.IGNORECASE,
)


def _structure_signature(text: str) -> tuple[tuple[str, str], ...]:
    """Preserve structural ordering without requiring identical prose."""
    signature = []

    for line in text.splitlines():
        stripped = line.lstrip()

        heading = re.match(r"^(#{1,6})\s+", stripped)
        if heading:
            signature.append(("heading", str(len(heading.group(1)))))
            continue

        bullet = re.match(r"^([-*+])\s+", stripped)
        if bullet:
            signature.append(("bullet", bullet.group(1)))
            continue

        numbered = re.match(r"^(\d+)([.)])\s+", stripped)
        if numbered:
            signature.append(("numbered", numbered.group(1) + numbered.group(2)))
            continue

        field = re.match(r"^([A-Za-z_][\w .-]{0,50}):\s+\S", stripped)
        if field:
            signature.append(("field", field.group(1).strip()))

    return tuple(signature)


class SemanticCompressor(Protocol):
    """Backend-neutral interface for semantic context compression."""

    def compress(
        self,
        text: str,
        *,
        category: str,
        execution_role: str | None,
    ) -> str | None:
        """Return compressed text, or None when compression is unsuitable."""
        ...


def validate_compression(original: str, candidate: str) -> bool:
    """
    Conservatively reject transformations that lose protected information.

    This is a deterministic preservation filter, not proof of semantic
    equivalence. Callers must retain the original content.
    """
    if not isinstance(original, str) or not isinstance(candidate, str):
        return False

    if not candidate.strip() or len(candidate) >= len(original):
        return False

    for pattern in _PROTECTED_PATTERNS:
        if pattern.findall(original) != pattern.findall(candidate):
            return False

    original_blocks = re.findall(r"```.*?```", original, re.DOTALL)
    candidate_blocks = re.findall(r"```.*?```", candidate, re.DOTALL)
    if original_blocks != candidate_blocks:
        return False

    if _CRITICAL_LANGUAGE.findall(original) != _CRITICAL_LANGUAGE.findall(candidate):
        return False

    if _structure_signature(original) != _structure_signature(candidate):
        return False

    return True
