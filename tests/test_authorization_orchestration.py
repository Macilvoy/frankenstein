"""Comprehensive tests for authorization and human approval orchestration."""

from __future__ import annotations

import copy
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import yaml

from core.application import ApplicationRuntime
from core.context import ContextEngine, ContextRequest
from core.orchestrator.database import DatabaseRuntime, DatabaseSettings
from core.orchestrator.models import (
    AttemptStatus,
    ExecutionAttempt,
    TaskRecord,
    TaskRequest,
    TaskStatus,
)
from core.orchestrator.repositories import (
    ConcurrentTaskUpdateError,
    PostgresTaskRepository,
    RepositoryError,
)
from core.orchestrator.service import OrchestrationService, OrchestrationServiceError
from core.orchestrator.task_analysis import (
    TaskAnalysis, TaskEvidence, approve_task_analysis,
)
from core.orchestrator.state_machine import InvalidTaskTransition, transition_task
from core.orchestrator.planning import RoleDefinition, RoutingCandidate, build_execution_plan
from core.orchestrator.capability_planning import build_approved_execution_plan
from core.orchestrator.workers import WorkerCoordinator
from core.policies.authorization import (
    ApprovalEvidence,
    AuthenticatedPrincipal,
    AuthorizationContext,
    AuthorizationDecision,
    AuthorizationOutcome,
    InvalidApproverError,
    RejectionEvidence,
    SensitiveDataError,
    compute_policy_context_fingerprint,
    evaluate_authorization,
)
from core.projects.location_registry import ProjectLocationRegistry
from integrations.contracts import (
    ExecutionRecoveryCapability,
    HarnessExecution,
    HarnessExecutionRequest,
)
from integrations.worker import HarnessWorker, HarnessWorkerError
from integrations.execution import HarnessExecutionCoordinator
from integrations.worker_service import WorkerService
from core.policies.task_authorization import JsonTaskAuthorizationPolicy


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs" / "examples" / "project-configs"


# ---------------------------------------------------------------------------
# In-memory transactional PostgreSQL test double
# ---------------------------------------------------------------------------


class InMemoryCursor:
    def __init__(self, db: "InMemoryDatabase") -> None:
        self._db = db
        self._results: list[tuple] = []
        self.rowcount: int = 0

    def __enter__(self) -> "InMemoryCursor":
        return self

    def __exit__(self, *args) -> bool:
        return False

    def execute(self, sql: str, params=None) -> None:
        norm = " ".join(sql.split())
        params = tuple(params or ())
        self._results = []
        self.rowcount = 0

        if norm.startswith("SELECT t.id, t.request, t.status, t.created_at, t.updated_at,") and "JOIN" in norm and "frank_execution_attempts" in norm:
            # Model the read-only native-recovery candidate lookup. Keep this
            # test double aligned with the production query's eligibility rules.
            target_id = params[-1]
            now = datetime.now(timezone.utc)
            matches = []
            for task in self._db.tasks.values():
                if target_id is not None and task["id"] != str(target_id):
                    continue
                attempt = self._db.attempts.get(task["current_attempt_id"])
                if attempt is None or attempt["task_id"] != task["id"]:
                    continue
                metadata = attempt["metadata"] or {}
                running_candidate = (
                    attempt["status"] == "running"
                    and task["status"] in ("waiting", "executing")
                    and metadata.get("recovery_blocked", "false") != "true"
                )
                reconciled_candidate = (
                    task["status"] == "executing"
                    and attempt["status"] in ("succeeded", "failed", "cancelled", "interrupted")
                    and bool(metadata.get("last_reconciled_at"))
                    and metadata.get("last_native_status") == attempt["status"]
                )
                if not (running_candidate or reconciled_candidate):
                    continue
                if attempt["harness_id"] != "codex" or metadata.get("dispatch_state") != "started":
                    continue
                required_metadata = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                if any(not metadata.get(key) for key in required_metadata):
                    continue
                lease = self._db.leases.get(task["id"])
                if lease is not None and lease["expires_at"] > now:
                    continue
                matches.append(task)
            matches.sort(key=lambda task: (task["updated_at"], task["id"]))
            if matches:
                self._results = [self._task_row(matches[0])]
            return

        if norm.startswith("SELECT id, request, status, created_at, updated_at"):
            if "WHERE status = %s" in norm:
                status = params[0]
                now = datetime.now(timezone.utc)
                matches = [
                    t for t in self._db.tasks.values()
                    if t["status"] == status
                    and (t["available_at"] is None or t["available_at"] <= now)
                ]
                matches.sort(key=lambda t: (t["created_at"], t["id"]))
                if matches:
                    t = matches[0]
                    self._results = [self._task_row(t)]
            else:
                task_id = str(params[0])
                t = self._db.tasks.get(task_id)
                if t is not None:
                    self._results = [self._task_row(t)]
            return

        if norm.startswith("SELECT 1 FROM") and "frank_worker_leases" in norm:
            task_id = str(params[0])
            if task_id in self._db.leases:
                self._results = [(1,)]
            return

        if norm.startswith("SELECT status, version FROM") and "frank_tasks" in norm:
            t = self._db.tasks.get(str(params[0]))
            if t is not None:
                self._results = [(t["status"], t["version"])]
            return

        if norm.startswith("SELECT status FROM") and "frank_execution_attempts" in norm:
            aid, tid = str(params[0]), str(params[1])
            a = self._db.attempts.get(aid)
            if a is not None and a["task_id"] == tid:
                self._results = [(a["status"],)]
            return

        if norm.startswith("SELECT id, task_id, status, role_id, harness_id"):
            if "WHERE id = %s AND task_id = %s" in norm:
                aid, tid = str(params[0]), str(params[1])
                a = self._db.attempts.get(aid)
                if a is not None and a["task_id"] == tid:
                    self._results = [self._attempt_row(a)]
            else:
                tid = str(params[0])
                matches = [
                    a for a in self._db.attempts.values()
                    if a["task_id"] == tid
                ]
                matches.sort(key=lambda a: a["attempt_number"])
                self._results = [self._attempt_row(a) for a in matches]
            return

        if norm.startswith("SELECT id, task_id, sequence, event_type, actor"):
            tid = str(params[0])
            if "AND sequence > %s" in norm:
                after_seq = int(params[1])
                limit = int(params[2])
                matches = [
                    e for e in self._db.events
                    if e["task_id"] == tid and e["sequence"] > after_seq
                ]
                matches.sort(key=lambda e: e["sequence"])
                self._results = [self._event_row(e) for e in matches[:limit]]
            else:
                matches = [e for e in self._db.events if e["task_id"] == tid]
                matches.sort(key=lambda e: e["sequence"])
                self._results = [self._event_row(e) for e in matches]
            return

        if norm.startswith("SELECT event_type, sequence, payload FROM") and "frank_task_events" in norm:
            tid = str(params[0])
            allowed = set(params[1:])
            matches = [
                e for e in self._db.events
                if e["task_id"] == tid and e["event_type"] in allowed
            ]
            matches.sort(key=lambda e: e["sequence"], reverse=True)
            if matches:
                event = matches[0]
                self._results = [(
                    event["event_type"], event["sequence"],
                    copy.deepcopy(event["payload"]),
                )]
            return

        if norm.startswith("SELECT payload FROM") and "frank_task_events" in norm:
            tid, etype = str(params[0]), params[1]
            matches = [
                e for e in self._db.events
                if e["task_id"] == tid and e["event_type"] == etype
            ]
            matches.sort(key=lambda e: e["sequence"], reverse=True)
            if matches:
                self._results = [(copy.deepcopy(matches[0]["payload"]),)]
            return

        if norm.startswith("SELECT COALESCE(MAX(attempt_number), 0) + 1") and "frank_execution_attempts" in norm:
            tid = str(params[0])
            numbers = [
                a["attempt_number"] for a in self._db.attempts.values()
                if a["task_id"] == tid
            ]
            self._results = [((max(numbers) if numbers else 0) + 1,)]
            return

        if norm.startswith("SELECT COALESCE(MAX(sequence), 0) + 1"):
            tid = str(params[0])
            seqs = [e["sequence"] for e in self._db.events if e["task_id"] == tid]
            self._results = [((max(seqs) if seqs else 0) + 1,)]
            return

        if norm.startswith("INSERT INTO") and "frank_tasks" in norm:
            tid = str(params[0])
            if tid in self._db.tasks:
                err = RuntimeError("duplicate")
                err.sqlstate = "23505"
                raise err
            self._db.tasks[tid] = {
                "id": tid,
                "parent_task_id": params[1],
                "project_id": params[2],
                "checkout_id": params[3],
                "status": params[4],
                "request": json.loads(params[5]),
                "version": params[6],
                "attempt_count": params[7],
                "current_attempt_id": params[8],
                "created_at": params[9],
                "updated_at": params[10],
                "completed_at": None,
                "available_at": None,
            }
            self.rowcount = 1
            return

        if norm.startswith("INSERT INTO") and "frank_task_events" in norm:
            if len(params) == 9:
                eid, tid, seq, etype, actor, fstat, tstat, payload_raw, occ = params
            else:
                eid, tid, seq, etype, actor, fstat, tstat, payload_raw = params
                occ = datetime.now(timezone.utc)
            if self._db.fail_next_event_insert:
                self._db.fail_next_event_insert = False
                raise RuntimeError("Simulated event insert failure")
            self._db.events.append({
                "id": str(eid),
                "task_id": str(tid),
                "sequence": int(seq),
                "event_type": etype,
                "actor": actor,
                "from_status": fstat,
                "to_status": tstat,
                "payload": json.loads(payload_raw),
                "occurred_at": occ,
            })
            self.rowcount = 1
            return

        if norm.startswith("INSERT INTO") and "frank_execution_attempts" in norm:
            (
                aid, tid, attempt_number, status, role_id, harness_id,
                model_id, metadata_raw, failure_category, started_at,
                finished_at, created_at,
            ) = params
            aid = str(aid)
            if aid in self._db.attempts:
                err = RuntimeError("duplicate")
                err.sqlstate = "23505"
                raise err
            self._db.attempts[aid] = {
                "id": aid,
                "task_id": str(tid),
                "attempt_number": int(attempt_number),
                "status": status,
                "role_id": role_id,
                "harness_id": harness_id,
                "model_id": model_id,
                "started_at": started_at,
                "finished_at": finished_at,
                "failure_category": failure_category,
                "metadata": json.loads(metadata_raw),
            }
            self.rowcount = 1
            return

        if norm.startswith("INSERT INTO") and "frank_worker_leases" in norm:
            tid, wid, tok, sec = params
            now = datetime.now(timezone.utc)
            exp = now + timedelta(seconds=int(sec))
            self._db.leases[str(tid)] = {
                "task_id": str(tid),
                "worker_id": wid,
                "lease_token": str(tok),
                "leased_at": now,
                "heartbeat_at": now,
                "expires_at": exp,
            }
            self._results = [(now, now, exp)]
            self.rowcount = 1
            return

        if norm.startswith("UPDATE") and "frank_execution_attempts" in norm:
            aid, tid = str(params[8]), str(params[9])
            a = self._db.attempts.get(aid)
            if a and a["task_id"] == tid:
                a["status"] = params[0]
                a["metadata"] = json.loads(params[4])
                self.rowcount = 1
            return

        if norm.startswith("UPDATE") and "frank_tasks" in norm:
            if "SET status = %s, attempt_count = %s" in norm:
                new_status, attempt_count, attempt_id, now, new_ver, tid, exp_ver = params
                t = self._db.tasks.get(str(tid))
                if t and t["version"] == exp_ver:
                    t["status"] = new_status
                    t["attempt_count"] = attempt_count
                    t["current_attempt_id"] = str(attempt_id)
                    t["updated_at"] = now
                    t["version"] = new_ver
                    self.rowcount = 1
                return
            if "SET version = version + 1, updated_at = %s WHERE id = %s AND version = %s" in norm:
                now, tid, exp_ver = params
                t = self._db.tasks.get(str(tid))
                if t and t["version"] == exp_ver:
                    t["version"] += 1
                    t["updated_at"] = now
                    self.rowcount = 1
                return
            if "SET status = %s, available_at = NULL, version = version + 1" in norm:
                new_status, tid, exp_status, exp_ver = params
                t = self._db.tasks.get(str(tid))
                if t and t["status"] == exp_status and t["version"] == exp_ver:
                    t["status"] = new_status
                    t["available_at"] = None
                    t["version"] += 1
                    t["updated_at"] = datetime.now(timezone.utc)
                    self.rowcount = 1
                    self._results = [(t["version"],)]
            elif "SET status = %s, version = %s, updated_at = %s WHERE id = %s AND version = %s" in norm:
                new_status, new_ver, now, tid, exp_ver = params
                t = self._db.tasks.get(str(tid))
                if t and t["version"] == exp_ver:
                    t["status"] = new_status
                    t["version"] = new_ver
                    t["updated_at"] = now
                    self.rowcount = 1
            elif "SET version = %s, updated_at = %s WHERE id = %s AND version = %s" in norm:
                new_ver, now, tid, exp_ver = params
                t = self._db.tasks.get(str(tid))
                if t and t["version"] == exp_ver:
                    t["version"] = new_ver
                    t["updated_at"] = now
                    self.rowcount = 1
            return

        raise AssertionError(f"Unhandled SQL in InMemoryCursor: {norm}")

    def fetchone(self):
        return self._results.pop(0) if self._results else None

    def fetchall(self):
        res = list(self._results)
        self._results = []
        return res

    @staticmethod
    def _task_row(t: dict) -> tuple:
        return (
            t["id"],
            copy.deepcopy(t["request"]),
            t["status"],
            t["created_at"],
            t["updated_at"],
            t["version"],
            t["parent_task_id"],
            t["attempt_count"],
            t["current_attempt_id"],
        )

    @staticmethod
    def _attempt_row(a: dict) -> tuple:
        return (
            a["id"],
            a["task_id"],
            a["status"],
            a["role_id"],
            a["harness_id"],
            a["model_id"],
            a["started_at"],
            a["finished_at"],
            a["failure_category"],
            copy.deepcopy(a["metadata"]),
        )

    @staticmethod
    def _event_row(e: dict) -> tuple:
        return (
            e["id"],
            e["task_id"],
            e["sequence"],
            e["event_type"],
            e["actor"],
            e["from_status"],
            e["to_status"],
            copy.deepcopy(e["payload"]),
            e["occurred_at"],
        )


