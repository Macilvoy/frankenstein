"""Native harness execution coordination."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from math import isfinite
from typing import Any, Callable

from core.orchestrator.models import AttemptStatus, TaskStatus
from core.credentials.redaction import SecretRedactor
from .contracts import ExecutionRecoveryCapability, HarnessExecutionRequest
from .artifacts import (
    HarnessArtifact,
    MAX_ARTIFACTS_PER_EXECUTION,
    MAX_ARTIFACT_TOTAL_BYTES,
    redact_and_validate_artifact,
)


class HarnessExecutionCoordinatorError(RuntimeError):
    """Execution coordination failure."""


_STATUS_MAP = {
    "queued": AttemptStatus.QUEUED,
    "pending": AttemptStatus.QUEUED,
    "running": AttemptStatus.RUNNING,
    "succeeded": AttemptStatus.SUCCEEDED,
    "success": AttemptStatus.SUCCEEDED,
    "completed": AttemptStatus.SUCCEEDED,
    "failed": AttemptStatus.FAILED,
    "error": AttemptStatus.FAILED,
    "interrupted": AttemptStatus.INTERRUPTED,
    "cancelled": AttemptStatus.CANCELLED,
    "canceled": AttemptStatus.CANCELLED,
}

_TERMINAL = {
    AttemptStatus.SUCCEEDED,
    AttemptStatus.FAILED,
    AttemptStatus.INTERRUPTED,
    AttemptStatus.CANCELLED,
}


_CONTEXT_TELEMETRY_INTEGER_FIELDS = (
    "item_count",
    "estimated_tokens",
    "original_estimated_tokens",
    "deduplicated_items",
    "omitted_items",
    "compressed_items",
    "rejected_compressions",
    "compression_attempted_items",
    "compression_tokens_saved",
    "retrieval_requested_path_count",
    "retrieval_requested_paths_found",
    "retrieval_requested_paths_retrieved",
    "retrieved_file_count",
    "retrieved_bytes",
    "cache_entries",
    "cache_bytes",
    "cache_hits",
    "cache_misses",
    "cache_evictions",
)


def _validated_context_engine_telemetry(
    request_metadata: dict[str, Any],
) -> dict[str, Any] | None:
    """Return bounded content-free context metrics; ignore malformed metadata."""
    raw = request_metadata.get("context_engine")
    if not isinstance(raw, dict):
        return None

    result: dict[str, Any] = {}
    role = raw.get("execution_role")
    if role is not None:
        if not isinstance(role, str) or not role.strip() or len(role) > 128:
            return None
        result["execution_role"] = role

    budget = raw.get("token_budget")
    if budget is not None and (
        isinstance(budget, bool) or not isinstance(budget, int) or budget < 1
    ):
        return None
    result["token_budget"] = budget

    for name in _CONTEXT_TELEMETRY_INTEGER_FIELDS:
        value = raw.get(name, 0)
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
            or value > 2_147_483_647
        ):
            return None
        result[name] = value

    for name in ("preparation_ms", "compression_ms", "optimization_ms"):
        value = raw.get(name, 0.0)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not isfinite(value)
            or value < 0
        ):
            return None
        result[name] = float(value)

    budget_exceeded = raw.get("budget_exceeded", False)
    if not isinstance(budget_exceeded, bool):
        return None
    result["budget_exceeded"] = budget_exceeded

    providers = raw.get("providers", ())
    if not isinstance(providers, (tuple, list)) or len(providers) > 16:
        return None
    normalized_providers = []
    for provider in providers:
        if not isinstance(provider, dict):
            return None
        category = provider.get("category")
        status = provider.get("status")
        required = provider.get("required")
        received = provider.get("records_received")
        admitted = provider.get("records_admitted")
        rejected_scope = provider.get("records_rejected_scope", 0)
        rejected_invalid = provider.get("records_rejected_invalid", 0)
        if (
            not isinstance(category, str) or not category.strip() or len(category) > 64
            or not isinstance(status, str) or not status.strip() or len(status) > 64
            or not isinstance(required, bool)
            or isinstance(received, bool) or not isinstance(received, int) or received < 0
            or isinstance(admitted, bool) or not isinstance(admitted, int) or admitted < 0
            or isinstance(rejected_scope, bool) or not isinstance(rejected_scope, int) or rejected_scope < 0
            or isinstance(rejected_invalid, bool) or not isinstance(rejected_invalid, int) or rejected_invalid < 0
            or received > 2_147_483_647 or admitted > 2_147_483_647
            or rejected_scope > 2_147_483_647 or rejected_invalid > 2_147_483_647
        ):
            return None
        normalized_providers.append({
            "category": category,
            "status": status,
            "required": required,
            "records_received": received,
            "records_admitted": admitted,
            "records_rejected_scope": rejected_scope,
            "records_rejected_invalid": rejected_invalid,
        })
    result["providers"] = normalized_providers
    return result


class HarnessExecutionCoordinator:
    """Connect persisted attempts to native harness adapter executions.

    Frankenstein owns attempt persistence and execution identity.
    Adapters retain their native execution loops.

    credential_validator is an authorization check only. It must not
    retrieve, return, or expose raw credential values.
    """

    def __init__(
        self,
        *,
        repository: Any,
        registry: Any,
        credential_validator: Callable[
            [str, HarnessExecutionRequest], None
        ] | None = None,
        artifact_redactor: Any | None = None,
    ) -> None:
        if repository is None or registry is None:
            raise ValueError("repository and registry are required")
        if not callable(getattr(repository, "get_attempts", None)):
            raise TypeError("repository must provide get_attempts")
        if not callable(getattr(repository, "update_attempt", None)):
            raise TypeError("repository must provide update_attempt")
        if not callable(getattr(registry, "get_adapter", None)):
            raise TypeError("registry must provide get_adapter")
        if credential_validator is not None and not callable(
            credential_validator
        ):
            raise TypeError("credential_validator must be callable")

        self._repository = repository
        self._registry = registry
        self._credential_validator = credential_validator
        if artifact_redactor is not None and not callable(
            getattr(artifact_redactor, "redact_artifact", None)
        ):
            raise TypeError("artifact_redactor must provide redact_artifact")
        self._artifact_redactor = artifact_redactor
        self._output_redactors: dict[str, SecretRedactor] = {}
        self._output_redaction_failures: set[str] = set()
        self._completion_store = getattr(registry, "completion_store", None)
        if self._completion_store is not None:
            for method in ("persist_intent", "has_terminal_ack", "mark_acknowledged"):
                if not callable(getattr(self._completion_store, method, None)):
                    raise TypeError(f"completion store must provide {method}()")

    def recovery_capabilities(
        self, harness_id: str
    ) -> frozenset[ExecutionRecoveryCapability]:
        """Return only recovery operations explicitly declared by the adapter."""
        adapter = self._adapter(harness_id)
        declared = getattr(adapter, "recovery_capabilities", frozenset())
        if not isinstance(declared, (set, frozenset, tuple)):
            raise HarnessExecutionCoordinatorError(
                "Adapter recovery_capabilities must be a collection."
            )
        if any(
            not isinstance(item, ExecutionRecoveryCapability)
            for item in declared
        ):
            raise HarnessExecutionCoordinatorError(
                "Adapter declared an unknown execution recovery capability."
            )
        return frozenset(declared)

    def supports_adapter_restoration(self, harness_id: str) -> bool:
        """Whether this configured adapter requires explicit restoration before polling."""
        adapter = self._adapter(harness_id)
        configured = getattr(adapter, "supports_adapter_restoration", None)
        if configured is not None:
            return configured is True
        return callable(getattr(adapter, "restore_existing", None))

    def validate_recovery_identity(
        self, harness_id: str, metadata: dict[str, Any]
    ) -> bool:
        """Delegate native identity validation to the assigned adapter."""
        adapter = self._adapter(harness_id)
        validator = getattr(adapter, "validate_recovery_identity", None)
        if callable(validator):
            return validator(metadata) is True
        if self.supports_adapter_restoration(harness_id):
            return (
                metadata.get("dispatch_state") == "started"
                and isinstance(metadata.get("harness_execution_id"), str)
                and bool(metadata["harness_execution_id"].strip())
            )
        return all(
            isinstance(metadata.get(key), str) and bool(metadata[key].strip())
            for key in (
                "native_process_id", "native_manifest_path", "native_session_id",
            )
        )

    def restore_existing(self, request: HarnessExecutionRequest, *, actor: str = "recovery") -> Any:
        """Restore adapter-local state around an authenticated existing execution."""
        if not isinstance(request, HarnessExecutionRequest):
            raise TypeError("request must be a HarnessExecutionRequest")
        attempt = self._attempt(request.task_id, request.attempt_id)
        metadata = dict(attempt.metadata or {})
        execution_id = self._execution_id(attempt)
        if (
            attempt.status != AttemptStatus.RUNNING
            or metadata.get("dispatch_state") != "started"
            or not execution_id
            or not attempt.harness_id
        ):
            raise HarnessExecutionCoordinatorError("Persisted attempt is not eligible for live restoration.")
        requested_harness = request.metadata.get("harness_id")
        if request.task_id != str(attempt.task_id) or request.attempt_id != str(attempt.id):
            raise HarnessExecutionCoordinatorError("Recovery request task/attempt identity mismatch.")
        if requested_harness not in (None, attempt.harness_id):
            raise HarnessExecutionCoordinatorError("Recovery request harness conflicts with persisted assignment.")
        if request.execution_id not in (None, execution_id):
            raise HarnessExecutionCoordinatorError("Recovery request execution identity conflicts with persistence.")
        request = replace(request, execution_id=execution_id)
        if request.prepared_credentials is not None:
            request.prepared_credentials.close()
            raise HarnessExecutionCoordinatorError("Ephemeral prepared credentials cannot be restored after worker restart.")
        adapter = self._adapter(attempt.harness_id)
        restore = getattr(adapter, "restore_existing", None)
        if not callable(restore):
            raise HarnessExecutionCoordinatorError("Assigned harness adapter cannot restore an existing execution.")
        try:
            execution = restore(request)
        except Exception as exc:
            raise HarnessExecutionCoordinatorError(
                f"Authenticated adapter restoration failed: {type(exc).__name__}"
            ) from exc
        if (
            getattr(execution, "execution_id", None) != execution_id
            or getattr(execution, "task_id", None) != request.task_id
            or getattr(execution, "attempt_id", None) != request.attempt_id
            or getattr(execution, "harness_id", None) != attempt.harness_id
        ):
            raise HarnessExecutionCoordinatorError("Restored adapter execution identity does not match persistence.")
        return execution

    def _attempt(self, task_id: str, attempt_id: str) -> Any:
        for attempt in self._repository.get_attempts(task_id):
            if str(attempt.id) == str(attempt_id):
                return attempt
        raise HarnessExecutionCoordinatorError(
            f"Attempt not found: {attempt_id}"
        )

    def _adapter(self, harness_id: str) -> Any:
        if not isinstance(harness_id, str) or not harness_id.strip():
            raise HarnessExecutionCoordinatorError(
                "A harness identifier is required."
            )
        try:
            adapter = self._registry.get_adapter(harness_id)
        except Exception as exc:
            raise HarnessExecutionCoordinatorError(
                f"Harness adapter unavailable: {harness_id}"
            ) from exc
        if adapter is None:
            raise HarnessExecutionCoordinatorError(
                f"Harness adapter is not registered: {harness_id}"
            )
        if getattr(adapter, "identifier", None) != harness_id:
            raise HarnessExecutionCoordinatorError(
                "Registered adapter identifier does not match the requested harness."
            )
        return adapter

    @staticmethod
    def _execution_id(attempt: Any) -> str | None:
        value = (attempt.metadata or {}).get("harness_execution_id")
        return value if isinstance(value, str) and value else None

    def start(
        self,
        request: HarnessExecutionRequest,
        *,
        actor: str = "worker",
    ) -> Any:
        if not isinstance(request, HarnessExecutionRequest):
            raise TypeError("request must be a HarnessExecutionRequest")

        output_redactor = None
        try:
            attempt = self._attempt(request.task_id, request.attempt_id)
            if (attempt.metadata or {}).get("dispatch_state") in {
                "starting", "started", "ambiguous"
            }:
                raise HarnessExecutionCoordinatorError(
                    "This attempt already has a dispatch record; "
                    "automatic redispatch is blocked."
                )
            if attempt.status != AttemptStatus.QUEUED:
                raise HarnessExecutionCoordinatorError(
                    f"Attempt is not queued: {attempt.status.value}"
                )
    
            requested_harness = request.metadata.get("harness_id")
            harness_id = attempt.harness_id or requested_harness
            if not isinstance(harness_id, str) or not harness_id.strip():
                raise HarnessExecutionCoordinatorError(
                    "Assign harness_id on the attempt or request metadata."
                )
            if attempt.harness_id and requested_harness and (
                attempt.harness_id != requested_harness
            ):
                raise HarnessExecutionCoordinatorError(
                    "Request harness conflicts with the persisted attempt assignment."
                )
    
            adapter = self._adapter(harness_id)
    
            delivery = request.prepared_credentials
            if delivery is not None:
                if request.execution_id != delivery.execution_id:
                    raise HarnessExecutionCoordinatorError(
                        "Prepared credential delivery does not match request execution identity."
                    )
                if delivery.harness_id != harness_id:
                    raise HarnessExecutionCoordinatorError(
                        "Prepared credential delivery does not match assigned harness."
                    )
                if getattr(adapter, "supports_managed_credentials", False) is not True:
                    raise HarnessExecutionCoordinatorError(
                        "Assigned harness does not support a verified model-isolated "
                        "managed credential delivery channel."
                    )
                if getattr(adapter, "supports_output_redaction", False) is not True:
                    raise HarnessExecutionCoordinatorError(
                        "Assigned harness has no verified durable output-redaction boundary."
                    )
    
            if self._credential_validator is not None:
                self._credential_validator(harness_id, request)
            if delivery is not None:
                output_redactor = SecretRedactor(
                    max_buffer_chars=8_000_000,
                    max_chunk_chars=8_000_000,
                )
                try:
                    output_redactor.register_many(
                        delivery.get_credential(item)
                        for item in sorted(delivery.credential_ids)
                    )
                except Exception:
                    output_redactor.abort()
                    output_redactor = None
                    raise HarnessExecutionCoordinatorError(
                        "Execution output redaction could not be initialized."
                    ) from None
    
        except Exception:
            if output_redactor is not None:
                output_redactor.abort()
            if request.prepared_credentials is not None:
                request.prepared_credentials.close()
            raise

        started_at = datetime.now(timezone.utc)
        dispatch_metadata = dict(attempt.metadata or {})
        context_telemetry = _validated_context_engine_telemetry(request.metadata)
        if context_telemetry is not None:
            dispatch_metadata["context_engine"] = context_telemetry
        dispatch_metadata["dispatch_state"] = "starting"
        dispatch_metadata["dispatch_requested_at"] = (
            started_at.isoformat()
        )
        affinity_scope_hash = request.metadata.get(
            "native_session_affinity_scope_hash"
        )
        if isinstance(affinity_scope_hash, str) and affinity_scope_hash:
            dispatch_metadata["native_session_affinity_scope_hash"] = affinity_scope_hash
        dispatch_intent = replace(
            attempt,
            harness_id=harness_id,
            metadata=dispatch_metadata,
        )
        try:
            self._repository.update_attempt(
                dispatch_intent,
                expected_status=AttemptStatus.QUEUED,
                actor=actor,
            )
        except Exception as exc:
            if output_redactor is not None:
                output_redactor.abort()
            if request.prepared_credentials is not None:
                request.prepared_credentials.close()
            raise HarnessExecutionCoordinatorError(
                "Could not persist dispatch intent; harness was not started."
            ) from exc

        try:
            execution = adapter.start(request)
        except Exception as exc:
            if output_redactor is not None:
                output_redactor.abort()
            if request.prepared_credentials is not None:
                request.prepared_credentials.close()
            # A start exception does not prove that native execution
            # never began. Preserve the attempt and block redispatch.
            ambiguous_metadata = dict(dispatch_intent.metadata or {})
            ambiguous_metadata["dispatch_state"] = "ambiguous"
            ambiguous_metadata["dispatch_error_type"] = type(exc).__name__
            cause = exc.__cause__
            if cause is not None:
                ambiguous_metadata["dispatch_error_cause_type"] = type(cause).__name__
                # Keep a bounded operator diagnostic, never an exception repr,
                # command line, local variables, or credential material.
                detail = str(cause).replace("\\r", " ").replace("\\n", " ").strip()
                if detail:
                    ambiguous_metadata["dispatch_error_detail"] = detail[:240]
            ambiguous_metadata["dispatch_ambiguous_at"] = (
                datetime.now(timezone.utc).isoformat()
            )
            ambiguous = replace(
                dispatch_intent,
                metadata=ambiguous_metadata,
                harness_id=harness_id,
            )
            try:
                self._repository.update_attempt(
                    ambiguous,
                    expected_status=AttemptStatus.QUEUED,
                    actor=actor,
                )
            except Exception as persist_exc:
                raise HarnessExecutionCoordinatorError(
                    "Native dispatch outcome is uncertain and ambiguity "
                    "could not be persisted. Do not retry this attempt."
                ) from persist_exc
            raise HarnessExecutionCoordinatorError(
                "Native dispatch outcome is ambiguous; automatic retry "
                "is blocked pending reconciliation."
            ) from exc

        execution_id = getattr(execution, "execution_id", None)
        identity_mismatch = (
            request.execution_id is not None
            and execution_id != request.execution_id
        )
        if not isinstance(execution_id, str) or not execution_id or identity_mismatch:
            if output_redactor is not None:
                output_redactor.abort()
            if request.prepared_credentials is not None:
                request.prepared_credentials.close()
            if identity_mismatch and isinstance(execution_id, str) and execution_id:
                try:
                    adapter.cancel(execution_id)
                except Exception:
                    pass
            ambiguous_metadata = dict(dispatch_intent.metadata or {})
            ambiguous_metadata["dispatch_state"] = "ambiguous"
            ambiguous_metadata["dispatch_error_type"] = (
                "ExecutionIdentityMismatch"
                if identity_mismatch else "MissingExecutionIdentifier"
            )
            ambiguous_metadata["dispatch_ambiguous_at"] = (
                datetime.now(timezone.utc).isoformat()
            )
            ambiguous = replace(
                dispatch_intent,
                metadata=ambiguous_metadata,
                harness_id=harness_id,
            )
            try:
                self._repository.update_attempt(
                    ambiguous,
                    expected_status=AttemptStatus.QUEUED,
                    actor=actor,
                )
            except Exception as persist_exc:
                raise HarnessExecutionCoordinatorError(
                    "Adapter returned no execution ID and ambiguity "
                    "could not be persisted. Do not retry this attempt."
                ) from persist_exc
            if identity_mismatch:
                message = (
                    "Adapter execution identity is mismatched; dispatch is "
                    "ambiguous and automatic retry is blocked."
                )
            else:
                message = (
                    "Adapter returned no execution ID; dispatch is ambiguous "
                    "and automatic retry is blocked."
                )
            raise HarnessExecutionCoordinatorError(message)

        metadata = dict(dispatch_intent.metadata or {})
        metadata["harness_execution_id"] = execution_id
        metadata["managed_secret_artifact_redaction_required"] = delivery is not None
        metadata["dispatch_state"] = "started"
        metadata["dispatch_confirmed_at"] = (
            datetime.now(timezone.utc).isoformat()
        )
        declared_recovery = getattr(adapter, "recovery_capabilities", frozenset())
        if not isinstance(declared_recovery, (set, frozenset, tuple)) or any(
            not isinstance(item, ExecutionRecoveryCapability)
            for item in declared_recovery
        ):
            raise HarnessExecutionCoordinatorError(
                "Adapter declared invalid execution recovery capabilities."
            )
        metadata["execution_recovery_capabilities"] = sorted(
            capability.value for capability in declared_recovery
        )

        native_session_id = getattr(execution, "native_session_id", None)
        if isinstance(native_session_id, str) and native_session_id:
            metadata["native_session_id"] = native_session_id

        # Persist only explicitly approved execution identifiers. Provider-
        # specific metadata translation stays with the assigned adapter.
        serializer = getattr(adapter, "persisted_execution_metadata", None)
        persisted_metadata = serializer(execution) if callable(serializer) else None
        if persisted_metadata is None:
            native_metadata = getattr(execution, "metadata", None)
            persisted_metadata = {}
            if isinstance(native_metadata, dict):
                for source_key, target_key in (
                    ("process_id", "native_process_id"),
                    ("dispatch_mode", "native_dispatch_mode"),
                    ("process_started_at", "native_process_started_at"),
                    ("manifest_path", "native_manifest_path"),
                    ("event_log_path", "native_event_log_path"),
                    ("output_path", "native_output_path"),
                ):
                    value = native_metadata.get(source_key)
                    if isinstance(value, str) and value.strip():
                        persisted_metadata[target_key] = value
        if not isinstance(persisted_metadata, dict):
            raise HarnessExecutionCoordinatorError(
                "Adapter returned invalid persisted execution metadata."
            )
        # Request-delivery evidence is a shared, content-free contract field.
        # Preserve it even when a provider supplies its own identity serializer.
        native_metadata = getattr(execution, "metadata", None)
        if isinstance(native_metadata, dict):
            for key, value in native_metadata.items():
                if (
                    isinstance(key, str)
                    and key.startswith("frank_request_delivery_")
                    and isinstance(value, str)
                    and value.strip()
                ):
                    persisted_metadata[key] = value
        for key, value in persisted_metadata.items():
            if (
                isinstance(key, str)
                and key.strip()
                and isinstance(value, str)
                and value.strip()
            ):
                metadata[key.strip()[:128]] = value.strip()[:2048]

        updated = replace(
            attempt,
            status=AttemptStatus.RUNNING,
            harness_id=harness_id,
            started_at=started_at,
            finished_at=None,
            failure_category=None,
            metadata=metadata,
        )

        try:
            self._repository.update_attempt(
                updated,
                expected_status=AttemptStatus.QUEUED,
                actor=actor,
            )
        except Exception as exc:
            if output_redactor is not None:
                output_redactor.abort()
            # The native execution may already exist. Best-effort cancellation
            # prevents an untracked execution from continuing indefinitely.
            try:
                adapter.cancel(execution_id)
            except Exception:
                pass
            if request.prepared_credentials is not None:
                request.prepared_credentials.close()
            raise HarnessExecutionCoordinatorError(
                "Native execution started but persistence failed; "
                "cancellation was attempted."
            ) from exc

        if output_redactor is not None:
            self._output_redactors[execution_id] = output_redactor

        return execution

    def _mark_output_redaction_failed(
        self, attempt: Any, execution_id: str, *, actor: str
    ) -> Any:
        self._output_redaction_failures.add(execution_id)
        metadata = dict(attempt.metadata or {})
        metadata["output_redaction_state"] = "failed"
        metadata["output_redaction_failed_at"] = datetime.now(
            timezone.utc
        ).isoformat()
        updated = replace(attempt, metadata=metadata)
        try:
            self._repository.update_attempt(
                updated,
                expected_status=attempt.status,
                actor=actor,
            )
        except Exception:
            raise HarnessExecutionCoordinatorError(
                "Output redaction failed and its failure state could not be persisted; "
                "result access remains blocked in this worker."
            ) from None
        return updated

    def _collect_terminal_artifacts(
        self, attempt: Any, adapter: Any, execution_id: str, *, actor: str
    ) -> Any:
        """Persist a complete, verified, redacted artifact set or none."""
        metadata = dict(attempt.metadata or {})
        collection_state = metadata.get("artifact_collection_state")
        if collection_state in {"stored", "empty"}:
            return attempt
        if collection_state == "blocked" and self._artifact_redactor is None:
            return attempt
        list_artifacts = getattr(adapter, "list_artifacts", None)
        read_artifact = getattr(adapter, "read_artifact", None)
        if not callable(list_artifacts) or not callable(read_artifact):
            return attempt

        def record(state: str, failure_type: str | None = None) -> Any:
            next_metadata = dict(attempt.metadata or {})
            next_metadata["artifact_collection_state"] = state
            if failure_type is not None:
                next_metadata["artifact_collection_failure_type"] = failure_type
            else:
                next_metadata.pop("artifact_collection_failure_type", None)
            updated = replace(attempt, metadata=next_metadata)
            try:
                self._repository.update_attempt(
                    updated, expected_status=attempt.status, actor=actor
                )
            except Exception:
                return attempt
            return updated

        if self._artifact_redactor is None:
            return record("blocked", "ArtifactRedactorUnavailable")
        if (
            metadata.get("managed_secret_artifact_redaction_required") is True
            and execution_id not in self._output_redactors
        ):
            return record("blocked", "ManagedSecretRedactorUnavailable")

        try:
            listed = list_artifacts(execution_id)
            if not isinstance(listed, tuple) or len(listed) > MAX_ARTIFACTS_PER_EXECUTION:
                raise ValueError("Invalid or excessive artifact listing")
            seen: set[str] = set()
            declared_total = 0
            staged = []
            for artifact in listed:
                if not isinstance(artifact, HarnessArtifact) or artifact.artifact_id in seen:
                    raise ValueError("Invalid or duplicate artifact metadata")
                seen.add(artifact.artifact_id)
                declared_total += artifact.size_bytes
                if declared_total > MAX_ARTIFACT_TOTAL_BYTES:
                    raise ValueError("Artifact set exceeds aggregate size limit")
            for artifact in listed:
                raw_content = read_artifact(execution_id, artifact.artifact_id)
                staged.append(
                    redact_and_validate_artifact(
                        artifact,
                        raw_content,
                        self._artifact_redactor,
                        secret_redactor=self._output_redactors.get(execution_id),
                    )
                )
            safe_total = sum(item.size_bytes for item, _ in staged)
            if safe_total > MAX_ARTIFACT_TOTAL_BYTES:
                raise ValueError("Redacted artifact set exceeds aggregate size limit")
            writer = getattr(self._repository, "save_execution_artifacts", None)
            if staged and not callable(writer):
                raise RuntimeError("Artifact repository is unavailable")
            if staged:
                writer(
                    attempt.task_id, attempt.id, tuple(staged), status=attempt.status
                )
            return record("stored" if staged else "empty")
        except Exception as exc:
            # Never attach adapter paths, metadata, bytes, or exception text to task state.
            return record("failed", type(exc).__name__)

    def poll(
        self,
        task_id: str,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> Any:
        attempt = self._attempt(task_id, attempt_id)
        execution_id = self._execution_id(attempt)
        redaction_blocked = (
            (attempt.metadata or {}).get("output_redaction_state") == "failed"
            or bool(
                execution_id
                and execution_id in self._output_redaction_failures
            )
        )

        if not execution_id or not attempt.harness_id:
            raise HarnessExecutionCoordinatorError(
                "Attempt has no persisted native execution identity."
            )

        adapter = self._adapter(attempt.harness_id)

        try:
            result = adapter.get_result(execution_id)
        except Exception as exc:
            raise HarnessExecutionCoordinatorError(
                f"Harness result lookup failed: {type(exc).__name__}"
            ) from exc

        output_redactor = (
            None if redaction_blocked
            else self._output_redactors.get(execution_id)
        )
        if redaction_blocked:
            result = replace(result, output="")
        elif output_redactor is not None:
            raw_output = getattr(result, "output", "")
            if not isinstance(raw_output, str) or len(raw_output) > 8_000_000:
                output_redactor.abort()
                self._output_redactors.pop(execution_id, None)
                attempt = self._mark_output_redaction_failed(
                    attempt, execution_id, actor=actor
                )
                redaction_blocked = True
                result = replace(result, output="")
            else:
                try:
                    safe_output = output_redactor.redact_text(raw_output)
                    result = replace(result, output=safe_output)
                except Exception:
                    output_redactor.abort()
                    self._output_redactors.pop(execution_id, None)
                    attempt = self._mark_output_redaction_failed(
                        attempt, execution_id, actor=actor
                    )
                    redaction_blocked = True
                    result = replace(result, output="")

        result_metadata = getattr(result, "metadata", None)
        native_session_id = (
            result_metadata.get("native_session_id")
            if isinstance(result_metadata, dict) else None
        )
        if isinstance(native_session_id, str) and native_session_id.strip():
            current_metadata = dict(attempt.metadata or {})
            existing_session_id = current_metadata.get("native_session_id")
            if existing_session_id not in (None, native_session_id):
                raise HarnessExecutionCoordinatorError(
                    "Harness returned a different native session ID for an assigned session."
                )
            if existing_session_id is None:
                current_metadata["native_session_id"] = native_session_id
                updated_session = replace(attempt, metadata=current_metadata)
                self._repository.update_attempt(
                    updated_session, expected_status=attempt.status, actor=actor
                )
                attempt = updated_session

        raw_status = getattr(result, "status", None)
        raw_status = getattr(raw_status, "value", raw_status)

        if not isinstance(raw_status, str):
            raise HarnessExecutionCoordinatorError(
                "Harness returned an invalid result status."
            )

        next_status = _STATUS_MAP.get(raw_status.lower())
        if next_status is None:
            raise HarnessExecutionCoordinatorError(
                f"Unsupported harness result status: {raw_status}"
            )

        def persist_terminal_output() -> None:
            if redaction_blocked:
                return
            writer = getattr(self._repository, "save_execution_result", None)
            if not callable(writer):
                return
            output = getattr(result, "output", "")
            if not isinstance(output, str):
                raise HarnessExecutionCoordinatorError(
                    "Harness returned non-text execution output; result was not persisted."
                )
            if len(output) > 1_000_000:
                marker = "[Earlier output truncated]\n"
                output = marker + output[-(1_000_000 - len(marker)):]
            try:
                writer(task_id, attempt_id, output, status=next_status)
            except Exception as exc:
                if output_redactor is not None:
                    output_redactor.abort()
                    self._output_redactors.pop(execution_id, None)
                raise HarnessExecutionCoordinatorError(
                    "Redacted execution output could not be persisted; "
                    "terminal result retrieval remains unavailable."
                ) from exc

        if attempt.status in _TERMINAL:
            if next_status != attempt.status:
                raise HarnessExecutionCoordinatorError(
                    "Harness result conflicts with the terminal attempt status."
                )
            persist_terminal_output()
            attempt = self._collect_terminal_artifacts(
                attempt, adapter, execution_id, actor=actor
            )
            if output_redactor is not None and execution_id in self._output_redactors:
                output_redactor.abort()
                self._output_redactors.pop(execution_id, None)
            return result

        # A native execution must not move backwards from running to queued.
        if (
            attempt.status == AttemptStatus.RUNNING
            and next_status == AttemptStatus.QUEUED
        ):
            raise HarnessExecutionCoordinatorError(
                "Harness reported a regressive queued status."
            )

        if next_status != attempt.status:
            now = datetime.now(timezone.utc)
            metadata = dict(attempt.metadata or {})
            reconciled_at = datetime.now(timezone.utc)
            metadata["last_native_status"] = raw_status.lower()
            metadata["last_reconciled_at"] = reconciled_at.isoformat()
            if next_status in _TERMINAL:
                metadata["native_finished_at"] = (
                    getattr(result, "finished_at", None).isoformat()
                    if getattr(result, "finished_at", None) is not None
                    else reconciled_at.isoformat()
                )
            updated = replace(
                attempt,
                status=next_status,
                metadata=metadata,
                finished_at=now if next_status in _TERMINAL else None,
                failure_category=(
                    getattr(result, "error_category", None)
                    if next_status == AttemptStatus.FAILED
                    else None
                ),
            )
            self._repository.update_attempt(
                updated,
                expected_status=attempt.status,
                actor=actor,
            )
            attempt = updated

        if next_status in _TERMINAL:
            persist_terminal_output()
            attempt = self._collect_terminal_artifacts(
                attempt, adapter, execution_id, actor=actor
            )
            if output_redactor is not None and execution_id in self._output_redactors:
                output_redactor.abort()
                self._output_redactors.pop(execution_id, None)

        # Output is stored separately from attempt metadata and remains task-authorized.
        return result

    def completion_ack_required(self, task_id: str, attempt_id: str) -> bool:
        """Whether the assigned adapter requires a post-finalization acknowledgement."""
        attempt = self._attempt(task_id, attempt_id)
        if not attempt.harness_id or not self._execution_id(attempt):
            return False
        adapter = self._adapter(attempt.harness_id)
        required = getattr(adapter, "requires_completion_acknowledgement", None)
        if required is not None:
            return required is True
        return callable(getattr(adapter, "acknowledge_terminal", None))

    def persist_completion_ack_intent(self, task_id: str, attempt_id: str) -> bool:
        """Persist an adapter completion-ack intent before task finalization."""
        if not self.completion_ack_required(task_id, attempt_id):
            return False
        store = self._completion_store
        if store is None:
            raise HarnessExecutionCoordinatorError(
                "Execution completion acknowledgement requires a configured durable store."
            )
        accepted = store.persist_intent(task_id, attempt_id)
        if accepted is not True:
            raise HarnessExecutionCoordinatorError(
                "Execution completion acknowledgement intent was not durably accepted."
            )
        return True

    def acknowledge_completion(self, task_id: str, attempt_id: str) -> bool:
        """Acknowledge adapter-owned execution only after task finalization."""
        if not self.completion_ack_required(task_id, attempt_id):
            return False
        attempt = self._attempt(task_id, attempt_id)
        if attempt.status not in _TERMINAL:
            raise HarnessExecutionCoordinatorError(
                "Execution acknowledgement requires a persisted terminal attempt."
            )
        execution_id = self._execution_id(attempt)
        if not execution_id or not attempt.harness_id:
            raise HarnessExecutionCoordinatorError(
                "Terminal attempt has no persisted harness execution identity."
            )
        adapter = self._adapter(attempt.harness_id)
        acknowledge = getattr(adapter, "acknowledge_terminal", None)
        if not callable(acknowledge):
            return False
        task_reader = getattr(self._repository, "get_task", None)
        if not callable(task_reader):
            raise HarnessExecutionCoordinatorError(
                "Task repository cannot verify worker-owned task finalization."
            )
        task = task_reader(task_id)
        if (
            task is None
            or str(getattr(task, "current_attempt_id", "")) != str(attempt_id)
            or getattr(task, "status", None) not in {
                TaskStatus.COMPLETED, TaskStatus.FAILED,
                TaskStatus.CANCELLED, TaskStatus.WAITING,
            }
        ):
            raise HarnessExecutionCoordinatorError(
                "Execution acknowledgement requires the matching task to be finalized."
            )
        try:
            acknowledge(execution_id)
        except Exception as exc:
            # A lost response may follow a successful durable remote commit.
            # Confirm it from the persisted execution evidence before retrying.
            store = self._completion_store
            confirmed = False
            if store is not None:
                try:
                    confirmed = store.has_terminal_ack(
                        execution_id=execution_id,
                        task_id=task_id,
                        attempt_id=attempt_id,
                    ) is True
                except Exception:
                    confirmed = False
            if not confirmed:
                detail = " ".join(str(exc).split())[:500]
                raise HarnessExecutionCoordinatorError(
                    "Execution completion acknowledgement failed: "
                    f"{type(exc).__name__}: {detail}"
                ) from exc
        store = self._completion_store
        if store is not None:
            marked = store.mark_acknowledged(execution_id)
            if marked is not True:
                raise HarnessExecutionCoordinatorError(
                    "Execution acknowledgement succeeded but durable confirmation failed."
                )
        return True

    # Compatibility aliases for callers from the M31 detached-supervisor slice.
    def supervisor_ack_required(self, task_id: str, attempt_id: str) -> bool:
        return self.completion_ack_required(task_id, attempt_id)

    def acknowledge_terminal(self, task_id: str, attempt_id: str) -> bool:
        return self.acknowledge_completion(task_id, attempt_id)

    def execution_snapshot(
        self,
        task_id: str,
        attempt_id: str,
    ) -> dict[str, object]:
        """Return a safe snapshot of persisted execution lifecycle state."""
        attempt = self._attempt(task_id, attempt_id)
        metadata = attempt.metadata or {}

        return {
            "task_id": str(attempt.task_id),
            "attempt_id": str(attempt.id),
            "status": attempt.status.value,
            "harness_id": attempt.harness_id,
            "execution_id": self._execution_id(attempt),
            "native_session_id": metadata.get("native_session_id"),
            "native_process_id": metadata.get("native_process_id"),
            "native_dispatch_mode": metadata.get("native_dispatch_mode"),
            "native_process_started_at": metadata.get("native_process_started_at"),
            "native_manifest_path": metadata.get("native_manifest_path"),
            "native_event_log_path": metadata.get("native_event_log_path"),
            "native_output_path": metadata.get("native_output_path"),
            "dispatch_state": metadata.get("dispatch_state", "not_started"),
            "dispatch_ambiguous": metadata.get("dispatch_state") in {
                "starting", "ambiguous"
            },
            "dispatch_error_type": metadata.get("dispatch_error_type"),
            "dispatch_ambiguous_at": metadata.get("dispatch_ambiguous_at"),
            "dispatch_requested_at": metadata.get("dispatch_requested_at"),
            "dispatch_confirmed_at": metadata.get("dispatch_confirmed_at"),
            "dispatch_failed_at": metadata.get("dispatch_failed_at"),
            "last_native_status": metadata.get("last_native_status"),
            "last_reconciled_at": metadata.get("last_reconciled_at"),
            "native_finished_at": metadata.get("native_finished_at"),
            "started_at": (
                attempt.started_at.isoformat()
                if attempt.started_at else None
            ),
            "finished_at": (
                attempt.finished_at.isoformat()
                if attempt.finished_at else None
            ),
            "failure_category": attempt.failure_category,
        }


    def reconcile_attempt(
        self,
        task_id: str,
        attempt_id: str,
        *,
        actor: str = "reconciler",
    ) -> dict[str, object]:
        """Reconcile persisted native dispatch without unsafe redispatch."""
        attempt = self._attempt(task_id, attempt_id)
        metadata = attempt.metadata or {}
        dispatch_state = metadata.get("dispatch_state")
        execution_id = self._execution_id(attempt)

        ambiguous = (
            dispatch_state in {"starting", "ambiguous"}
            or (dispatch_state == "started" and not execution_id)
            or (
                attempt.status == AttemptStatus.RUNNING
                and not execution_id
            )
        )

        if ambiguous and not execution_id:
            snapshot = self.execution_snapshot(task_id, attempt_id)
            snapshot["reconciliation_required"] = True
            snapshot["dispatch_ambiguous"] = True
            snapshot["diagnostic"] = (
                "The native dispatch outcome cannot be established from "
                "persisted state. Do not redispatch or mark this attempt "
                "retryable until the native harness has been inspected."
            )
            return snapshot

        if dispatch_state == "failed" and not execution_id:
            snapshot = self.execution_snapshot(task_id, attempt_id)
            snapshot["reconciliation_required"] = False
            snapshot["dispatch_ambiguous"] = False
            snapshot["diagnostic"] = (
                "The adapter recorded a definite dispatch failure."
            )
            return snapshot

        if execution_id:
            if dispatch_state not in {"started", "ambiguous"}:
                snapshot = self.execution_snapshot(task_id, attempt_id)
                snapshot["reconciliation_required"] = True
                snapshot["diagnostic"] = (
                    "An execution identifier exists with an unexpected "
                    "dispatch state. Manual reconciliation is required."
                )
                return snapshot

            self.poll(task_id, attempt_id, actor=actor)
            snapshot = self.execution_snapshot(task_id, attempt_id)
            snapshot["reconciliation_required"] = False
            snapshot["dispatch_ambiguous"] = False
            return snapshot

        snapshot = self.execution_snapshot(task_id, attempt_id)
        snapshot["reconciliation_required"] = False
        snapshot["dispatch_ambiguous"] = False
        return snapshot

    def cancel(
        self,
        task_id: str,
        attempt_id: str,
    ) -> Any:
        attempt = self._attempt(task_id, attempt_id)
        execution_id = self._execution_id(attempt)

        if not execution_id or not attempt.harness_id:
            raise HarnessExecutionCoordinatorError(
                "Attempt has no native execution identity."
            )
        if attempt.status in _TERMINAL:
            return False

        adapter = self._adapter(attempt.harness_id)
        try:
            # Polling confirms the actual native terminal state.
            return adapter.cancel(execution_id)
        except Exception as exc:
            raise HarnessExecutionCoordinatorError(
                f"Harness cancellation failed: {type(exc).__name__}"
            ) from exc
