from __future__ import annotations

from dataclasses import asdict, replace
from hashlib import sha256
from math import isfinite
from datetime import datetime, timezone
from uuid import uuid4
import json
import re
from typing import Any, Mapping

from core.evaluation.contracts import (
    EvaluationExperiment,
    TaskEvaluationMetrics,
    WorkflowEvaluationComparison,
    compare_workflow_evaluation_variants,
    summarize_workflow_evaluations,
)
from core.orchestrator.database import DatabaseRuntime


class EvaluationStoreError(RuntimeError):
    """A durable evaluation record could not be stored or loaded."""


class EvaluationExperimentNotFound(EvaluationStoreError):
    """The requested evaluation experiment does not exist."""


class EvaluationRecordConflict(EvaluationStoreError):
    """A duplicate or over-budget evaluation record was rejected."""


def _json_object(value: Any) -> Mapping[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, Mapping):
        raise EvaluationStoreError("Persisted evaluation JSON is invalid.")
    return value


def _json_text(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _experiment_payload(experiment: EvaluationExperiment) -> dict[str, Any]:
    value = asdict(experiment)
    value["created_at"] = experiment.created_at.isoformat()
    return value


def _experiment_from_payload(value: Any) -> EvaluationExperiment:
    payload = dict(_json_object(value))
    for name in (
        "comparison_variants", "control_conditions", "metric_names",
        "success_criteria", "regression_criteria",
    ):
        payload[name] = tuple(payload[name])
    for name in ("variant_fingerprints", "workload_versions", "fixture_fingerprints"):
        if name in payload:
            payload[name] = tuple(tuple(item) for item in payload[name])
    payload["created_at"] = datetime.fromisoformat(payload["created_at"])
    return EvaluationExperiment(**payload)


def _sample_payload(sample: TaskEvaluationMetrics) -> dict[str, Any]:
    value = asdict(sample)
    value["measured_at"] = sample.measured_at.isoformat()
    if sample.quality_assessed_at is not None:
        value["quality_assessed_at"] = sample.quality_assessed_at.isoformat()
    return value


def _sample_from_payload(value: Any) -> TaskEvaluationMetrics:
    payload = dict(_json_object(value))
    payload["measured_at"] = datetime.fromisoformat(payload["measured_at"])
    if payload.get("quality_assessed_at") is not None:
        payload["quality_assessed_at"] = datetime.fromisoformat(payload["quality_assessed_at"])
    if "quality_evidence_references" in payload:
        payload["quality_evidence_references"] = tuple(payload["quality_evidence_references"])
    return TaskEvaluationMetrics(**payload)


class PostgresEvaluationStore:
    """Non-owning PostgreSQL store for immutable experiment and run records."""

    __slots__ = ("database", "_schema", "_sealed")

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_sealed", False):
            raise AttributeError("Evaluation store configuration is immutable.")
        object.__setattr__(self, name, value)

    def __init__(self, database: DatabaseRuntime) -> None:
        if not isinstance(database, DatabaseRuntime):
            raise TypeError("A DatabaseRuntime is required.")
        schema = database.settings.schema
        if not isinstance(schema, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError("Invalid database schema.")
        self.database = database
        self._schema = f'"{schema}"'
        self._sealed = True

    @property
    def _experiments(self) -> str:
        return f"{self._schema}.frank_evaluation_experiments"

    @property
    def _samples(self) -> str:
        return f"{self._schema}.frank_evaluation_samples"

    @property
    def _runs(self) -> str:
        return f"{self._schema}.frank_evaluation_runs"

    def create_experiment(self, experiment: EvaluationExperiment) -> EvaluationExperiment:
        if not isinstance(experiment, EvaluationExperiment):
            raise TypeError("An EvaluationExperiment is required.")
        self._validate_experiment_id(experiment.experiment_id)
        payload = _json_text(_experiment_payload(experiment))
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""INSERT INTO {self._experiments}
                        (experiment_id, created_at, definition)
                        VALUES (%s, %s, %s::jsonb)
                        ON CONFLICT (experiment_id) DO NOTHING
                        RETURNING experiment_id""",
                    (experiment.experiment_id, experiment.created_at, payload),
                )
                if cursor.fetchone() is None:
                    raise EvaluationRecordConflict("The experiment identifier already exists.")
        return experiment

    def get_experiment(self, experiment_id: str) -> EvaluationExperiment:
        self._validate_experiment_id(experiment_id)
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT definition FROM {self._experiments} WHERE experiment_id = %s",
                    (experiment_id,),
                )
                row = cursor.fetchone()
        if row is None:
            raise EvaluationExperimentNotFound("The evaluation experiment was not found.")
        experiment = _experiment_from_payload(row[0])
        if experiment.experiment_id != experiment_id:
            raise EvaluationStoreError("Persisted experiment identity does not match its database key.")
        return experiment

    def list_experiments(self, *, limit: int = 100) -> tuple[EvaluationExperiment, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000.")
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT definition FROM {self._experiments}
                        ORDER BY created_at DESC, experiment_id LIMIT %s""",
                    (limit,),
                )
                rows = cursor.fetchall()
        return tuple(_experiment_from_payload(row[0]) for row in rows)

    def record_sample(
        self,
        experiment_id: str,
        sample: TaskEvaluationMetrics,
    ) -> TaskEvaluationMetrics:
        self._validate_experiment_id(experiment_id)
        if not isinstance(sample, TaskEvaluationMetrics):
            raise TypeError("A TaskEvaluationMetrics record is required.")
        storage_limits = {
            "run_id": 128, "task_id": 512, "workload_id": 256,
            "dataset_version": 128, "variant": 128,
        }
        for field_name, maximum in storage_limits.items():
            if len(getattr(sample, field_name)) > maximum:
                raise ValueError(f"{field_name} exceeds the durable storage limit.")
        payload = _json_text(_sample_payload(sample))
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                # Serialize writes per experiment so max_runs and pinned variant
                # membership cannot be bypassed by concurrent local workers.
                cursor.execute(
                    f"SELECT definition FROM {self._experiments} WHERE experiment_id = %s FOR UPDATE",
                    (experiment_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    raise EvaluationExperimentNotFound("The evaluation experiment was not found.")
                experiment = _experiment_from_payload(row[0])
                if experiment.experiment_id != experiment_id:
                    raise EvaluationStoreError("Persisted experiment identity does not match its database key.")
                if sample.variant not in {
                    experiment.baseline_variant, *experiment.comparison_variants,
                }:
                    raise ValueError("The sample variant is not part of the experiment.")
                if (sample.workload_id, sample.dataset_version) not in set(experiment.workload_versions):
                    raise ValueError("The sample workload version is not pinned by the experiment.")
                cursor.execute(
                    f"SELECT COUNT(*) FROM {self._runs} WHERE experiment_id = %s",
                    (experiment_id,),
                )
                count = cursor.fetchone()[0]
                if count >= experiment.max_runs:
                    raise EvaluationRecordConflict("The experiment max_runs budget is exhausted.")
                cursor.execute(
                    f"""INSERT INTO {self._runs}
                        (experiment_id, run_id, task_id, workload_id, dataset_version,
                         variant, state, started_at, finished_at)
                        VALUES (%s, %s, %s, %s, %s, %s, 'completed', %s, %s)
                        ON CONFLICT (experiment_id, run_id) DO NOTHING
                        RETURNING run_id""",
                    (experiment_id, sample.run_id, sample.task_id, sample.workload_id,
                     sample.dataset_version, sample.variant, datetime.now(timezone.utc), datetime.now(timezone.utc)),
                )
                if cursor.fetchone() is None:
                    raise EvaluationRecordConflict("The run identifier already exists in this experiment.")
                cursor.execute(
                    f"""INSERT INTO {self._samples}
                        (experiment_id, run_id, task_id, workload_id, dataset_version,
                         variant, outcome, measured_at, metrics)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                        ON CONFLICT (experiment_id, run_id) DO NOTHING
                        RETURNING run_id""",
                    (
                        experiment_id, sample.run_id, sample.task_id,
                        sample.workload_id, sample.dataset_version, sample.variant,
                        sample.outcome, sample.measured_at, payload,
                    ),
                )
                if cursor.fetchone() is None:
                    raise EvaluationRecordConflict("The run identifier already exists in this experiment.")
        return sample

    def list_samples(
        self,
        experiment_id: str,
        *,
        variant: str | None = None,
        limit: int = 1000,
        quality_source: str = "deterministic",
    ) -> tuple[TaskEvaluationMetrics, ...]:
        self._validate_experiment_id(experiment_id)
        self.get_experiment(experiment_id)
        if not isinstance(quality_source, str) or quality_source not in {"deterministic", "latest-human"}:
            raise ValueError("quality_source must be deterministic or latest-human.")
        if variant is not None and (
            not isinstance(variant, str) or not variant.strip() or variant != variant.strip()
        ):
            raise ValueError("variant must be a non-empty trimmed string or None.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100000:
            raise ValueError("limit must be between 1 and 100000.")
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                if quality_source == "deterministic":
                    if variant is None:
                        cursor.execute(
                            f"""SELECT metrics FROM {self._samples}
                                WHERE experiment_id = %s
                                ORDER BY measured_at, run_id LIMIT %s""",
                            (experiment_id, limit),
                        )
                    else:
                        cursor.execute(
                            f"""SELECT metrics FROM {self._samples}
                                WHERE experiment_id = %s AND variant = %s
                                ORDER BY measured_at, run_id LIMIT %s""",
                            (experiment_id, variant, limit),
                        )
                    rows = cursor.fetchall()
                else:
                    where_variant = "" if variant is None else " AND s.variant = %s"
                    parameters = (experiment_id, limit) if variant is None else (experiment_id, variant, limit)
                    cursor.execute(
                        f"""SELECT s.metrics, r.reviewer_id, r.assessed_at,
                                   r.criteria, r.evidence_references, r.quality_score
                            FROM {self._samples} AS s
                            LEFT JOIN LATERAL (
                                SELECT reviewer_id, assessed_at, criteria,
                                       evidence_references, quality_score
                                FROM {self._quality_reviews}
                                WHERE experiment_id = s.experiment_id AND run_id = s.run_id
                                ORDER BY assessed_at DESC, review_id DESC
                                LIMIT 1
                            ) AS r ON TRUE
                            WHERE s.experiment_id = %s{where_variant}
                            ORDER BY s.measured_at, s.run_id LIMIT %s""",
                        parameters,
                    )
                    rows = cursor.fetchall()
        if quality_source == "deterministic":
            return tuple(_sample_from_payload(row[0]) for row in rows)
        reviewed = []
        for row in rows:
            sample = _sample_from_payload(row[0])
            reviewer_id, assessed_at, criteria, evidence, score = row[1:]
            if reviewer_id is None:
                reviewed.append(replace(
                    sample,
                    acceptance_criteria_total=None,
                    acceptance_criteria_passed=None,
                    quality_score=None,
                    quality_evaluator_id=None,
                    quality_evidence_references=(),
                    quality_assessed_at=None,
                ))
                continue
            if isinstance(criteria, str):
                criteria = json.loads(criteria)
            if isinstance(evidence, str):
                evidence = json.loads(evidence)
            if not isinstance(criteria, list) or not isinstance(evidence, list):
                raise EvaluationStoreError("Persisted human quality review JSON is invalid.")
            from core.evaluation.quality import AcceptanceCriterionResult
            try:
                criterion_results = tuple(
                    AcceptanceCriterionResult(
                        item["criterion"], item["passed"], item["evidence_reference"],
                    )
                    for item in criteria
                    if isinstance(item, dict)
                    and set(item) == {"criterion", "passed", "evidence_reference"}
                )
                if len(criterion_results) != len(criteria):
                    raise ValueError("Malformed criterion result.")
            except (KeyError, TypeError, ValueError):
                raise EvaluationStoreError("Persisted human quality review criteria are invalid.") from None
            expected_evidence = tuple(dict.fromkeys(
                item.evidence_reference for item in criterion_results
                if item.evidence_reference is not None
            ))
            if any(not isinstance(item, str) for item in evidence) or tuple(dict.fromkeys(evidence)) != expected_evidence:
                raise EvaluationStoreError("Persisted human quality evidence references are inconsistent.")
            passed_values = [item.passed for item in criterion_results]
            complete = all(item is not None for item in passed_values)
            expected_score = (
                sum(item is True for item in passed_values) / len(passed_values)
                if complete and passed_values else None
            )
            if (
                (complete and (score is None or abs(float(score) - expected_score) > 1e-12))
                or (not complete and score is not None)
            ):
                raise EvaluationStoreError("Persisted human quality score does not match its criterion results.")
            reviewed.append(replace(
                sample,
                acceptance_criteria_total=len(criteria) if complete else None,
                acceptance_criteria_passed=sum(item is True for item in passed_values) if complete else None,
                quality_score=score,
                quality_evaluator_id=f"human:{reviewer_id}",
                quality_evidence_references=tuple(dict.fromkeys(evidence)),
                quality_assessed_at=assessed_at,
            ))
        return tuple(reviewed)

    def begin_run(
        self,
        experiment_id: str,
        *,
        run_id: str,
        task_id: str,
        workload_id: str,
        dataset_version: str,
        variant: str,
    ) -> None:
        """Reserve a run before execution so crashes remain visible and budgeted."""
        self._validate_experiment_id(experiment_id)
        fields = {
            "run_id": (run_id, 128), "task_id": (task_id, 512),
            "workload_id": (workload_id, 256), "dataset_version": (dataset_version, 128),
            "variant": (variant, 128),
        }
        for name, (value, maximum) in fields.items():
            if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
                raise ValueError(f"Invalid evaluation {name}.")
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT definition FROM {self._experiments} WHERE experiment_id = %s FOR UPDATE",
                    (experiment_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    raise EvaluationExperimentNotFound("The evaluation experiment was not found.")
                experiment = _experiment_from_payload(row[0])
                if experiment.experiment_id != experiment_id:
                    raise EvaluationStoreError("Persisted experiment identity does not match its database key.")
                if variant not in {experiment.baseline_variant, *experiment.comparison_variants}:
                    raise ValueError("The run variant is not part of the experiment.")
                if (workload_id, dataset_version) not in set(experiment.workload_versions):
                    raise ValueError("The run workload version is not pinned by the experiment.")
                cursor.execute(
                    f"SELECT COUNT(*) FROM {self._runs} WHERE experiment_id = %s",
                    (experiment_id,),
                )
                if cursor.fetchone()[0] >= experiment.max_runs:
                    raise EvaluationRecordConflict("The experiment max_runs budget is exhausted.")
                cursor.execute(
                    f"""INSERT INTO {self._runs}
                        (experiment_id, run_id, task_id, workload_id, dataset_version,
                         variant, state, started_at)
                        VALUES (%s, %s, %s, %s, %s, %s, 'running', %s)""",
                    (experiment_id, run_id, task_id, workload_id, dataset_version,
                     variant, datetime.now(timezone.utc)),
                )

    def complete_run(
        self,
        experiment_id: str,
        sample: TaskEvaluationMetrics,
    ) -> TaskEvaluationMetrics:
        """Atomically persist terminal metrics and close a reserved run."""
        self._validate_experiment_id(experiment_id)
        if not isinstance(sample, TaskEvaluationMetrics):
            raise TypeError("A TaskEvaluationMetrics record is required.")
        payload = _json_text(_sample_payload(sample))
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT task_id, workload_id, dataset_version, variant, state
                        FROM {self._runs}
                        WHERE experiment_id = %s AND run_id = %s FOR UPDATE""",
                    (experiment_id, sample.run_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise EvaluationRecordConflict("The evaluation run was not reserved.")
                if tuple(row[:4]) != (
                    sample.task_id, sample.workload_id, sample.dataset_version, sample.variant,
                ):
                    raise EvaluationStoreError("Completed metrics do not match the reserved run identity.")
                if row[4] != "running":
                    raise EvaluationRecordConflict("The evaluation run is already terminal.")
                cursor.execute(
                    f"""INSERT INTO {self._samples}
                        (experiment_id, run_id, task_id, workload_id, dataset_version,
                         variant, outcome, measured_at, metrics)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)""",
                    (experiment_id, sample.run_id, sample.task_id, sample.workload_id,
                     sample.dataset_version, sample.variant, sample.outcome,
                     sample.measured_at, payload),
                )
                cursor.execute(
                    f"""UPDATE {self._runs}
                        SET state = 'completed', finished_at = %s
                        WHERE experiment_id = %s AND run_id = %s AND state = 'running'""",
                    (datetime.now(timezone.utc), experiment_id, sample.run_id),
                )
                if cursor.rowcount != 1:
                    raise EvaluationRecordConflict("The evaluation run changed state before completion.")
        return sample

    def fail_run(self, experiment_id: str, run_id: str, *, failure_category: str) -> bool:
        """Mark an interrupted executor invocation failed without storing exception text."""
        self._validate_experiment_id(experiment_id)
        if (
            not isinstance(run_id, str) or not run_id or len(run_id) > 128
            or not isinstance(failure_category, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", failure_category)
        ):
            raise ValueError("Invalid evaluation run failure metadata.")
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""UPDATE {self._runs}
                        SET state = 'failed', finished_at = %s, failure_category = %s
                        WHERE experiment_id = %s AND run_id = %s AND state = 'running'""",
                    (datetime.now(timezone.utc), failure_category, experiment_id, run_id),
                )
                return cursor.rowcount == 1

    def list_runs(self, experiment_id: str, *, limit: int = 1000) -> tuple[dict[str, Any], ...]:
        self._validate_experiment_id(experiment_id)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100000:
            raise ValueError("limit must be between 1 and 100000.")
        self.get_experiment(experiment_id)
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT run_id, task_id, workload_id, dataset_version, variant,
                               state, started_at, finished_at, failure_category
                        FROM {self._runs} WHERE experiment_id = %s
                        ORDER BY started_at, run_id LIMIT %s""",
                    (experiment_id, limit),
                )
                rows = cursor.fetchall()
        names = ("run_id", "task_id", "workload_id", "dataset_version", "variant",
                 "state", "started_at", "finished_at", "failure_category")
        return tuple(dict(zip(names, row)) for row in rows)

    def reconcile_interrupted_run(self, experiment_id: str, run_id: str) -> bool:
        """Close an abandoned run only after an operator confirms native termination."""
        self._validate_experiment_id(experiment_id)
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", run_id):
            raise ValueError("Invalid evaluation run identifier.")
        now = datetime.now(timezone.utc)
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT state FROM {self._runs}
                        WHERE experiment_id = %s AND run_id = %s FOR UPDATE""",
                    (experiment_id, run_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise EvaluationRecordConflict("The evaluation run was not found.")
                if row[0] != "running":
                    return False
                cursor.execute(
                    f"""SELECT status, metadata FROM {self._native_attempts}
                        WHERE experiment_id = %s AND run_id = %s FOR UPDATE""",
                    (experiment_id, run_id),
                )
                attempt = cursor.fetchone()
                if attempt is not None and attempt[0] not in {"succeeded", "failed", "interrupted", "cancelled"}:
                    metadata = attempt[1]
                    if isinstance(metadata, str):
                        metadata = json.loads(metadata)
                    if not isinstance(metadata, dict):
                        raise EvaluationStoreError("Persisted native attempt metadata is invalid.")
                    metadata = {
                        **metadata,
                        "operator_reconciled": True,
                        "operator_reconciled_at": now.isoformat(),
                    }
                    cursor.execute(
                        f"""UPDATE {self._native_attempts}
                            SET status = 'interrupted', finished_at = %s,
                                failure_category = 'operator_reconciled',
                                metadata = %s::jsonb, updated_at = %s
                            WHERE experiment_id = %s AND run_id = %s""",
                        (now, _json_text(metadata), now, experiment_id, run_id),
                    )
                cursor.execute(
                    f"""UPDATE {self._runs}
                        SET state = 'failed', finished_at = %s,
                            failure_category = 'operator_reconciled'
                        WHERE experiment_id = %s AND run_id = %s AND state = 'running'""",
                    (now, experiment_id, run_id),
                )
                if cursor.rowcount != 1:
                    raise EvaluationRecordConflict("The evaluation run changed state during reconciliation.")
        return True

    @property
    def _native_attempts(self) -> str:
        return f"{self._schema}.frank_evaluation_native_attempts"

    def _read_snapshot_marker(self, cursor, experiment_id: str) -> tuple[int, int, datetime | None, int, datetime | None]:
        cursor.execute(
            f"""SELECT
                    (SELECT COUNT(*) FROM {self._runs} WHERE experiment_id = %s),
                    (SELECT COUNT(*) FROM {self._runs} WHERE experiment_id = %s AND state = 'running'),
                    (SELECT MAX(finished_at) FROM {self._runs} WHERE experiment_id = %s),
                    (SELECT COUNT(*) FROM {self._quality_reviews} WHERE experiment_id = %s),
                    (SELECT MAX(assessed_at) FROM {self._quality_reviews} WHERE experiment_id = %s)""",
            (experiment_id, experiment_id, experiment_id, experiment_id, experiment_id),
        )
        row = cursor.fetchone()
        if row is None:
            raise EvaluationStoreError("The evaluation snapshot marker could not be read.")
        return tuple(row)

    def get_snapshot_marker(
        self, experiment_id: str,
    ) -> tuple[int, int, datetime | None, int, datetime | None]:
        self._validate_experiment_id(experiment_id)
        self.get_experiment(experiment_id)
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                return self._read_snapshot_marker(cursor, experiment_id)

    def record_decision(
        self, experiment_id: str, *, comparison_variant: str, decision, policy,
        snapshot_marker: tuple[int, int, datetime | None, int, datetime | None],
        quality_source: str = "deterministic",
    ) -> str:
        """Persist the exact advisory gate result and thresholds used to derive it."""
        from dataclasses import asdict
        self._validate_experiment_id(experiment_id)
        if not isinstance(comparison_variant, str) or not comparison_variant.strip():
            raise ValueError("comparison_variant must be a non-empty string.")
        if not isinstance(quality_source, str) or quality_source not in {"deterministic", "latest-human"}:
            raise ValueError("quality_source must be deterministic or latest-human.")
        from core.evaluation.decision import EvaluationDecision, EvaluationDecisionPolicy
        if not isinstance(decision, EvaluationDecision) or not isinstance(policy, EvaluationDecisionPolicy):
            raise TypeError("Validated EvaluationDecision and EvaluationDecisionPolicy values are required.")
        decision_id = f"decision-{uuid4().hex}"
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT definition FROM {self._experiments} WHERE experiment_id = %s FOR UPDATE",
                    (experiment_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    raise EvaluationExperimentNotFound("The evaluation experiment was not found.")
                experiment = _experiment_from_payload(row[0])
                if comparison_variant not in experiment.comparison_variants:
                    raise ValueError("comparison_variant is not part of the experiment.")
                current_marker = self._read_snapshot_marker(cursor, experiment_id)
                if (
                    not isinstance(snapshot_marker, tuple)
                    or len(snapshot_marker) != 5
                    or snapshot_marker[1] != 0
                    or current_marker != snapshot_marker
                ):
                    raise EvaluationRecordConflict("Evaluation data changed or a run is active; recompute the comparison before recording a decision.")
                cursor.execute(
                    f"""INSERT INTO {self._decisions}
                        (decision_id, experiment_id, comparison_variant, status,
                         paired_sample_count, policy, reasons, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)""",
                    (decision_id, experiment_id, comparison_variant, decision.status,
                     decision.paired_sample_count,
                     _json_text({**asdict(policy), "quality_source": quality_source}),
                     json.dumps(list(decision.reasons), ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                     datetime.now(timezone.utc)),
                )
        return decision_id

    def promote_variant(
        self,
        experiment_id: str,
        *,
        decision_id: str,
        variant: str,
        target_fingerprint: str,
        previous_fingerprint: str | None = None,
        routing_profile: Mapping[str, Any] | None = None,
    ) -> str:
        """Record an evidence-gated promotion, optionally activating its pinned route profile."""
        self._validate_experiment_id(experiment_id)
        if not isinstance(decision_id, str) or not re.fullmatch(r"decision-[0-9a-f]{32}", decision_id):
            raise ValueError("Invalid evaluation decision identifier.")
        if not isinstance(target_fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", target_fingerprint):
            raise ValueError("Invalid target configuration fingerprint.")
        if previous_fingerprint is not None and (
            not isinstance(previous_fingerprint, str)
            or not re.fullmatch(r"[0-9a-f]{64}", previous_fingerprint)
        ):
            raise ValueError("Invalid previous configuration fingerprint.")
        profile_json = None
        profile_target = None
        if routing_profile is not None:
            required_profile_keys = {
                "harness_id", "model_id", "execution_mode", "estimated_cost_usd_per_run",
                "route_fingerprint", "quality_score", "latency_seconds",
                "estimated_cost", "local", "metadata",
            }
            if not isinstance(routing_profile, Mapping) or set(routing_profile) != required_profile_keys:
                raise ValueError("routing_profile must contain exactly the supported evidence-backed profile fields.")
            harness_id = routing_profile["harness_id"]
            model_id = routing_profile["model_id"]
            execution_mode = routing_profile["execution_mode"]
            route_fingerprint = routing_profile["route_fingerprint"]
            if (
                not isinstance(harness_id, str) or harness_id not in {"hermes", "omp"}
                or not isinstance(model_id, str) or not model_id.strip()
                or model_id != model_id.strip() or len(model_id) > 256
                or any(ord(char) < 32 or ord(char) == 127 for char in model_id)
            ):
                raise ValueError("routing_profile must identify a valid Hermes/OMP model.")
            if not isinstance(execution_mode, str) or execution_mode not in {"local", "cloud", "mixed"} or type(routing_profile["local"]) is not bool:
                raise ValueError("routing_profile execution mode/locality is invalid.")
            if routing_profile["local"] is not (execution_mode == "local"):
                raise ValueError("routing_profile locality must match its execution mode.")
            route_cost = routing_profile["estimated_cost_usd_per_run"]
            if route_cost is not None:
                if isinstance(route_cost, bool) or not isinstance(route_cost, (int, float)):
                    raise ValueError("routing_profile per-run cost estimate must be finite and non-negative.")
                try:
                    route_cost_finite = isfinite(route_cost)
                except OverflowError:
                    route_cost_finite = False
                if not route_cost_finite or route_cost < 0:
                    raise ValueError("routing_profile per-run cost estimate must be finite and non-negative.")
            route_payload = {
                "harness_id": harness_id,
                "model_id": model_id,
                "execution_mode": execution_mode,
                "estimated_cost_usd_per_run": route_cost,
            }
            computed_route_fingerprint = sha256(json.dumps(
                route_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")).hexdigest()
            if route_fingerprint != target_fingerprint or computed_route_fingerprint != target_fingerprint:
                raise ValueError("routing_profile route fingerprint does not match the pinned promotion target.")
            for name in ("quality_score", "latency_seconds", "estimated_cost"):
                value = routing_profile[name]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"routing_profile {name} must be a finite number.")
                try:
                    finite = isfinite(value)
                except OverflowError:
                    finite = False
                if not finite or value < 0 or (name == "quality_score" and value > 1):
                    raise ValueError(f"routing_profile {name} is outside its supported range.")
            metadata = routing_profile["metadata"]
            if not isinstance(metadata, Mapping) or len(metadata) > 16 or any(
                not isinstance(key, str) or not key.strip() or len(key) > 128
                or not isinstance(value, str) or len(value) > 1024
                or any(ord(char) < 32 or ord(char) == 127 for char in key + value)
                for key, value in metadata.items()
            ):
                raise ValueError("routing_profile metadata must contain string values.")
            try:
                paired_count = int(metadata.get("paired_sample_count", "0"))
                sample_count = int(metadata.get("sample_count", "0"))
            except (TypeError, ValueError):
                raise ValueError("routing_profile sample provenance is invalid.") from None
            if (
                metadata.get("evaluation_decision_id") != decision_id
                or metadata.get("quality_source") not in {"deterministic", "latest-human"}
                or paired_count < 5 or sample_count < paired_count
                or re.fullmatch(r"[0-9a-f]{64}", metadata.get("evidence_run_ids_sha256", "")) is None
            ):
                raise ValueError("routing_profile is missing sufficient persisted decision/sample provenance.")
            quality_source = metadata["quality_source"]
            experiment = self.get_experiment(experiment_id)
            all_profile_samples = self.list_samples(
                experiment_id, limit=100000, quality_source=quality_source,
            )
            baseline_samples = [
                item for item in all_profile_samples
                if item.variant == experiment.baseline_variant
            ]
            candidate_samples = [
                item for item in all_profile_samples if item.variant == variant
            ]
            sample_key = lambda item: (item.workload_id, item.dataset_version, item.task_id)
            baseline_by_key = {sample_key(item): item for item in baseline_samples}
            candidate_by_key = {sample_key(item): item for item in candidate_samples}
            paired_keys = sorted(set(baseline_by_key) & set(candidate_by_key))
            paired_profile_samples = tuple(candidate_by_key[key] for key in paired_keys)
            summary = summarize_workflow_evaluations(paired_profile_samples, variant=variant)
            expected_digest = sha256(
                "\n".join(sorted(item.run_id for item in paired_profile_samples)).encode("utf-8")
            ).hexdigest()
            if (
                len(baseline_by_key) != len(baseline_samples)
                or len(candidate_by_key) != len(candidate_samples)
                or summary.sample_count != sample_count
                or summary.sample_count != paired_count
                or summary.quality_measurement_sample_count != sample_count
                or summary.duration_measurement_sample_count != sample_count
                or summary.cost_measurement_sample_count != sample_count
                or summary.average_quality_score is None
                or summary.average_duration_ms is None
                or summary.cost_per_successful_task_usd is None
                or abs(float(routing_profile["quality_score"]) - summary.average_quality_score) > 1e-9
                or abs(float(routing_profile["latency_seconds"]) - summary.average_duration_ms / 1000.0) > 1e-9
                or abs(float(routing_profile["estimated_cost"]) - summary.cost_per_successful_task_usd) > 1e-9
                or metadata.get("evidence_run_ids_sha256") != expected_digest
            ):
                raise ValueError("routing_profile metrics or evidence digest do not match persisted evaluation samples.")
            profile_json = _json_text(routing_profile)
            if len(profile_json.encode("utf-8")) > 16 * 1024:
                raise ValueError("routing_profile exceeds the 16 KiB storage limit.")
            profile_target = (harness_id, model_id)
        promotion_id = f"promotion-{uuid4().hex}"
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT definition FROM {self._experiments} WHERE experiment_id = %s FOR UPDATE",
                    (experiment_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    raise EvaluationExperimentNotFound("The evaluation experiment was not found.")
                experiment = _experiment_from_payload(row[0])
                fingerprints = dict(experiment.variant_fingerprints)
                if variant not in experiment.comparison_variants or fingerprints.get(variant) != target_fingerprint:
                    raise ValueError("Promotion target must match a pinned comparison variant fingerprint.")
                baseline_fingerprint = fingerprints[experiment.baseline_variant]
                if previous_fingerprint is None:
                    previous_fingerprint = baseline_fingerprint
                elif previous_fingerprint != baseline_fingerprint:
                    raise ValueError("The rollback fingerprint must match the experiment's pinned baseline.")
                cursor.execute(
                    f"""SELECT status, created_at, paired_sample_count, policy FROM {self._decisions}
                        WHERE decision_id = %s AND experiment_id = %s AND comparison_variant = %s
                        FOR UPDATE""",
                    (decision_id, experiment_id, variant),
                )
                decision_row = cursor.fetchone()
                if decision_row is None or decision_row[0] != "accepted":
                    raise EvaluationRecordConflict("Promotion requires a persisted accepted decision for this variant.")
                decision_created_at = decision_row[1]
                if routing_profile is not None:
                    decision_policy = _json_object(decision_row[3])
                    if (
                        decision_row[2] != paired_count
                        or decision_policy.get("quality_source") != routing_profile["metadata"]["quality_source"]
                    ):
                        raise EvaluationRecordConflict("Routing profile provenance does not match the persisted decision.")
                cursor.execute(
                    f"""SELECT COUNT(*) FROM {self._runs}
                        WHERE experiment_id = %s
                          AND (state = 'running' OR finished_at > %s)""",
                    (experiment_id, decision_created_at),
                )
                if cursor.fetchone()[0] != 0:
                    raise EvaluationRecordConflict("New or in-flight runs invalidate this promotion decision.")
                cursor.execute(
                    f"""SELECT COUNT(*) FROM {self._decisions}
                        WHERE experiment_id = %s AND comparison_variant = %s
                          AND created_at > %s""",
                    (experiment_id, variant, decision_created_at),
                )
                if cursor.fetchone()[0] != 0:
                    raise EvaluationRecordConflict("A newer decision supersedes this promotion decision.")
                cursor.execute(
                    f"""SELECT COUNT(*) FROM {self._quality_reviews}
                        WHERE experiment_id = %s AND assessed_at > %s""",
                    (experiment_id, decision_created_at),
                )
                if cursor.fetchone()[0] != 0:
                    raise EvaluationRecordConflict("New human reviews invalidate this promotion decision.")
                cursor.execute(
                    f"""SELECT promotion_id FROM {self._promotions}
                        WHERE experiment_id = %s AND state = 'promoted' FOR UPDATE""",
                    (experiment_id,),
                )
                if cursor.fetchone() is not None:
                    raise EvaluationRecordConflict("An active promotion must be rolled back before another promotion.")
                if profile_target is not None:
                    cursor.execute(
                        f"""SELECT COUNT(*) FROM {self._promotions}
                            WHERE state = 'promoted'
                              AND lower(routing_profile->>'harness_id') = lower(%s)
                              AND lower(routing_profile->>'model_id') = lower(%s)""",
                        profile_target,
                    )
                    if cursor.fetchone()[0] != 0:
                        raise EvaluationRecordConflict("This native target already has an active promoted routing profile.")
                now = datetime.now(timezone.utc)
                try:
                    cursor.execute(
                        f"""INSERT INTO {self._promotions}
                            (promotion_id, experiment_id, decision_id, variant, state,
                             target_fingerprint, previous_fingerprint, rollback_reason,
                             routing_profile, created_at, updated_at)
                            VALUES (%s, %s, %s, %s, 'promoted', %s, %s, NULL, %s::jsonb, %s, %s)""",
                        (promotion_id, experiment_id, decision_id, variant, target_fingerprint,
                         previous_fingerprint, profile_json, now, now),
                    )
                except Exception as exc:
                    if getattr(exc, "sqlstate", None) == "23505":
                        raise EvaluationRecordConflict(
                            "Another active promotion already owns this native routing target."
                        ) from exc
                    raise
        return promotion_id

    def list_active_routing_profiles(self) -> tuple[dict[str, Any], ...]:
        """Return explicitly activated promotion profiles for opt-in route selection."""
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT routing_profile FROM {self._promotions}
                        WHERE state = 'promoted' AND routing_profile IS NOT NULL
                        ORDER BY created_at DESC, promotion_id DESC"""
                )
                rows = cursor.fetchall()
        return tuple(dict(_json_object(row[0])) for row in rows)

    def rollback_promotion(self, experiment_id: str, promotion_id: str, *, reason: str) -> bool:
        """Close an active promotion with an audited rollback reason."""
        self._validate_experiment_id(experiment_id)
        if (
            not isinstance(promotion_id, str)
            or not re.fullmatch(r"promotion-[0-9a-f]{32}", promotion_id)
            or not isinstance(reason, str) or not reason.strip()
            or reason != reason.strip() or len(reason) > 500
            or any(ord(char) < 32 or ord(char) == 127 for char in reason)
        ):
            raise ValueError("Invalid promotion rollback metadata.")
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""UPDATE {self._promotions}
                        SET state = 'rolled_back', rollback_reason = %s, updated_at = %s
                        WHERE experiment_id = %s AND promotion_id = %s AND state = 'promoted'""",
                    (reason, datetime.now(timezone.utc), experiment_id, promotion_id),
                )
                if cursor.rowcount == 1:
                    return True
                cursor.execute(
                    f"SELECT 1 FROM {self._promotions} WHERE experiment_id = %s AND promotion_id = %s",
                    (experiment_id, promotion_id),
                )
                if cursor.fetchone() is None:
                    raise EvaluationExperimentNotFound("The promotion record was not found.")
                return False

    @property
    def _quality_reviews(self) -> str:
        return f"{self._schema}.frank_evaluation_quality_reviews"

    def record_quality_review(self, experiment_id: str, workload, assessment) -> str:
        """Persist append-only human review evidence for one completed run."""
        from core.evaluation.quality import TaskQualityAssessment
        from core.evaluation.contracts import EvaluationWorkload
        self._validate_experiment_id(experiment_id)
        if not isinstance(workload, EvaluationWorkload):
            raise TypeError("An EvaluationWorkload is required.")
        if not isinstance(assessment, TaskQualityAssessment):
            raise TypeError("A TaskQualityAssessment is required.")
        if tuple(item.criterion for item in assessment.criteria) != workload.acceptance_criteria:
            raise ValueError("Human review criteria must match the pinned workload definition.")
        if not assessment.evaluator_id.startswith("human:"):
            raise ValueError("Only explicitly identified human assessments use this record path.")
        reviewer_id = assessment.evaluator_id.removeprefix("human:")
        if not reviewer_id or len(reviewer_id) > 128:
            raise ValueError("Invalid human reviewer identity.")
        criteria = [
            {
                "criterion": item.criterion,
                "passed": item.passed,
                "evidence_reference": item.evidence_reference,
            }
            for item in assessment.criteria
        ]
        evidence = [
            item.evidence_reference for item in assessment.criteria
            if item.evidence_reference is not None
        ]
        known = all(item.passed is not None for item in assessment.criteria)
        score = (
            sum(item.passed is True for item in assessment.criteria) / len(assessment.criteria)
            if known else None
        )
        review_id = f"review-{uuid4().hex}"
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT definition FROM {self._experiments} WHERE experiment_id = %s FOR UPDATE",
                    (experiment_id,),
                )
                experiment_row = cursor.fetchone()
                if experiment_row is None:
                    raise EvaluationExperimentNotFound("The evaluation experiment was not found.")
                experiment = _experiment_from_payload(experiment_row[0])
                if (workload.workload_id, workload.dataset_version) not in set(experiment.workload_versions):
                    raise ValueError("The human review workload version is not pinned by the experiment.")
                cursor.execute(
                    f"SELECT metrics FROM {self._samples} WHERE experiment_id = %s AND run_id = %s",
                    (experiment_id, assessment.run_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise EvaluationExperimentNotFound("The evaluation sample for this review was not found.")
                sample = _sample_from_payload(row[0])
                if (
                    (sample.workload_id, sample.dataset_version)
                    != (workload.workload_id, workload.dataset_version)
                    or sample.task_id != assessment.task_id
                    or sample.workload_id != assessment.workload_id
                    or sample.dataset_version != assessment.dataset_version
                ):
                    raise EvaluationStoreError("Human review identity does not match the persisted sample.")
                cursor.execute(
                    f"""INSERT INTO {self._quality_reviews}
                        (review_id, experiment_id, run_id, reviewer_id, assessed_at,
                         criteria, evidence_references, quality_score)
                        VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)
                        ON CONFLICT (review_id) DO NOTHING
                        RETURNING review_id""",
                    (review_id, experiment_id, assessment.run_id, reviewer_id,
                     assessment.assessed_at,
                     json.dumps(criteria, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                     json.dumps(evidence, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                     score),
                )
                if cursor.fetchone() is None:
                    raise EvaluationRecordConflict("The human review identifier already exists.")
        return review_id

    def list_quality_reviews(
        self,
        experiment_id: str,
        *,
        run_id: str | None = None,
        limit: int = 1000,
    ) -> tuple[dict[str, Any], ...]:
        self._validate_experiment_id(experiment_id)
        if run_id is not None and (
            not isinstance(run_id, str) or not run_id.strip()
            or run_id != run_id.strip() or len(run_id) > 128
        ):
            raise ValueError("run_id must be a trimmed identifier or None.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100000:
            raise ValueError("limit must be between 1 and 100000.")
        self.get_experiment(experiment_id)
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                if run_id is None:
                    cursor.execute(
                        f"""SELECT review_id, run_id, reviewer_id, assessed_at,
                                   criteria, evidence_references, quality_score
                            FROM {self._quality_reviews}
                            WHERE experiment_id = %s
                            ORDER BY assessed_at DESC, review_id LIMIT %s""",
                        (experiment_id, limit),
                    )
                else:
                    cursor.execute(
                        f"""SELECT review_id, run_id, reviewer_id, assessed_at,
                                   criteria, evidence_references, quality_score
                            FROM {self._quality_reviews}
                            WHERE experiment_id = %s AND run_id = %s
                            ORDER BY assessed_at DESC, review_id LIMIT %s""",
                        (experiment_id, run_id, limit),
                    )
                rows = cursor.fetchall()
        names = ("review_id", "run_id", "reviewer_id", "assessed_at",
                 "criteria", "evidence_references", "quality_score")
        result = []
        for row in rows:
            item = dict(zip(names, row))
            if isinstance(item["criteria"], str):
                item["criteria"] = json.loads(item["criteria"])
            if not isinstance(item["criteria"], list):
                raise EvaluationStoreError("Persisted quality review criteria are invalid.")
            if isinstance(item["evidence_references"], str):
                item["evidence_references"] = json.loads(item["evidence_references"])
            if not isinstance(item["evidence_references"], list):
                raise EvaluationStoreError("Persisted quality review evidence references are invalid.")
            result.append(item)
        return tuple(result)

    @property
    def _decisions(self) -> str:
        return f"{self._schema}.frank_evaluation_decisions"

    @property
    def _promotions(self) -> str:
        return f"{self._schema}.frank_evaluation_promotions"

    def list_decisions(
        self, experiment_id: str, *, limit: int = 100,
    ) -> tuple[dict[str, Any], ...]:
        """Read the bounded append-only decision history for one experiment."""
        self._validate_experiment_id(experiment_id)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000.")
        self.get_experiment(experiment_id)
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT decision_id, comparison_variant, status,
                               paired_sample_count, policy, reasons, created_at
                        FROM {self._decisions}
                        WHERE experiment_id = %s
                        ORDER BY created_at DESC, decision_id DESC LIMIT %s""",
                    (experiment_id, limit),
                )
                rows = cursor.fetchall()
        result = []
        for row in rows:
            policy = _json_object(row[4])
            reasons = json.loads(row[5]) if isinstance(row[5], str) else row[5]
            if not isinstance(reasons, list):
                raise EvaluationStoreError("Persisted evaluation decision reasons are invalid.")
            result.append({
                "decision_id": row[0],
                "comparison_variant": row[1],
                "status": row[2],
                "paired_sample_count": row[3],
                "policy": dict(policy),
                "reasons": reasons,
                "created_at": row[6],
            })
        return tuple(result)

    def list_promotions(
        self, experiment_id: str, *, limit: int = 100,
    ) -> tuple[dict[str, Any], ...]:
        """Read the bounded promotion and rollback audit for one experiment."""
        self._validate_experiment_id(experiment_id)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000.")
        self.get_experiment(experiment_id)
        with self.database.connect(purpose="orchestration") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT promotion_id, decision_id, variant, state,
                               target_fingerprint, previous_fingerprint,
                               rollback_reason, created_at, updated_at, routing_profile
                        FROM {self._promotions}
                        WHERE experiment_id = %s
                        ORDER BY created_at DESC, promotion_id DESC LIMIT %s""",
                    (experiment_id, limit),
                )
                rows = cursor.fetchall()
        result = []
        for row in rows:
            profile = row[9]
            if isinstance(profile, str):
                profile = json.loads(profile)
            if profile is not None and not isinstance(profile, Mapping):
                raise EvaluationStoreError("Persisted routing promotion profile is invalid.")
            result.append({
                "promotion_id": row[0],
                "decision_id": row[1],
                "variant": row[2],
                "state": row[3],
                "target_fingerprint": row[4],
                "previous_fingerprint": row[5],
                "rollback_reason": row[6],
                "created_at": row[7],
                "updated_at": row[8],
                "routing_profile": dict(profile) if profile is not None else None,
            })
        return tuple(result)

    @staticmethod
    def _validate_experiment_id(value: str) -> None:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value):
            raise ValueError("Invalid evaluation experiment identifier.")


    def compare_variants(
        self,
        experiment_id: str,
        *,
        comparison_variant: str | None = None,
        limit: int = 100000,
        quality_source: str = "deterministic",
    ) -> WorkflowEvaluationComparison:
        experiment = self.get_experiment(experiment_id)
        selected = comparison_variant or experiment.comparison_variants[0]
        if selected not in experiment.comparison_variants:
            raise ValueError("comparison_variant is not part of the experiment.")
        samples = self.list_samples(experiment_id, limit=limit, quality_source=quality_source)
        return compare_workflow_evaluation_variants(
            samples,
            baseline_variant=experiment.baseline_variant,
            comparison_variant=selected,
        )