class InMemoryConnection:
    def __init__(self, db: "InMemoryDatabase") -> None:
        self._db = db
        self._snapshot = None

    def __enter__(self) -> "InMemoryConnection":
        self._snapshot = (
            copy.deepcopy(self._db.tasks),
            copy.deepcopy(self._db.attempts),
            copy.deepcopy(self._db.leases),
            copy.deepcopy(self._db.events),
        )
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None and self._snapshot is not None:
            (
                self._db.tasks,
                self._db.attempts,
                self._db.leases,
                self._db.events,
            ) = self._snapshot
        return False

    def cursor(self) -> InMemoryCursor:
        return InMemoryCursor(self._db)


class InMemoryDatabase:
    def __init__(self) -> None:
        self.tasks: dict[str, dict] = {}
        self.attempts: dict[str, dict] = {}
        self.leases: dict[str, dict] = {}
        self.events: list[dict] = []
        self.fail_next_event_insert: bool = False
        self.settings = SimpleNamespace(schema="public")

    def connect(self, *, purpose: str = "test") -> InMemoryConnection:
        return InMemoryConnection(self)

    def seed_ready_task(
        self,
        *,
        project_id: str | None = None,
        checkout_id: str | None = None,
        authorization_requirements: tuple[str, ...] = (),
        attempt_status: AttemptStatus = AttemptStatus.QUEUED,
        attempt_metadata: dict | None = None,
        status: TaskStatus = TaskStatus.READY,
    ) -> tuple[str, str]:
        tid = str(uuid4())
        aid = str(uuid4())
        now = datetime.now(timezone.utc)
        req = TaskRequest(
            request="Run authorized task",
            project_id=project_id,
            checkout_id=checkout_id,
            authorization_requirements=authorization_requirements,
        )
        self.tasks[tid] = {
            "id": tid,
            "parent_task_id": None,
            "project_id": project_id,
            "checkout_id": checkout_id,
            "status": status.value,
            "request": {
                "request": req.request,
                "intended_outcome": req.intended_outcome,
                "explicit_requirements": list(req.explicit_requirements),
                "acceptance_criteria": list(req.acceptance_criteria),
                "project_id": req.project_id,
                "checkout_id": req.checkout_id,
                "user_constraints": list(req.user_constraints),
                "authorization_requirements": list(req.authorization_requirements),
            },
            "version": 1,
            "attempt_count": 1,
            "current_attempt_id": aid,
            "created_at": now,
            "updated_at": now,
            "completed_at": None,
            "available_at": None,
        }
        self.attempts[aid] = {
            "id": aid,
            "task_id": tid,
            "attempt_number": 1,
            "status": attempt_status.value,
            "role_id": "coder",
            "harness_id": "codex",
            "model_id": "gpt-5",
            "started_at": now if attempt_status == AttemptStatus.RUNNING else None,
            "finished_at": None,
            "failure_category": None,
            "metadata": dict(attempt_metadata or {}),
        }
        self.events.append({
            "id": str(uuid4()),            "task_id": tid,
            "sequence": 1,
            "event_type": "task.created",
            "actor": "user",
            "from_status": None,
            "to_status": status.value,
            "payload": {"request_recorded": True},
            "occurred_at": now,
        })
        return tid, aid


class StubEnvironment:
    def close(self):
        pass


class FakeExecutionCoordinator:
    def recovery_capabilities(self, harness_id: str):
        if harness_id != "codex":
            return frozenset()
        return frozenset({
            ExecutionRecoveryCapability.LIVE_PROCESS_REATTACHMENT,
            ExecutionRecoveryCapability.TERMINAL_STATE_RECONCILIATION,
        })

    def __init__(self, db: InMemoryDatabase) -> None:
        self._db = db
        self.started_requests: list[HarnessExecutionRequest] = []
        self.polled: list[tuple[str, str]] = []
        self.cancelled: list[tuple[str, str]] = []

    def start(self, request: HarnessExecutionRequest, *, actor: str = "worker"):
        self.started_requests.append(request)
        aid = str(request.attempt_id)
        self._db.attempts[aid]["status"] = AttemptStatus.RUNNING.value
        self._db.attempts[aid]["started_at"] = datetime.now(timezone.utc)
        self._db.attempts[aid]["metadata"].update({
            "dispatch_state": "started",
            "harness_execution_id": f"exec-{aid[:8]}",
            "native_process_id": "12345",
            "native_manifest_path": "/tmp/manifest.json",
            "native_session_id": "sess-123",
        })
        return HarnessExecution(
            execution_id=f"exec-{aid[:8]}",
            harness_id="codex",
            task_id=str(request.task_id),
            attempt_id=aid,
            status="running",
            native_session_id="sess-123",
        )

    def poll(self, task_id: str, attempt_id: str, *, actor: str = "worker"):
        self.polled.append((task_id, attempt_id))
        return SimpleNamespace(status="running")

    def cancel(self, task_id: str, attempt_id: str):
        self.cancelled.append((task_id, attempt_id))


