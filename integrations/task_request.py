"""Build harness requests from the persisted, approved task execution plan.

This is the default bridge between orchestration state and the native harness
adapters. It deliberately consumes only persisted task/attempt state, the
trusted Context Engine result, and durable approval events.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, Mapping
from uuid import UUID

from core.orchestrator.models import ExecutionAttempt, TaskRecord
from core.orchestrator.task_analysis import task_request_fingerprint
from core.projects.location_registry import ProjectLocationRegistry
from integrations.contracts import HarnessExecutionRequest


class TaskExecutionRequestFactoryError(RuntimeError):
    """A persisted task cannot be converted into a safe harness request."""


class TaskExecutionRequestFactory:
    """Create deterministic harness requests from approved persisted state."""

    def __init__(
        self,
        *,
        location_registry: ProjectLocationRegistry,
        native_session_affinity_key: str | None = None,
        project_resource_compatibility_validator: Callable[[TaskRecord, str], None] | None = None,
    ) -> None:
        if location_registry is None:
            raise ValueError("location_registry is required")
        if not callable(getattr(location_registry, "get_snapshot", None)):
            raise TypeError("location_registry must provide get_snapshot()")
        if native_session_affinity_key is not None and (
            not isinstance(native_session_affinity_key, str)
            or not native_session_affinity_key.strip()
            or len(native_session_affinity_key) > 256
        ):
            raise ValueError(
                "native_session_affinity_key must be a non-empty string "
                "of at most 256 characters, or None."
            )
        self._locations = location_registry
        self._native_session_affinity_key = (
            native_session_affinity_key.strip()
            if native_session_affinity_key is not None else None
        )
        if project_resource_compatibility_validator is not None and not callable(
            project_resource_compatibility_validator
        ):
            raise TypeError("project_resource_compatibility_validator must be callable")
        self._project_resource_compatibility_validator = (
            project_resource_compatibility_validator
        )

    @staticmethod
    def approved_inputs(
        task: TaskRecord,
        events: tuple[Any, ...] | list[Any],
    ) -> tuple[str | None, tuple[str, ...], tuple[str, ...]]:
        if not isinstance(events, (tuple, list)):
            raise TaskExecutionRequestFactoryError(
                "Persisted task events are required to build an execution request."
            )

        proposals = [
            event for event in events
            if getattr(event, "event_type", None) == "task_analysis.proposed"
        ]
        approvals = [
            event for event in events
            if getattr(event, "event_type", None) == "task_analysis.approved"
        ]
        if not proposals or not approvals:
            raise TaskExecutionRequestFactoryError(
                "A durable task-analysis proposal and explicit approval are required."
            )

        proposal = max(proposals, key=lambda event: event.sequence)
        approval = max(approvals, key=lambda event: event.sequence)
        proposal_payload = proposal.payload
        approval_payload = approval.payload
        if not isinstance(proposal_payload, Mapping) or not isinstance(
            approval_payload, Mapping
        ):
            raise TaskExecutionRequestFactoryError(
                "Persisted task-analysis approval evidence is invalid."
            )
        fingerprint = task_request_fingerprint(task.request)
        if (
            proposal.sequence >= approval.sequence
            or proposal_payload.get("request_fingerprint") != fingerprint
            or approval_payload.get("request_fingerprint") != fingerprint
            or proposal_payload.get("analysis_fingerprint")
            != approval_payload.get("analysis_fingerprint")
        ):
            raise TaskExecutionRequestFactoryError(
                "Persisted task-analysis approval is stale or does not match the task."
            )

        task_type = approval_payload.get("task_type")
        capabilities = approval_payload.get("required_capabilities")
        criteria = approval_payload.get("acceptance_criteria")
        if task_type is not None and (
            not isinstance(task_type, str) or not task_type.strip()
        ):
            raise TaskExecutionRequestFactoryError("Approved task type is invalid.")
        for name, values in (
            ("required_capabilities", capabilities),
            ("acceptance_criteria", criteria),
        ):
            if not isinstance(values, list) or any(
                not isinstance(value, str) or not value.strip()
                for value in values
            ):
                raise TaskExecutionRequestFactoryError(
                    f"Approved {name} are invalid."
                )
        if len({value.casefold() for value in capabilities}) != len(capabilities):
            raise TaskExecutionRequestFactoryError(
                "Approved capabilities contain duplicates."
            )
        return task_type, tuple(capabilities), tuple(criteria)

    def __call__(
        self,
        task: TaskRecord,
        attempt: ExecutionAttempt,
        context_result: Any,
        *,
        events: tuple[Any, ...] | list[Any],
    ) -> HarnessExecutionRequest:
        if not isinstance(task, TaskRecord) or not isinstance(
            attempt, ExecutionAttempt
        ):
            raise TypeError("task and attempt must be persisted orchestration records")
        if attempt.task_id != task.id:
            raise TaskExecutionRequestFactoryError(
                "Execution attempt belongs to a different task."
            )
        for name in ("role_id", "harness_id", "model_id"):
            value = getattr(attempt, name, None)
            if not isinstance(value, str) or not value.strip():
                raise TaskExecutionRequestFactoryError(
                    "Persisted execution attempt has no complete "
                    "role/model/harness assignment."
                )
        if getattr(context_result, "task_id", None) != task.id:
            raise TaskExecutionRequestFactoryError(
                "Prepared context belongs to a different task."
            )
        if getattr(context_result, "project_id", None) != task.request.project_id:
            raise TaskExecutionRequestFactoryError(
                "Prepared context project identity does not match the task."
            )
        if task.request.checkout_id is not None and (
            getattr(context_result, "checkout_location_id", None)
            != task.request.checkout_id
        ):
            raise TaskExecutionRequestFactoryError(
                "Prepared context checkout identity does not match the task."
            )
        if getattr(context_result, "required_providers_satisfied", True) is not True:
            raise TaskExecutionRequestFactoryError(
                "A required context provider is unavailable; execution is blocked."
            )

        if self._project_resource_compatibility_validator is not None:
            try:
                self._project_resource_compatibility_validator(task, attempt.harness_id)
            except Exception as exc:
                raise TaskExecutionRequestFactoryError(
                    "Project resource compatibility changed or failed validation before dispatch."
                ) from exc

        task_type, capabilities, approved_criteria = self.approved_inputs(
            task, events
        )
        criteria = tuple(dict.fromkeys(
            (*task.request.acceptance_criteria, *approved_criteria)
        ))
        sections = [
            "# Task",
            task.request.request.strip(),
        ]
        if task.request.intended_outcome:
            sections.extend(["", "## Intended outcome", task.request.intended_outcome])
        sections.extend(["", "## Approved execution assignment", f"Role: {attempt.role_id}"])
        if task_type:
            sections.append(f"Approved task type: {task_type}")
        if task.request.explicit_requirements:
            sections.extend([
                "", "## Explicit requirements",
                *[f"- {value}" for value in task.request.explicit_requirements],
            ])
        if criteria:
            sections.extend([
                "", "## Acceptance criteria",
                *[f"- {value}" for value in criteria],
            ])
        items = tuple(getattr(context_result, "items", ()))
        context_payload = []
        for item in items:
            category = str(getattr(item, "category", "context"))
            title = str(getattr(item, "title", "")).strip()
            body = getattr(item, "content", None)
            if not isinstance(body, str):
                raise TaskExecutionRequestFactoryError(
                    "Prepared context contains an invalid item."
                )
            provenance = getattr(item, "provenance", None)
            context_payload.append({
                "category": category,
                "title": title,
                "content": body,
                "source": getattr(provenance, "source_name", ""),
                "content_path": getattr(provenance, "content_path", None),
            })

        metadata = {
            "harness_id": attempt.harness_id,
            "model": attempt.model_id,
        }
        # Persist compact, content-free Context Engine telemetry with the
        # dispatch request so operators can tell what was actually prepared.
        optimization = getattr(context_result, "optimization", None)
        retrieval = getattr(context_result, "retrieval_metrics", None)
        cache = getattr(context_result, "cache_metrics", None)
        metadata["context_engine"] = {
            "execution_role": getattr(context_result, "execution_role", None),
            "preparation_ms": getattr(context_result, "preparation_ms", 0.0),
            "token_budget": getattr(context_result, "token_budget", None),
            "item_count": len(items),
            "estimated_tokens": getattr(optimization, "final_estimated_tokens", 0),
            "original_estimated_tokens": getattr(
                optimization, "original_estimated_tokens", 0
            ),
            "deduplicated_items": getattr(optimization, "deduplicated_items", 0),
            "omitted_items": getattr(optimization, "omitted_items", 0),
            "compressed_items": getattr(optimization, "compressed_items", 0),
            "rejected_compressions": getattr(optimization, "rejected_compressions", 0),
            "compression_attempted_items": getattr(
                optimization, "compression_attempted_items", 0
            ),
            "compression_tokens_saved": getattr(
                optimization, "compression_tokens_saved", 0
            ),
            "compression_ms": getattr(optimization, "compression_ms", 0.0),
            "optimization_ms": getattr(optimization, "optimization_ms", 0.0),
            "budget_exceeded": getattr(optimization, "budget_exceeded", False),
            "retrieval_requested_path_count": getattr(
                retrieval, "requested_path_count", 0
            ),
            "retrieval_requested_paths_found": getattr(
                retrieval, "requested_paths_found", 0
            ),
            "retrieval_requested_paths_retrieved": getattr(
                retrieval, "requested_paths_retrieved", 0
            ),
            "retrieved_file_count": getattr(retrieval, "retrieved_file_count", 0),
            "retrieved_bytes": getattr(retrieval, "retrieved_bytes", 0),
            "cache_entries": getattr(cache, "entries", 0),
            "cache_bytes": getattr(cache, "bytes", 0),
            "cache_hits": getattr(cache, "hits", 0),
            "cache_misses": getattr(cache, "misses", 0),
            "cache_evictions": getattr(cache, "evictions", 0),
            "providers": tuple({
                "category": diagnostic.category,
                "status": diagnostic.status,
                "required": diagnostic.required,
                "records_received": diagnostic.records_received,
                "records_admitted": diagnostic.records_admitted,
                "records_rejected_scope": diagnostic.records_rejected_scope,
                "records_rejected_invalid": diagnostic.records_rejected_invalid,
            } for diagnostic in getattr(
                context_result, "provider_diagnostics", ()
            )),
        }
        if self._native_session_affinity_key is not None:
            metadata["native_session_affinity_key"] = (
                self._native_session_affinity_key
            )
        checkout_id = getattr(context_result, "checkout_location_id", None)
        if task.request.project_id is not None:
            if not isinstance(checkout_id, str) or not checkout_id.strip():
                raise TaskExecutionRequestFactoryError(
                    "Project-scoped execution requires a verified checkout context."
                )
            try:
                snapshot = self._locations.get_snapshot(
                    task.request.project_id, UUID(checkout_id)
                )
            except Exception as exc:
                raise TaskExecutionRequestFactoryError(
                    "Verified checkout could not be resolved for harness execution."
                ) from exc
            if snapshot.location_id != UUID(checkout_id):
                raise TaskExecutionRequestFactoryError(
                    "Resolved checkout identity changed before execution request creation."
                )
            if not isinstance(snapshot.canonical_path, str) or not snapshot.canonical_path.strip():
                raise TaskExecutionRequestFactoryError(
                    "Verified checkout has no usable working directory."
                )
            metadata["cwd"] = snapshot.canonical_path

        return HarnessExecutionRequest(
            task_id=task.id,
            attempt_id=attempt.id,
            role_id=attempt.role_id,
            prompt="\n".join(sections),
            context={"items": tuple(context_payload)},
            model_id=attempt.model_id,
            project_id=task.request.project_id,
            checkout_id=checkout_id,
            constraints=tuple(task.request.user_constraints),
            metadata=metadata,
            required_capabilities=capabilities,
        )
