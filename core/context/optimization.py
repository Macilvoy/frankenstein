from __future__ import annotations

from dataclasses import dataclass, replace
from math import ceil
from time import perf_counter

from core.context.compression import SemanticCompressor, validate_compression
from core.context.models import ContextItem, ContextOptimizationMetrics


@dataclass(frozen=True)
class OptimizationResult:
    items: tuple[ContextItem, ...]
    metrics: ContextOptimizationMetrics


ROLE_PRIORITIES = {
    "developer": {"task": 0, "repository": 1, "project": 2, "resource": 3},
    "coder": {"task": 0, "repository": 1, "resource": 2, "project": 3},
    "implementer": {"task": 0, "repository": 1, "resource": 2, "project": 3},
    "reviewer": {"task": 0, "repository": 1, "resource": 2, "project": 3},
    "tester": {"task": 0, "repository": 1, "project": 2, "resource": 3},
    "planner": {"task": 0, "project": 1, "resource": 2, "repository": 3},
    "architect": {"task": 0, "project": 1, "resource": 2, "repository": 3},
}

COMPRESSIBLE_CATEGORIES = frozenset({"memory", "knowledge"})
MIN_COMPRESSION_TOKENS = 256


def estimate_tokens(text: str) -> int:
    """Approximate token count; actual model tokenization may differ."""
    return ceil(len(text.encode("utf-8")) / 3)


def item_token_estimate(item: ContextItem) -> int:
    return estimate_tokens(item.title) + estimate_tokens(item.content)


MIN_COMPRESSION_TOKENS = 256
MIN_COMPRESSION_SAVINGS = 32
MIN_COMPRESSION_REDUCTION = 0.10


def optimize_context(
    items: tuple[ContextItem, ...],
    *,
    token_budget: int | None,
    execution_role: str | None,
    semantic_compressor: SemanticCompressor | None = None,
) -> OptimizationResult:
    started = perf_counter()

    rejected_count = 0
    attempted_count = 0
    compression_ms = 0.0
    prepared = []

    if semantic_compressor is not None:
        for item in items:
            original = item.content
            original_tokens = estimate_tokens(original)

            if (
                item.category not in COMPRESSIBLE_CATEGORIES
                or item.original_content is not None
                or original_tokens < MIN_COMPRESSION_TOKENS
            ):
                prepared.append(item)
                continue

            attempted_count += 1
            call_started = perf_counter()

            try:
                candidate = semantic_compressor.compress(
                    original,
                    category=item.category,
                    execution_role=execution_role,
                )
            except Exception:
                compression_ms += (perf_counter() - call_started) * 1000
                rejected_count += 1
                prepared.append(item)
                continue

            compression_ms += (perf_counter() - call_started) * 1000

            # None means the backend deliberately bypassed this item.
            if candidate is None:
                prepared.append(item)
                continue

            if not validate_compression(original, candidate):
                rejected_count += 1
                prepared.append(item)
                continue

            candidate_tokens = estimate_tokens(candidate)
            saved = original_tokens - candidate_tokens
            minimum_savings = max(
                MIN_COMPRESSION_SAVINGS,
                ceil(original_tokens * MIN_COMPRESSION_REDUCTION),
            )

            if saved < minimum_savings:
                rejected_count += 1
                prepared.append(item)
                continue

            prepared.append(
                replace(
                    item,
                    content=candidate,
                    original_content=original,
                )
            )
    else:
        prepared = list(items)

    compression_ms = round(compression_ms, 3)

    unique = []
    seen = set()

    for item in prepared:
        # Identical text from different sources retains separate provenance.
        key = (item.category, item.content, item.provenance)
        if key not in seen:
            seen.add(key)
            unique.append(item)

    deduplicated = len(prepared) - len(unique)

    if token_budget is None:
        selected = unique
    else:
        role_name = (execution_role or "").casefold().strip()
        role_name = role_name.replace("role-", "").replace("role_", "")
        role_name = role_name.rsplit("/", 1)[-1].rsplit(":", 1)[-1].rsplit(".", 1)[-1]
        if role_name not in ROLE_PRIORITIES:
            if any(term in role_name for term in ("review", "audit")):
                role_name = "reviewer"
            elif any(term in role_name for term in ("test", "qa", "quality")):
                role_name = "tester"
            elif "architect" in role_name or "architecture" in role_name:
                role_name = "architect"
            elif any(term in role_name for term in ("plan", "coordinator")):
                role_name = "planner"
            elif any(term in role_name for term in ("implement", "develop", "engineer", "coder")):
                role_name = "implementer"
        priorities = ROLE_PRIORITIES.get(
            role_name,
            {"task": 0, "project": 1, "resource": 2, "repository": 3},
        )
        ranked = sorted(
            enumerate(unique),
            key=lambda pair: (priorities.get(pair[1].category, 4), pair[0]),
        )

        selected_indexes = set()
        used = 0

        # Task context is mandatory, even when it exceeds the budget.
        for index, item in ranked:
            if item.category == "task":
                selected_indexes.add(index)
                used += item_token_estimate(item)

        for index, item in ranked:
            if index in selected_indexes:
                continue
            cost = item_token_estimate(item)
            if used + cost <= token_budget:
                selected_indexes.add(index)
                used += cost

        selected = [
            item for index, item in enumerate(unique)
            if index in selected_indexes
        ]

    original_tokens = sum(item_token_estimate(item) for item in items)
    final_tokens = sum(item_token_estimate(item) for item in selected)

    selected_compressed = [
        item for item in selected if item.original_content is not None
    ]
    actual_compression_savings = sum(
        estimate_tokens(item.original_content or "")
        - estimate_tokens(item.content)
        for item in selected_compressed
    )

    metrics = ContextOptimizationMetrics(
        original_estimated_tokens=original_tokens,
        final_estimated_tokens=final_tokens,
        deduplicated_items=deduplicated,
        omitted_items=len(unique) - len(selected),
        budget_exceeded=(
            token_budget is not None and final_tokens > token_budget
        ),
        optimization_ms=round((perf_counter() - started) * 1000, 3),
        compressed_items=len(selected_compressed),
        rejected_compressions=rejected_count,
        compression_attempted_items=attempted_count,
        compression_tokens_saved=actual_compression_savings,
        compression_ms=compression_ms,
    )
    return OptimizationResult(tuple(selected), metrics)