class MappingPolicyEvaluator:
    """Deterministic evaluator for opaque requirement identifiers."""

    def __init__(
        self,
        outcomes: dict[str, AuthorizationOutcome],
        *,
        empty_outcome: AuthorizationOutcome = AuthorizationOutcome.SATISFIED,
        policy_reference: str = "policy:default-v1",
    ) -> None:
        self.outcomes = dict(outcomes)
        self.empty_outcome = empty_outcome
        self.policy_reference = policy_reference
        self.calls: list[AuthorizationContext] = []

    def evaluate(self, context: AuthorizationContext) -> AuthorizationDecision:
        self.calls.append(context)
        if not context.requirements:
            return AuthorizationDecision(
                outcome=self.empty_outcome,
                requirements_evaluated=(),
                policy_context_fingerprint=context.policy_context_fingerprint,
                reason="No requirements specified.",
                policy_reference=self.policy_reference,
            )

        unknown = []
        denied = []
        approval = []
        for req in context.requirements:
            res = self.outcomes.get(req, AuthorizationOutcome.UNKNOWN)
            if res == AuthorizationOutcome.UNKNOWN:
                unknown.append(req)
            elif res == AuthorizationOutcome.DENIED:
                denied.append(req)
            elif res == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                approval.append(req)

        if denied:
            outcome = AuthorizationOutcome.DENIED
            reason = "Denied by policy."
        elif unknown:
            outcome = AuthorizationOutcome.UNKNOWN
            reason = "Unknown authorization requirement."
        elif approval:
            outcome = AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL
            reason = "Human approval required."
        else:
            outcome = AuthorizationOutcome.SATISFIED
            reason = "All requirements satisfied."

        return AuthorizationDecision(
            outcome=outcome,
            requirements_evaluated=context.requirements,
            policy_context_fingerprint=context.policy_context_fingerprint,
            reason=reason,
            policy_reference=self.policy_reference,
            unknown_requirements=tuple(unknown),
            denied_requirements=tuple(denied),
            approval_required_requirements=tuple(approval),
        )


def prepare_project(tmp_path: Path, name: str = "sample-project") -> Path:
    project_dir = tmp_path / name
    shutil.copytree(EXAMPLES / "sample-project", project_dir)
    lock = {
        "schema_version": 1,
        "lock_version": 1,
        "generated_by": "auth-test",
        "resources": [
            {
                "id": "core.safety-baseline",
                "type": "instruction",
                "version": "1.0.0",
                "source": "builtin",
            }
        ],
    }
    (project_dir / ".frankenstein" / "resource-lock.yaml").write_text(
        yaml.safe_dump(lock, sort_keys=False),
        encoding="utf-8",
    )
    return project_dir


def make_runtime(
    db: InMemoryDatabase,
    *,
    evaluator=None,
    registry: ProjectLocationRegistry | None = None,
    tmp_path: Path | None = None,
    policy_context_provider=None,
):
    repo = PostgresTaskRepository(db)
    workers = WorkerCoordinator(db)
    orch = OrchestrationService(task_repository=repo, worker_coordinator=workers)
    exec_coord = FakeExecutionCoordinator(db)
    global_root = (tmp_path / "global") if tmp_path else None
    if global_root is not None:
        global_root.mkdir(exist_ok=True)
    app = ApplicationRuntime(
        environment=StubEnvironment(),
        context=ContextEngine(),
        location_registry=registry,
        builtin_resource_root=ROOT / "resources",
        global_resource_root=global_root,
        database_runtime=db,
        task_repository=repo,
        worker_coordinator=workers,
        orchestration=orch,
        harness_execution_coordinator=exec_coord,
        authorization_evaluator=evaluator,
        policy_context_provider=policy_context_provider,
    )
    return app, repo, workers, orch, exec_coord


def make_request_factory():
    def _factory(task, attempt, context_result=None):
        return HarnessExecutionRequest(
            task_id=str(task.id),
            attempt_id=str(attempt.id),
            role_id=attempt.role_id or "coder",
            prompt=task.request.request,
            context={"prepared": True, "project_id": getattr(context_result, "project_id", None)},
            model_id=attempt.model_id,
            project_id=task.request.project_id,
            checkout_id=task.request.checkout_id,
        )

    return _factory


# ---------------------------------------------------------------------------
# 1. Authorization contract & fail-closed tests
# ---------------------------------------------------------------------------


def test_authorization_outcomes_and_unknown_default_deny():
    ctx = AuthorizationContext(
        task_id="t-1",
        task_version=1,
        requirements=("opaque-req-1", "opaque-req-2"),
    )

    satisfied_eval = MappingPolicyEvaluator({
        "opaque-req-1": AuthorizationOutcome.SATISFIED,
        "opaque-req-2": AuthorizationOutcome.SATISFIED,
    })
    assert evaluate_authorization(satisfied_eval, ctx).outcome == AuthorizationOutcome.SATISFIED

    approval_eval = MappingPolicyEvaluator({
        "opaque-req-1": AuthorizationOutcome.SATISFIED,
        "opaque-req-2": AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
    })
    assert evaluate_authorization(approval_eval, ctx).outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL

    denied_eval = MappingPolicyEvaluator({
        "opaque-req-1": AuthorizationOutcome.DENIED,
        "opaque-req-2": AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
    })
    assert evaluate_authorization(denied_eval, ctx).outcome == AuthorizationOutcome.DENIED

    # Unknown requirement fails closed to UNKNOWN
    unknown_eval = MappingPolicyEvaluator({"opaque-req-1": AuthorizationOutcome.SATISFIED})
    dec = evaluate_authorization(unknown_eval, ctx)
    assert dec.outcome == AuthorizationOutcome.UNKNOWN
    assert dec.unknown_requirements == ("opaque-req-2",)


def test_missing_or_broken_evaluator_fails_closed():
    ctx = AuthorizationContext(task_id="t-1", task_version=1, requirements=("req-a",))
    assert evaluate_authorization(None, ctx).outcome == AuthorizationOutcome.UNKNOWN

    class ExplodingEvaluator:
        def evaluate(self, context):
            raise RuntimeError("boom")

    assert evaluate_authorization(ExplodingEvaluator(), ctx).outcome == AuthorizationOutcome.UNKNOWN

    class WrongTypeEvaluator:
        def evaluate(self, context):
            return "satisfied"

    assert evaluate_authorization(WrongTypeEvaluator(), ctx).outcome == AuthorizationOutcome.UNKNOWN

    class MismatchedFingerprintEvaluator:
        def evaluate(self, context):
            return AuthorizationDecision(
                outcome=AuthorizationOutcome.SATISFIED,
                requirements_evaluated=context.requirements,
                policy_context_fingerprint="tampered",
            )

    assert evaluate_authorization(MismatchedFingerprintEvaluator(), ctx).outcome == AuthorizationOutcome.UNKNOWN


def test_standard_runtime_requires_policy_evaluator():
    db = InMemoryDatabase()
    app, *_ = make_runtime(db, evaluator=None)
    try:
        with pytest.raises(RuntimeError, match="authorization policy evaluator"):
            app.create_harness_worker(
                request_factory=make_request_factory(),
                worker_id="worker-1",
            )
    finally:
        app.close()


# ---------------------------------------------------------------------------
# 2. Human approval, rejection, invalid approver, stale/replay protection
# ---------------------------------------------------------------------------


def test_approval_and_rejection_lifecycle_and_no_lease_on_approval():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(authorization_requirements=("opaque-deploy",))
    evaluator = MappingPolicyEvaluator({
        "opaque-deploy": AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
    })
    app, repo, _, orch, exec_coord = make_runtime(db, evaluator=evaluator)
    try:
        worker = app.create_harness_worker(
            request_factory=make_request_factory(),
            worker_id="worker-1",
        )
        # First pass moves READY -> WAITING_FOR_APPROVAL without creating a lease
        assert worker.claim_and_dispatch() is None
        task = repo.get_task(tid)
        assert task.status == TaskStatus.WAITING_FOR_APPROVAL
        assert db.leases == {}
        assert exec_coord.started_requests == []

        events = repo.list_events(tid)
        req_event = [e for e in events if e.event_type == "authorization.approval_requested"][-1]
        fp = req_event.payload["policy_context_fingerprint"]

        # Generic APIs must not be able to forge approval evidence or approve a task.
        with pytest.raises(ValueError, match="reserved"):
            repo.append_event(
                tid,
                event_type="authorization.approved",
                payload={"approver_id": "forged-user"},
                actor="forged-user",
            )
        with pytest.raises(InvalidTaskTransition, match="approve_task"):
            repo.transition(
                tid,
                expected_version=task.version,
                target=TaskStatus.READY,
                reason="Attempted generic approval",
                actor="forged-user",
            )

        # An unrelated audit event must not invalidate the pending approval request.
        repo.append_event(
            tid,
            event_type="orchestration.review_note",
            payload={"note": "Additional review context recorded."},
            actor="reviewer",
        )
        task = repo.get_task(tid)

        # Approve: WAITING_FOR_APPROVAL -> READY (no lease, no attempt, no process)
        approved_task = orch.approve_task(
            tid,
            expected_version=task.version,
            approver_id="alice@example.com",
            requirements_covered=("opaque-deploy",),
            policy_reference="ticket-42",
            policy_context_fingerprint=fp,
            reason="Reviewed and approved",
        )
        assert approved_task.status == TaskStatus.READY
        assert db.leases == {}
        assert exec_coord.started_requests == []

        # Second pass claims and dispatches
        session = worker.claim_and_dispatch()
        assert session is not None
        assert session.task_id == tid
        assert repo.get_task(tid).status == TaskStatus.EXECUTING
        assert len(exec_coord.started_requests) == 1

        # Test rejection on a second task
        tid2, _ = db.seed_ready_task(authorization_requirements=("opaque-deploy",))
        assert worker.claim_and_dispatch() is None
        task2 = repo.get_task(tid2)
        assert task2.status == TaskStatus.WAITING_FOR_APPROVAL
        fp2 = [
            e for e in repo.list_events(tid2)
            if e.event_type == "authorization.approval_requested"
        ][-1].payload["policy_context_fingerprint"]

        repo.append_event(
            tid2,
            event_type="orchestration.review_note",
            payload={"note": "Additional rejection review context recorded."},
            actor="reviewer",
        )
        task2 = repo.get_task(tid2)

        rejected = orch.reject_task(
            tid2,
            expected_version=task2.version,
            approver_id="bob@example.com",
            requirements_rejected=("opaque-deploy",),
            policy_reference="ticket-43",
            policy_context_fingerprint=fp2,
            reason="Too risky",
        )
        assert rejected.status == TaskStatus.CANCELLED
        assert worker.claim_and_dispatch() is None
    finally:
        app.close()


@pytest.mark.parametrize("bad_approver", ["", "   ", "system", "worker", "Orchestrator", "agent", "bad\nuser"])
def test_invalid_approver_identity_rejected(bad_approver):
    with pytest.raises(InvalidApproverError):
        ApprovalEvidence(
            approver_id=bad_approver,
            decided_at=datetime.now(timezone.utc),
            requirements_covered=("req-1",),
            policy_reference="ticket-1",
            policy_context_fingerprint="abc123",
        )


def test_stale_approval_policy_context_and_requirement_changes_rejected():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(authorization_requirements=("req-alpha",))
    context_epoch = {"epoch": "v1"}
    evaluator = MappingPolicyEvaluator({"req-alpha": AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL})
    app, repo, _, orch, _ = make_runtime(
        db,
        evaluator=evaluator,
        policy_context_provider=lambda t, a, c: dict(context_epoch),
    )
    try:
        worker = app.create_harness_worker(
            request_factory=make_request_factory(),
            worker_id="worker-1",
        )
        assert worker.claim_and_dispatch() is None
        task = repo.get_task(tid)
        fp_v1 = [
            e for e in repo.list_events(tid)
            if e.event_type == "authorization.approval_requested"
        ][-1].payload["policy_context_fingerprint"]

        # Stale version rejected
        with pytest.raises(OrchestrationServiceError):
            orch.approve_task(
                tid,
                expected_version=task.version - 1,
                approver_id="alice",
                requirements_covered=("req-alpha",),
                policy_reference="ticket-1",
                policy_context_fingerprint=fp_v1,
            )

        # Wrong requirements rejected
        with pytest.raises(OrchestrationServiceError):
            orch.approve_task(
                tid,
                expected_version=task.version,
                approver_id="alice",
                requirements_covered=("req-other",),
                policy_reference="ticket-1",
                policy_context_fingerprint=fp_v1,
            )

        # Wrong policy-context fingerprint rejected
        with pytest.raises(OrchestrationServiceError):
            orch.approve_task(
                tid,
                expected_version=task.version,
                approver_id="alice",
                requirements_covered=("req-alpha",),
                policy_reference="ticket-1",
                policy_context_fingerprint="stale-fp",
            )

        # Valid approval succeeds
        approved = orch.approve_task(
            tid,
            expected_version=task.version,
            approver_id="alice",
            requirements_covered=("req-alpha",),
            policy_reference="ticket-1",
            policy_context_fingerprint=fp_v1,
        )
        assert approved.status == TaskStatus.READY

        # Now policy context changes before dispatch -> approval is stale, re-requests approval!
        context_epoch["epoch"] = "v2"
        assert worker.claim_and_dispatch() is None
        assert repo.get_task(tid).status == TaskStatus.WAITING_FOR_APPROVAL
        assert db.leases == {}
    finally:
        app.close()


def test_requirement_change_blocks_claim():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(authorization_requirements=("req-1",))
    evaluator = MappingPolicyEvaluator({"req-1": AuthorizationOutcome.SATISFIED})
    app, repo, workers, _, _ = make_runtime(db, evaluator=evaluator)
    try:
        task = repo.get_task(tid)
        ctx = AuthorizationContext(
            task_id=tid,
            task_version=task.version,
            requirements=("req-1",),
        )
        decision = evaluate_authorization(evaluator, ctx)

        # Simulate requirements changing in DB before claim transaction
        db.tasks[tid]["request"]["authorization_requirements"] = ["req-1", "req-2"]
        lease = workers.claim_authorized_task(
            "worker-1",
            task_id=tid,
            expected_version=task.version,
            expected_requirements=("req-1",),
            decision=decision,
            evaluator=evaluator,
            auth_context_builder=lambda t, a: AuthorizationContext(
                task_id=str(t.id),
                task_version=t.version,
                requirements=t.request.authorization_requirements,
                policy_context_fingerprint=ctx.policy_context_fingerprint,
            ),
        )
        assert lease is None
        assert db.leases == {}
    finally:
        app.close()


def test_concurrent_approval_and_worker_claim_conflict():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(authorization_requirements=("req-1",))
    evaluator = MappingPolicyEvaluator({"req-1": AuthorizationOutcome.SATISFIED})
    app, repo, workers, _, _ = make_runtime(db, evaluator=evaluator)
    try:
        task = repo.get_task(tid)
        ctx = AuthorizationContext(
            task_id=tid,
            task_version=task.version,
            requirements=("req-1",),
        )
        decision = evaluate_authorization(evaluator, ctx)

        # Simulate concurrent version bump before claim
        db.tasks[tid]["version"] += 1
        lease = workers.claim_authorized_task(
            "worker-1",
            task_id=tid,
            expected_version=task.version,
            expected_requirements=("req-1",),
            decision=decision,
            evaluator=evaluator,
            auth_context_builder=lambda t, a: ctx,
        )
        assert lease is None
        assert db.leases == {}
    finally:
        app.close()


# ---------------------------------------------------------------------------
# 3. Project/checkout identity & context preparation failures
# ---------------------------------------------------------------------------


def test_project_and_checkout_identity_mismatch_and_context_failure_before_claim(tmp_path):
    project_dir = prepare_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    location = registry.register(project_dir)

    db = InMemoryDatabase()
    evaluator = MappingPolicyEvaluator({"req-1": AuthorizationOutcome.SATISFIED})
    app, repo, _, _, exec_coord = make_runtime(
        db,
        evaluator=evaluator,
        registry=registry,
        tmp_path=tmp_path,
    )
    try:
        worker = app.create_harness_worker(
            request_factory=make_request_factory(),
            worker_id="worker-1",
        )

        # 1. Checkout without project fails before claim
        tid1, _ = db.seed_ready_task(
            project_id=None,
            checkout_id=str(location.location_id),
            authorization_requirements=("req-1",),
        )
        with pytest.raises(HarnessWorkerError, match="without project_id"):
            worker.claim_and_dispatch()
        assert db.leases == {}
        assert repo.get_task(tid1).status == TaskStatus.READY

        # 2. Unregistered/mismatched checkout fails in _build_context_result before claim
        db.tasks[tid1]["status"] = TaskStatus.CANCELLED.value
        tid2, _ = db.seed_ready_task(
            project_id="sample-project",
            checkout_id=str(uuid4()),
            authorization_requirements=("req-1",),
        )
        with pytest.raises(HarnessWorkerError, match="Context preparation failed"):
            worker.claim_and_dispatch()
        assert db.leases == {}
        assert repo.get_task(tid2).status == TaskStatus.READY

        # 3. Valid registered project & checkout succeeds via _build_context_result
        db.tasks[tid2]["status"] = TaskStatus.CANCELLED.value
        tid3, _ = db.seed_ready_task(
            project_id="sample-project",
            checkout_id=str(location.location_id),
            authorization_requirements=("req-1",),
        )
        session = worker.claim_and_dispatch()
        assert session is not None
        assert session.task_id == tid3
        assert exec_coord.started_requests[0].context["project_id"] == "sample-project"
    finally:
        app.close()


# ---------------------------------------------------------------------------
# 4. Revocation, retry, recovery, duplicate dispatch, and atomicity
# ---------------------------------------------------------------------------


def test_revocation_and_expired_lease_recovery():
    db = InMemoryDatabase()
    tid, aid = db.seed_ready_task(authorization_requirements=("req-deploy",))
    evaluator = MappingPolicyEvaluator({
        "req-deploy": AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
    })
    app, repo, workers, orch, exec_coord = make_runtime(db, evaluator=evaluator)
    try:
        worker = app.create_harness_worker(
            request_factory=make_request_factory(),
            worker_id="worker-1",
        )
        assert worker.claim_and_dispatch() is None
        task = repo.get_task(tid)
        fp = [
            e for e in repo.list_events(tid)
            if e.event_type == "authorization.approval_requested"
        ][-1].payload["policy_context_fingerprint"]

        orch.approve_task(
            tid,
            expected_version=task.version,
            approver_id="alice",
            requirements_covered=("req-deploy",),
            policy_reference="ticket-99",
            policy_context_fingerprint=fp,
        )
        session = worker.claim_and_dispatch()
        assert session is not None

        # Simulate expired lease -> recovery succeeds WITHOUT requiring new approval
        db.leases.clear()
        orig_claim_recoverable = orch.claim_recoverable_task
        orch.claim_recoverable_task = lambda **kw: SimpleNamespace(
            task_id=UUID(tid),
            worker_id="worker-2",
            token=uuid4(),
            leased_at=datetime.now(timezone.utc),
            heartbeat_at=datetime.now(timezone.utc),
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=60),
        )
        worker2 = app.create_harness_worker(
            request_factory=make_request_factory(),
            worker_id="worker-2",
        )
        recovered = worker2.recover_next_execution()
        assert recovered is not None
        assert recovered.task_id == tid
        assert len(exec_coord.started_requests) == 1  # Never redispatched!

        # Now revoke authorization -> recovery is blocked
        current = repo.get_task(tid)
        orch.revoke_authorization(
            tid,
            expected_version=current.version,
            actor="security-admin",
            reason="Credential compromised",
        )
        with pytest.raises(HarnessWorkerError, match="could not be safely reattached"):
            worker2.recover_next_execution()
        # Durable revocation evidence blocks recovery; transient failures must not leave a sticky metadata flag.
        assert "recovery_blocked" not in db.attempts[aid]["metadata"]
        orch.claim_recoverable_task = orig_claim_recoverable
    finally:
        app.close()


def test_retry_reevaluates_machine_policy_and_prevents_duplicate_dispatch():
    db = InMemoryDatabase()
    tid, aid = db.seed_ready_task(authorization_requirements=("req-1",))
    evaluator = MappingPolicyEvaluator({"req-1": AuthorizationOutcome.SATISFIED})
    app, repo, _, orch, exec_coord = make_runtime(db, evaluator=evaluator)
    try:
        worker = app.create_harness_worker(
            request_factory=make_request_factory(),
            worker_id="worker-1",
        )
        # Duplicate dispatch prevented if dispatch_state already exists
        db.attempts[aid]["metadata"]["dispatch_state"] = "started"
        assert worker.claim_and_dispatch() is None
        assert exec_coord.started_requests == []

        # Clear dispatch_state, simulate retry -> policy is re-evaluated!
        db.attempts[aid]["metadata"].clear()
        evaluator.outcomes["req-1"] = AuthorizationOutcome.DENIED
        assert worker.claim_and_dispatch() is None
        assert repo.get_task(tid).status == TaskStatus.FAILED
        assert db.leases == {}
        assert exec_coord.started_requests == []
    finally:
        app.close()


def test_event_atomicity_and_sensitive_data_rejection():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(
        authorization_requirements=("req-1",),
        status=TaskStatus.WAITING_FOR_APPROVAL,
    )
    repo = PostgresTaskRepository(db)
    task = repo.get_task(tid)
    fp = compute_policy_context_fingerprint(requirements=("req-1",))
    db.events.append({
        "id": str(uuid4()),
        "task_id": tid,
        "sequence": 2,
        "event_type": "authorization.approval_requested",
        "actor": "orchestrator",
        "from_status": TaskStatus.READY.value,
        "to_status": TaskStatus.WAITING_FOR_APPROVAL.value,
        "payload": {
            "outcome": AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL.value,
            "requirements": ["req-1"],
            "approval_required_requirements": ["req-1"],
            "policy_context_fingerprint": fp,
            "policy_reference": "policy:test-v1",
            "task_version": task.version - 1,
        },
        "occurred_at": datetime.now(timezone.utc),
    })

    # Sensitive data rejected in context / approval
    with pytest.raises(SensitiveDataError):
        compute_policy_context_fingerprint(
            requirements=("req-1",),
            policy_context={"access_token": "secret-123"},
        )
    with pytest.raises(SensitiveDataError):
        compute_policy_context_fingerprint(
            requirements=("req-1",),
            policy_context={"environment": {"PATH": "/usr/bin"}},
        )

    # Atomicity: if event insert fails, task state transition rolls back
    db.fail_next_event_insert = True
    evidence = ApprovalEvidence(
        approver_id="alice",
        decided_at=datetime.now(timezone.utc),
        requirements_covered=("req-1",),
        policy_reference="ticket-1",
        policy_context_fingerprint=fp,
    )
    with pytest.raises(RuntimeError, match="Simulated event insert failure"):
        repo.approve_task(tid, expected_version=task.version, evidence=evidence)

    # State and version must be rolled back!
    after = repo.get_task(tid)
    assert after.status == TaskStatus.WAITING_FOR_APPROVAL
    assert after.version == task.version


def test_low_level_custom_worker_compatibility():
    # Direct HarnessWorker without authorization_evaluator still works for custom/testing use
    lease = SimpleNamespace(
        task_id="t-custom",
        worker_id="w-custom",
        token="tok",
        leased_at=datetime.now(timezone.utc),
        heartbeat_at=datetime.now(timezone.utc),
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=60),
    )
    repo = SimpleNamespace(
        get_task=lambda tid: SimpleNamespace(id="t-custom", current_attempt_id="a-custom"),
        get_attempts=lambda tid: [SimpleNamespace(id="a-custom", status=AttemptStatus.QUEUED, metadata={})],
    )
    orch = SimpleNamespace(
        claim_next_task=lambda **kw: lease,
        heartbeat=lambda l, **kw: l,
    )
    worker_coord = SimpleNamespace(release=lambda l: True)
    exec_coord = SimpleNamespace(
        start=lambda req, actor="w": SimpleNamespace(execution_id="exec-1"),
        poll=lambda *a, **kw: SimpleNamespace(status="running"),
        cancel=lambda *a, **kw: None,
    )
    worker = HarnessWorker(
        orchestration=orch,
        repository=repo,
        worker_coordinator=worker_coord,
        execution_coordinator=exec_coord,
        request_factory=lambda t, a: HarnessExecutionRequest(
            task_id="t-custom",
            attempt_id="a-custom",
            role_id="coder",
            prompt="hello",
        ),
        worker_id="w-custom",
    )
    session = worker.claim_and_dispatch()
    assert session is not None
    assert session.execution_id == "exec-1"



def test_task_analysis_proposal_and_approval_are_durable_and_do_not_authorize_execution():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task()
    repo = PostgresTaskRepository(db)
    orch = OrchestrationService(task_repository=repo)
    task = repo.get_task(tid)
    analysis = TaskAnalysis(
        suggested_task_type="implementation",
        suggested_capabilities=("coding",),
        evidence=(TaskEvidence("request", "Run authorized task", 0, 19),),
        analyzer_id="fixture",
    )

    proposal = orch.record_task_analysis(
        tid, analysis, expected_version=task.version,
    )
    current = repo.get_task(tid)
    approval = approve_task_analysis(
        current.request, analysis, approved_by="reviewer",
        task_type="implementation", required_capabilities=("coding",),
        acceptance_criteria=(),
    )
    event = orch.approve_task_analysis(
        tid, analysis, approval, expected_version=current.version,
    )

    assert proposal.event_type == "task_analysis.proposed"
    assert event.event_type == "task_analysis.approved"
    assert event.actor == "reviewer"
    assert repo.get_task(tid).status == TaskStatus.READY
    assert db.leases == {}
    assert not any(e["event_type"].startswith("authorization.") for e in db.events)
    assert [e["event_type"] for e in db.events if e["event_type"].startswith("task_analysis.")] == [
        "task_analysis.proposed", "task_analysis.approved",
    ]


def test_task_analysis_approval_requires_latest_matching_persisted_proposal():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task()
    repo = PostgresTaskRepository(db)
    task = repo.get_task(tid)
    analysis = TaskAnalysis(analyzer_id="fixture")
    approval = approve_task_analysis(
        task.request, analysis, approved_by="reviewer",
        task_type=None, required_capabilities=(), acceptance_criteria=(),
    )

    with pytest.raises(RepositoryError, match="proposal"):
        repo.approve_task_analysis(
            tid, analysis, approval, expected_version=task.version,
        )


def test_task_analysis_approval_rejects_changed_analysis_after_proposal():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task()
    repo = PostgresTaskRepository(db)
    task = repo.get_task(tid)
    original = TaskAnalysis(analyzer_id="fixture")
    repo.record_task_analysis(
        tid, original, expected_version=task.version, actor="fixture",
    )
    current = repo.get_task(tid)
    changed = TaskAnalysis(suggested_capabilities=("shell",), analyzer_id="fixture")
    approval = approve_task_analysis(
        current.request, changed, approved_by="reviewer",
        task_type=None, required_capabilities=(), acceptance_criteria=(),
    )

    with pytest.raises(RepositoryError, match="stale"):
        repo.approve_task_analysis(
            tid, changed, approval, expected_version=current.version,
        )


@pytest.mark.parametrize(
    "event_type",
    ("task_analysis.proposed", "task_analysis.approved"),
)
def test_generic_event_append_cannot_forge_task_analysis_events(event_type):
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task()
    repo = PostgresTaskRepository(db)

    with pytest.raises(ValueError, match="reserved"):
        repo.append_event(
            tid, event_type=event_type,
            payload={"approved": True}, actor="reviewer",
        )


def test_execution_preparation_requires_latest_durable_analysis_approval_when_requested():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(status=TaskStatus.PLANNING)
    task_repo = PostgresTaskRepository(db)
    task = task_repo.get_task(tid)
    analysis = TaskAnalysis(analyzer_id="fixture")
    proposal = task_repo.record_task_analysis(
        tid, analysis, expected_version=task.version, actor="fixture",
    )
    current = task_repo.get_task(tid)
    approval = approve_task_analysis(
        current.request, analysis, approved_by="reviewer",
        task_type=None, required_capabilities=(), acceptance_criteria=(),
    )
    task_repo.approve_task_analysis(
        tid, analysis, approval, expected_version=current.version,
    )
    current = task_repo.get_task(tid)
    attempt = ExecutionAttempt(
        task_id=tid, status=AttemptStatus.QUEUED,
        role_id="coder", harness_id="codex", model_id="gpt-5",
    )

    task_repo.prepare_execution(
        attempt,
        expected_version=current.version,
        required_analysis_fingerprint=approval.analysis_fingerprint,
        required_request_fingerprint=approval.request_fingerprint,
    )

    assert task_repo.get_task(tid).status == TaskStatus.READY


def test_execution_preparation_rejects_unapproved_or_superseded_analysis():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(status=TaskStatus.PLANNING)
    task_repo = PostgresTaskRepository(db)
    task = task_repo.get_task(tid)
    analysis = TaskAnalysis(analyzer_id="fixture")
    task_repo.record_task_analysis(
        tid, analysis, expected_version=task.version, actor="fixture",
    )
    current = task_repo.get_task(tid)
    approval = approve_task_analysis(
        current.request, analysis, approved_by="reviewer",
        task_type=None, required_capabilities=(), acceptance_criteria=(),
    )

    with pytest.raises(RepositoryError, match="approval"):
        task_repo.prepare_execution(
            ExecutionAttempt(task_id=tid, status=AttemptStatus.QUEUED),
            expected_version=current.version,
            required_analysis_fingerprint=approval.analysis_fingerprint,
            required_request_fingerprint=approval.request_fingerprint,
        )
    assert task_repo.get_task(tid).status == TaskStatus.PLANNING
    assert len(db.attempts) == 1


def test_new_analysis_proposal_invalidates_previous_approval_for_execution():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(status=TaskStatus.PLANNING)
    repo = PostgresTaskRepository(db)
    task = repo.get_task(tid)
    original = TaskAnalysis(analyzer_id="fixture")
    repo.record_task_analysis(
        tid, original, expected_version=task.version, actor="fixture",
    )
    current = repo.get_task(tid)
    approval = approve_task_analysis(
        current.request, original, approved_by="reviewer",
        task_type=None, required_capabilities=(), acceptance_criteria=(),
    )
    repo.approve_task_analysis(
        tid, original, approval, expected_version=current.version,
    )
    current = repo.get_task(tid)
    revised = TaskAnalysis(suggested_capabilities=("coding",), analyzer_id="fixture")
    repo.record_task_analysis(
        tid, revised, expected_version=current.version, actor="fixture",
    )
    current = repo.get_task(tid)

    with pytest.raises(RepositoryError, match="approval"):
        repo.prepare_execution(
            ExecutionAttempt(task_id=tid, status=AttemptStatus.QUEUED),
            expected_version=current.version,
            required_analysis_fingerprint=approval.analysis_fingerprint,
            required_request_fingerprint=approval.request_fingerprint,
        )
    assert repo.get_task(tid).status == TaskStatus.PLANNING


def test_service_opt_in_gate_blocks_execution_without_approved_analysis():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(status=TaskStatus.PLANNING)
    repo = PostgresTaskRepository(db)
    service = OrchestrationService(
        task_repository=repo, require_approved_task_analysis=True,
    )
    task = repo.get_task(tid)
    plan = build_execution_plan(
        roles=(RoleDefinition("coder"),),
        candidates=(RoutingCandidate("codex", "gpt-5"),),
    )

    with pytest.raises(OrchestrationServiceError, match="approved task analysis"):
        service.prepare_execution(
            tid, plan, expected_version=task.version,
        )
    assert repo.get_task(tid).status == TaskStatus.PLANNING
    assert len(db.attempts) == 1


def test_service_default_keeps_legacy_execution_preparation_behavior():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(status=TaskStatus.PLANNING)
    repo = PostgresTaskRepository(db)
    service = OrchestrationService(task_repository=repo)
    task = repo.get_task(tid)
    plan = build_execution_plan(
        roles=(RoleDefinition("coder"),),
        candidates=(RoutingCandidate("codex", "gpt-5"),),
    )

    result = service.prepare_execution(
        tid, plan, expected_version=task.version,
    )

    assert result.task.status == TaskStatus.READY


def test_service_prepares_execution_with_matching_durable_analysis_approval():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(status=TaskStatus.PLANNING)
    repo = PostgresTaskRepository(db)
    service = OrchestrationService(
        task_repository=repo, require_approved_task_analysis=True,
    )
    task = repo.get_task(tid)
    analysis = TaskAnalysis(analyzer_id="fixture")
    service.record_task_analysis(
        tid, analysis, expected_version=task.version, actor="fixture",
    )
    current = repo.get_task(tid)
    approval = approve_task_analysis(
        current.request, analysis, approved_by="reviewer",
        task_type=None, required_capabilities=(), acceptance_criteria=(),
    )
    service.approve_task_analysis(
        tid, analysis, approval, expected_version=current.version,
    )
    current = repo.get_task(tid)
    plan = build_approved_execution_plan(
        roles=(RoleDefinition("coder"),),
        candidates=(RoutingCandidate("codex", "gpt-5"),),
        approval=approval,
    )

    result = service.prepare_execution(
        tid, plan, expected_version=current.version,
        approved_analysis=approval, task_analysis=analysis,
    )

    assert result.task.status == TaskStatus.READY
    assert db.events[-1]["event_type"] == "execution.prepared"


def test_service_rejects_unbound_plan_even_when_approval_is_supplied():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(status=TaskStatus.PLANNING)
    repo = PostgresTaskRepository(db)
    service = OrchestrationService(
        task_repository=repo, require_approved_task_analysis=True,
    )
    task = repo.get_task(tid)
    analysis = TaskAnalysis(analyzer_id="fixture")
    service.record_task_analysis(
        tid, analysis, expected_version=task.version, actor="fixture",
    )
    current = repo.get_task(tid)
    approval = approve_task_analysis(
        current.request, analysis, approved_by="reviewer",
        task_type=None, required_capabilities=(), acceptance_criteria=(),
    )
    service.approve_task_analysis(
        tid, analysis, approval, expected_version=current.version,
    )
    current = repo.get_task(tid)
    unbound_plan = build_execution_plan(
        roles=(RoleDefinition("coder"),),
        candidates=(RoutingCandidate("codex", "gpt-5"),),
    )

    with pytest.raises(OrchestrationServiceError, match="not built"):
        service.prepare_execution(
            tid, unbound_plan, expected_version=current.version,
            approved_analysis=approval, task_analysis=analysis,
        )
    assert repo.get_task(tid).status == TaskStatus.PLANNING


def test_repository_execution_gate_rejects_mismatched_request_fingerprint_atomically():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(status=TaskStatus.PLANNING)
    repo = PostgresTaskRepository(db)
    task = repo.get_task(tid)
    analysis = TaskAnalysis(analyzer_id="fixture")
    repo.record_task_analysis(
        tid, analysis, expected_version=task.version, actor="fixture",
    )
    current = repo.get_task(tid)
    approval = approve_task_analysis(
        current.request, analysis, approved_by="reviewer",
        task_type=None, required_capabilities=(), acceptance_criteria=(),
    )
    repo.approve_task_analysis(
        tid, analysis, approval, expected_version=current.version,
    )
    current = repo.get_task(tid)
    attempt_ids_before = set(db.attempts)
    event_count_before = len(db.events)

    with pytest.raises(RepositoryError, match="stale or does not match"):
        repo.prepare_execution(
            ExecutionAttempt(
                task_id=tid, status=AttemptStatus.QUEUED,
                role_id="coder", harness_id="codex", model_id="gpt-5",
            ),
            expected_version=current.version,
            required_analysis_fingerprint=approval.analysis_fingerprint,
            required_request_fingerprint="0" * 64,
        )

    unchanged = repo.get_task(tid)
    assert unchanged.status == TaskStatus.PLANNING
    assert unchanged.version == current.version
    assert set(db.attempts) == attempt_ids_before
    assert len(db.events) == event_count_before
    assert not any(e["event_type"] == "execution.prepared" for e in db.events)


def test_repository_execution_gate_rejects_malformed_fingerprints_without_mutation():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(status=TaskStatus.PLANNING)
    repo = PostgresTaskRepository(db)
    task = repo.get_task(tid)
    attempt_ids_before = set(db.attempts)
    event_count_before = len(db.events)

    with pytest.raises(ValueError, match="fingerprint"):
        repo.prepare_execution(
            ExecutionAttempt(task_id=tid, status=AttemptStatus.QUEUED),
            expected_version=task.version,
            required_analysis_fingerprint="not-a-sha256",
            required_request_fingerprint="0" * 64,
        )

    unchanged = repo.get_task(tid)
    assert unchanged.status == TaskStatus.PLANNING
    assert unchanged.version == task.version
    assert set(db.attempts) == attempt_ids_before
    assert len(db.events) == event_count_before


def test_service_cannot_use_in_memory_approval_without_durable_approval_event():
    db = InMemoryDatabase()
    tid, _ = db.seed_ready_task(status=TaskStatus.PLANNING)
    repo = PostgresTaskRepository(db)
    service = OrchestrationService(task_repository=repo)
    task = repo.get_task(tid)
    analysis = TaskAnalysis(analyzer_id="fixture")
    approval = approve_task_analysis(
        task.request, analysis, approved_by="reviewer",
        task_type=None, required_capabilities=(), acceptance_criteria=(),
    )
    plan = build_approved_execution_plan(
        roles=(RoleDefinition("coder"),),
        candidates=(RoutingCandidate("codex", "gpt-5"),),
        approval=approval,
    )
    attempt_ids_before = set(db.attempts)
    event_count_before = len(db.events)

    with pytest.raises(OrchestrationServiceError, match="Execution preparation failed"):
        service.prepare_execution(
            tid, plan, expected_version=task.version,
            approved_analysis=approval, task_analysis=analysis,
        )

    unchanged = repo.get_task(tid)
    assert unchanged.status == TaskStatus.PLANNING
    assert unchanged.version == task.version
    assert set(db.attempts) == attempt_ids_before
    assert len(db.events) == event_count_before



def _authenticated_principal(
    *,
    subject="reviewer",
    authenticated_at=None,
    expires_at=None,
):
    now = datetime.now(timezone.utc)
    return AuthenticatedPrincipal(
        issuer="https://identity.example.test",
        subject=subject,
        provider_id="test-oidc-adapter",
        authenticated_at=authenticated_at or now - timedelta(seconds=5),
        expires_at=expires_at or now + timedelta(minutes=5),
        authentication_method="webauthn",
        assurance_level="aal2",
    )


def _task_analysis_approval_fixture(*, principal, require_authenticated=True):
    db = InMemoryDatabase()
    task_id, _ = db.seed_ready_task(status=TaskStatus.PLANNING)
    provider = SimpleNamespace(resolve_current_principal=lambda: principal)
    repository = PostgresTaskRepository(
        db,
        authenticated_principal_provider=provider,
        require_authenticated_approvals=require_authenticated,
    )
    service = OrchestrationService(
        task_repository=repository,
        require_authenticated_approvals=require_authenticated,
    )
    task = repository.get_task(task_id)
    analysis = TaskAnalysis(analyzer_id="fixture")
    service.record_task_analysis(
        task_id, analysis, expected_version=task.version, actor="fixture",
    )
    current = repository.get_task(task_id)
    approval = approve_task_analysis(
        current.request, analysis, approved_by="reviewer",
        task_type=None, required_capabilities=(), acceptance_criteria=(),
    )
    return db, repository, service, task_id, analysis, approval


def test_authenticated_task_analysis_approval_persists_trusted_identity_provenance():
    principal = _authenticated_principal()
    db, repository, service, task_id, analysis, approval = _task_analysis_approval_fixture(
        principal=principal,
    )
    current = repository.get_task(task_id)

    event = service.approve_task_analysis(
        task_id, analysis, approval, expected_version=current.version,
    )

    assert event.actor == "reviewer"
    provenance = event.payload["authenticated_principal"]
    assert provenance["issuer"] == principal.issuer
    assert provenance["subject"] == principal.subject
    assert provenance["provider_id"] == principal.provider_id
    assert provenance["authentication_method"] == "webauthn"
    assert provenance["assurance_level"] == "aal2"
    assert provenance["authenticated_at"] == principal.authenticated_at.isoformat()
    assert repository.get_task(task_id).status == TaskStatus.PLANNING
    assert not any(item["event_type"].startswith("authorization.") for item in db.events)


def test_authenticated_task_analysis_approval_rejects_reviewer_spoofing_without_mutation():
    principal = _authenticated_principal(subject="different-user")
    db, repository, service, task_id, analysis, approval = _task_analysis_approval_fixture(
        principal=principal,
    )
    current = repository.get_task(task_id)
    event_count = len(db.events)

    with pytest.raises(OrchestrationServiceError, match="RepositoryError"):
        service.approve_task_analysis(
            task_id, analysis, approval, expected_version=current.version,
        )

    unchanged = repository.get_task(task_id)
    assert unchanged.version == current.version
    assert unchanged.status == current.status
    assert len(db.events) == event_count
    assert not any(item["event_type"] == "task_analysis.approved" for item in db.events)


@pytest.mark.parametrize(
    ("authenticated_at", "expires_at", "message"),
    [
        (
            datetime.now(timezone.utc) - timedelta(minutes=10),
            datetime.now(timezone.utc) + timedelta(minutes=5),
            "too old",
        ),
        (
            datetime.now(timezone.utc) - timedelta(seconds=5),
            datetime.now(timezone.utc) - timedelta(seconds=1),
            "expired",
        ),
    ],
)
def test_authenticated_task_analysis_approval_rejects_stale_or_expired_principal(
    authenticated_at, expires_at, message,
):
    principal = _authenticated_principal(
        authenticated_at=authenticated_at,
        expires_at=expires_at,
    )
    db, repository, service, task_id, analysis, approval = _task_analysis_approval_fixture(
        principal=principal,
    )
    current = repository.get_task(task_id)
    event_count = len(db.events)

    with pytest.raises(OrchestrationServiceError, match="RepositoryError"):
        service.approve_task_analysis(
            task_id, analysis, approval, expected_version=current.version,
        )

    assert repository.get_task(task_id).version == current.version
    assert len(db.events) == event_count


def test_authenticated_task_analysis_approval_fails_closed_when_provider_errors():
    db = InMemoryDatabase()
    task_id, _ = db.seed_ready_task(status=TaskStatus.PLANNING)
    provider = SimpleNamespace(
        resolve_current_principal=lambda: (_ for _ in ()).throw(RuntimeError("private detail")),
    )
    repository = PostgresTaskRepository(
        db,
        authenticated_principal_provider=provider,
        require_authenticated_approvals=True,
    )
    service = OrchestrationService(
        task_repository=repository,
        require_authenticated_approvals=True,
    )
    task = repository.get_task(task_id)
    analysis = TaskAnalysis(analyzer_id="fixture")
    service.record_task_analysis(
        task_id, analysis, expected_version=task.version, actor="fixture",
    )
    current = repository.get_task(task_id)
    approval = approve_task_analysis(
        current.request, analysis, approved_by="reviewer",
        task_type=None, required_capabilities=(), acceptance_criteria=(),
    )
    event_count = len(db.events)

    with pytest.raises(OrchestrationServiceError, match="RepositoryError"):
        service.approve_task_analysis(
            task_id, analysis, approval, expected_version=current.version,
        )

    assert repository.get_task(task_id).version == current.version
    assert len(db.events) == event_count


def test_authenticated_approval_mode_requires_a_repository_trust_anchor():
    db = InMemoryDatabase()
    with pytest.raises(ValueError, match="trusted authenticated-principal provider"):
        PostgresTaskRepository(db, require_authenticated_approvals=True)

    with pytest.raises(ValueError, match="repository must independently enforce"):
        OrchestrationService(
            task_repository=PostgresTaskRepository(db),
            require_authenticated_approvals=True,
        )


def test_repository_authenticated_approval_cannot_accept_caller_supplied_principal():
    principal = _authenticated_principal()
    db, repository, service, task_id, analysis, approval = _task_analysis_approval_fixture(
        principal=principal,
    )
    current = repository.get_task(task_id)
    with pytest.raises(TypeError):
        repository.approve_task_analysis(
            task_id, analysis, approval,
            expected_version=current.version,
            authenticated_principal=_authenticated_principal(subject="attacker"),
        )
    assert repository.get_task(task_id).version == current.version
    assert not any(event["event_type"] == "task_analysis.approved" for event in db.events)


def test_repository_authenticated_approval_rejects_forged_subject_without_mutation():
    principal = _authenticated_principal(subject="attacker")
    db, repository, service, task_id, analysis, approval = _task_analysis_approval_fixture(
        principal=principal,
    )
    current = repository.get_task(task_id)
    event_count = len(db.events)
    with pytest.raises(RepositoryError, match="does not match"):
        repository.approve_task_analysis(
            task_id, analysis, approval, expected_version=current.version,
        )
    assert repository.get_task(task_id).version == current.version
    assert len(db.events) == event_count


def _authorization_decision_fixture(*, principal):
    db = InMemoryDatabase()
    task_id, _ = db.seed_ready_task(
        authorization_requirements=("req-1",),
        status=TaskStatus.WAITING_FOR_APPROVAL,
    )
    provider = SimpleNamespace(resolve_current_principal=lambda: principal)
    repository = PostgresTaskRepository(
        db,
        authenticated_principal_provider=provider,
        require_authenticated_approvals=True,
    )
    task = repository.get_task(task_id)
    fingerprint = compute_policy_context_fingerprint(
        requirements=("req-1",),
    )
    db.events.append({
        "id": str(uuid4()),
        "task_id": task_id,
        "sequence": max(event["sequence"] for event in db.events if event["task_id"] == task_id) + 1,
        "event_type": "authorization.approval_requested",
        "actor": "orchestrator",
        "from_status": TaskStatus.READY.value,
        "to_status": TaskStatus.WAITING_FOR_APPROVAL.value,
        "payload": {
            "outcome": AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL.value,
            "requirements": ["req-1"],
            "approval_required_requirements": ["req-1"],
            "policy_context_fingerprint": fingerprint,
            "policy_reference": "policy:test-v1",
            "task_version": task.version - 1,
        },
        "occurred_at": datetime.now(timezone.utc),
    })
    return db, repository, task_id, task, fingerprint


@pytest.mark.parametrize("decision_kind", ("approve", "reject", "revoke"))
def test_authenticated_authorization_decisions_persist_trusted_identity_provenance(
    decision_kind,
):
    principal = _authenticated_principal()
    db, repository, task_id, task, fingerprint = _authorization_decision_fixture(
        principal=principal,
    )

    if decision_kind == "approve":
        evidence = ApprovalEvidence(
            approver_id="reviewer",
            decided_at=datetime.now(timezone.utc),
            requirements_covered=("req-1",),
            policy_reference="ticket-authorization",
            policy_context_fingerprint=fingerprint,
        )
        result = repository.approve_task(
            task_id, expected_version=task.version, evidence=evidence,
        )
        expected_event = "authorization.approved"
        expected_status = TaskStatus.READY
    elif decision_kind == "reject":
        evidence = RejectionEvidence(
            approver_id="reviewer",
            decided_at=datetime.now(timezone.utc),
            requirements_rejected=("req-1",),
            policy_reference="ticket-authorization",
            policy_context_fingerprint=fingerprint,
        )
        result = repository.reject_task(
            task_id, expected_version=task.version, evidence=evidence,
        )
        expected_event = "authorization.rejected"
        expected_status = TaskStatus.CANCELLED
    else:
        result = repository.revoke_authorization(
            task_id, expected_version=task.version,
            actor="reviewer", reason="Security review",
            policy_reference="ticket-revoke",
        )
        expected_event = "authorization.revoked"
        expected_status = task.status

    event = next(item for item in reversed(db.events) if item["event_type"] == expected_event)
    provenance = event["payload"]["authenticated_principal"]
    assert result.status == expected_status
    assert event["actor"] == "reviewer"
    assert provenance["issuer"] == principal.issuer
    assert provenance["subject"] == principal.subject
    assert provenance["provider_id"] == principal.provider_id
    assert provenance["authentication_method"] == principal.authentication_method
    assert provenance["assurance_level"] == principal.assurance_level


@pytest.mark.parametrize("decision_kind", ("approve", "reject", "revoke"))
def test_authenticated_authorization_decisions_reject_spoofed_subject_without_mutation(
    decision_kind,
):
    principal = _authenticated_principal(subject="different-user")
    db, repository, task_id, task, fingerprint = _authorization_decision_fixture(
        principal=principal,
    )
    event_count = len(db.events)

    if decision_kind == "approve":
        evidence = ApprovalEvidence(
            approver_id="reviewer",
            decided_at=datetime.now(timezone.utc),
            requirements_covered=("req-1",),
            policy_reference="ticket-authorization",
            policy_context_fingerprint=fingerprint,
        )
        operation = lambda: repository.approve_task(
            task_id, expected_version=task.version, evidence=evidence,
        )
    elif decision_kind == "reject":
        evidence = RejectionEvidence(
            approver_id="reviewer",
            decided_at=datetime.now(timezone.utc),
            requirements_rejected=("req-1",),
            policy_reference="ticket-authorization",
            policy_context_fingerprint=fingerprint,
        )
        operation = lambda: repository.reject_task(
            task_id, expected_version=task.version, evidence=evidence,
        )
    else:
        operation = lambda: repository.revoke_authorization(
            task_id, expected_version=task.version,
            actor="reviewer", reason="Security review",
            policy_reference="ticket-revoke",
        )

    with pytest.raises(RepositoryError, match="does not match"):
        operation()

    unchanged = repository.get_task(task_id)
    assert unchanged.status == TaskStatus.WAITING_FOR_APPROVAL
    assert unchanged.version == task.version
    assert len(db.events) == event_count
    assert not any(
        item["event_type"] in {"authorization.approved", "authorization.rejected", "authorization.revoked"}
        for item in db.events
    )


class DeterministicHarnessAdapter:
    """In-process adapter exercising the real execution coordinator boundary."""

    identifier = "codex"

    def __init__(self):
        self.started = []

    def start(self, request):
        self.started.append(request)
        return HarnessExecution(
            execution_id=f"deterministic-{request.attempt_id}",
            harness_id=self.identifier,
            task_id=request.task_id,
            attempt_id=request.attempt_id,
            status="running",
        )

    def poll(self, execution_id):
        return SimpleNamespace(status="running")

    def cancel(self, execution_id):
        return None


def test_worker_service_dispatches_through_real_execution_coordinator():
    db = InMemoryDatabase()
    task_id, attempt_id = db.seed_ready_task(
        authorization_requirements=("project.read", "code.modify"),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="integration-policy-v1",
        worker_id="worker-integration",
        identity_id="test-deployment",
        role="test-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    app, repo, _, _, _ = make_runtime(db, evaluator=policy)
    adapter = DeterministicHarnessAdapter()
    app.harness_execution_coordinator = HarnessExecutionCoordinator(
        repository=repo,
        registry=SimpleNamespace(get_adapter=lambda harness_id: adapter),
    )
    try:
        worker = app.create_harness_worker(
            request_factory=make_request_factory(),
            worker_id="worker-integration",
            policy_context_provider=policy.policy_context,
        )
        service = WorkerService(worker, max_active_executions=1)
        started = service.start()
        assert started["ready"] is True
        assert started["dispatched"] == 0

        result = service.run_once()

        assert result["dispatched"] == 1
        assert result["active_execution_count"] == 1
        assert len(adapter.started) == 1
        assert adapter.started[0].task_id == task_id
        assert adapter.started[0].attempt_id == attempt_id
        assert repo.get_task(task_id).status == TaskStatus.EXECUTING
        attempt = next(
            item for item in repo.get_attempts(task_id)
            if str(item.id) == attempt_id
        )
        assert attempt.status == AttemptStatus.RUNNING
        assert attempt.harness_id == "codex"
        assert attempt.metadata["dispatch_state"] == "started"
        assert attempt.metadata["harness_execution_id"] == (
            f"deterministic-{attempt_id}"
        )
        assert task_id in db.leases
        events = repo.list_events(task_id)
        claim = next(
            event for event in events
            if event.event_type == "worker.task_claimed"
        )
        assert claim.payload["authorization_outcome"] == "satisfied"
        assert claim.payload["policy_reference"] == "integration-policy-v1"
        assert not any(
            event.event_type == "authorization.approval_requested"
            for event in events
        )
    finally:
        app.close()


def test_worker_service_requires_durable_approval_before_adapter_handoff():
    db = InMemoryDatabase()
    task_id, _ = db.seed_ready_task(
        authorization_requirements=("external.publish",),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="integration-policy-v1",
        worker_id="worker-integration",
        identity_id="test-deployment",
        role="test-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    app, repo, _, orchestration, _ = make_runtime(db, evaluator=policy)
    adapter = DeterministicHarnessAdapter()
    app.harness_execution_coordinator = HarnessExecutionCoordinator(
        repository=repo,
        registry=SimpleNamespace(get_adapter=lambda harness_id: adapter),
    )
    try:
        worker = app.create_harness_worker(
            request_factory=make_request_factory(),
            worker_id="worker-integration",
            policy_context_provider=policy.policy_context,
        )
        service = WorkerService(worker, max_active_executions=1)
        service.start()

        pending = service.run_once()
        assert pending["dispatched"] == 0
        assert pending["active_execution_count"] == 0
        assert adapter.started == []
        assert task_id not in db.leases
        task = repo.get_task(task_id)
        assert task.status == TaskStatus.WAITING_FOR_APPROVAL

        request_event = next(
            event for event in reversed(repo.list_events(task_id))
            if event.event_type == "authorization.approval_requested"
        )
        approved = orchestration.approve_task(
            task_id,
            expected_version=task.version,
            approver_id="integration-reviewer",
            requirements_covered=("external.publish",),
            policy_reference=request_event.payload["policy_reference"],
            policy_context_fingerprint=request_event.payload[
                "policy_context_fingerprint"
            ],
            reason="Deterministic integration approval",
        )
        assert approved.status == TaskStatus.READY
        assert adapter.started == []
        assert task_id not in db.leases

        dispatched = service.run_once()
        assert dispatched["dispatched"] == 1
        assert len(adapter.started) == 1
        assert repo.get_task(task_id).status == TaskStatus.EXECUTING
        events = repo.list_events(task_id)
        claim = next(
            event for event in events
            if event.event_type == "worker.task_claimed"
        )
        assert claim.payload["authorization_outcome"] == (
            "requires_human_approval"
        )
        assert claim.payload["policy_reference"] == "integration-policy-v1"
    finally:
        app.close()
