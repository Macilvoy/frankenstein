"""Frankenstein command-line interface.

The CLI is a thin control surface over shared application services. It does
not implement task lifecycle, planning, or execution independently.
"""

from __future__ import annotations

import argparse
from datetime import datetime
from dataclasses import asdict, replace
import json
import math
import os
import shlex
import sys
from uuid import uuid4
from collections.abc import Sequence
from pathlib import Path

from core.application import ApplicationRuntime, create_application
from core.projects.location_registry import (
    ProjectLocationRegistry,
    ProjectLocationRegistryError,
)
from core.environment import EnvironmentManager
from core.orchestrator.models import TaskRequest, TaskStatus
from core.orchestrator.planning import RoutingCandidate, RoutingPolicy, assign_role, select_route
from core.orchestrator.capability_routing import build_routing_candidates
from core.orchestrator.planning_config import load_planning_configuration
from core.orchestrator.task_analysis import (
    ApprovedTaskAnalysis, ExplicitTaskAnalyzer, TaskAnalysis, TaskEvidence,
)
from core.policies.authorization import validate_approver_identity
from integrations.worker_host import WorkerHost, WorkerHostResult
from core.policies.task_authorization import JsonTaskAuthorizationPolicy


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="frank",
        description="Frankenstein local-first AI orchestration platform.",
    )
    commands = parser.add_subparsers(dest="command")

    commands.add_parser("status", help="Show managed service status.")
    commands.add_parser("doctor", help="Inspect managed services and runtime health.")

    control = commands.add_parser("control", help="Operate the shared Control API and local interfaces.")
    control_actions = control.add_subparsers(dest="control_action", required=True)
    serve = control_actions.add_parser(
        "serve", help="Start the authenticated loopback HTTP API and local dashboard.",
    )
    serve.add_argument("--port", type=int, default=8765, help="Loopback TCP port (default: 8765).")
    operations = control_actions.add_parser(
        "operations", help="Inspect, reconnect, cancel, or reconcile durable operations.",
    ).add_subparsers(dest="operation_action", required=True)
    operations_list = operations.add_parser("list", help="List recent durable operations.")
    operations_list.add_argument("--state", choices=("queued", "running", "succeeded", "failed", "cancelled"))
    operations_list.add_argument("--limit", type=int, default=100)
    operations_get = operations.add_parser("get", help="Inspect one durable operation.")
    operations_get.add_argument("operation_id")
    for action in ("events", "reconnect"):
        action_parser = operations.add_parser(action, help=f"{action.title()} one operation's event history.")
        action_parser.add_argument("operation_id")
        action_parser.add_argument("--after-sequence", type=int, default=0)
        action_parser.add_argument("--limit", type=int, default=100)
    for action in ("cancel", "reconcile"):
        help_text = (
            "Cancel a queued operation."
            if action == "cancel"
            else "Reconcile a running operation from authoritative evidence."
        )
        action_parser = operations.add_parser(action, help=help_text)
        action_parser.add_argument("operation_id")
        action_parser.add_argument(
            "--confirm", action="store_true", required=True,
            help="Explicitly authorize this state-changing local operation.",
        )

    evaluation = commands.add_parser(
        "evaluation", help="Manage durable workflow evaluation experiments.",
    ).add_subparsers(dest="evaluation_group", required=True)
    experiments = evaluation.add_parser(
        "experiments", help="Create and inspect persisted evaluation experiments.",
    ).add_subparsers(dest="evaluation_action", required=True)
    fixture_commands = evaluation.add_parser(
        "fixtures", help="Inspect local executable evaluation fixtures.",
    ).add_subparsers(dest="fixture_action", required=True)
    fixture_fingerprints = fixture_commands.add_parser(
        "fingerprints", help="Compute fixture fingerprints for experiment pinning.",
    )
    fixture_fingerprints.add_argument("--directory", type=Path, required=True)
    route_commands = evaluation.add_parser(
        "routes", help="Inspect and fingerprint explicit native evaluation routes.",
    ).add_subparsers(dest="route_action", required=True)
    route_fingerprints = route_commands.add_parser(
        "fingerprints", help="Compute route fingerprints for experiment variant pinning.",
    )
    route_fingerprints.add_argument("--routes", type=Path, required=True)
    experiments.add_parser("list", help="List persisted evaluation experiments.").add_argument(
        "--limit", type=int, default=100,
    )
    create_experiment = experiments.add_parser("create", help="Persist an experiment from a JSON definition.")
    create_experiment.add_argument("definition", type=Path)
    run_experiment = experiments.add_parser(
        "run", help="Run pinned local fixtures through explicitly selected Hermes/OMP adapters.",
    )
    run_experiment.add_argument("experiment_id")
    run_experiment.add_argument("--fixtures", type=Path, required=True)
    run_experiment.add_argument("--routes", type=Path, required=True,
                                help="JSON mapping each experiment variant to harness_id, model_id, and optional execution_mode.")
    run_experiment.add_argument("--runs-per-workload", type=int, default=1)
    run_experiment.add_argument("--poll-interval", type=float, default=1.0)
    run_experiment.add_argument("--timeout", type=float, default=1800.0)
    get_experiment = experiments.add_parser("get", help="Show one experiment definition.")
    get_experiment.add_argument("experiment_id")
    samples = experiments.add_parser("samples", help="List persisted task metric samples.")
    samples.add_argument("experiment_id")
    samples.add_argument("--variant")
    samples.add_argument("--limit", type=int, default=1000)
    reviews = experiments.add_parser("reviews", help="List append-only human quality reviews.")
    reviews.add_argument("experiment_id")
    reviews.add_argument("--run-id")
    reviews.add_argument("--limit", type=int, default=1000)
    review = experiments.add_parser("review", help="Record a human quality review against a completed Frankenstein sample.")
    review.add_argument("experiment_id")
    review.add_argument("run_id")
    review.add_argument("--criteria-file", type=Path, required=True)
    review.add_argument("--confirm", action="store_true", required=True)
    compare = experiments.add_parser("compare", help="Compare persisted baseline and comparison samples.")
    compare.add_argument("experiment_id")
    compare.add_argument("--variant", dest="comparison_variant")
    compare.add_argument("--quality-source", choices=("deterministic", "latest-human"), default="deterministic")
    feedback = experiments.add_parser(
        "feedback", help="Build an evidence-gated routing profile recommendation without activating it.",
    )
    feedback.add_argument("experiment_id")
    feedback.add_argument("--variant", required=True)
    feedback.add_argument("--routes", type=Path, required=True)
    feedback.add_argument("--quality-source", choices=("deterministic", "latest-human"), default="latest-human")
    feedback.add_argument("--minimum-samples", type=int, default=5)
    feedback.add_argument("--write-profile", type=Path,
                          help="Write an eligible candidate profile to a new JSON file for explicit promotion.")

    evaluate = experiments.add_parser("evaluate", help="Apply conservative paired regression and improvement gates.")
    evaluate.add_argument("experiment_id")
    evaluate.add_argument("--variant", dest="comparison_variant")
    evaluate.add_argument("--quality-source", choices=("deterministic", "latest-human"), default="deterministic")

    experiments.add_parser("runs", help="Inspect durable evaluation run reservations and terminal states.").add_argument(
        "experiment_id",
    )
    native_attempt = experiments.add_parser(
        "native-attempt", help="Inspect persisted native execution identity for one evaluation run.",
    )
    native_attempt.add_argument("experiment_id")
    native_attempt.add_argument("run_id")
    reconcile_run = experiments.add_parser(
        "reconcile-run", help="Close an abandoned run after confirming its native process is no longer active.",
    )
    reconcile_run.add_argument("experiment_id")
    reconcile_run.add_argument("run_id")
    reconcile_run.add_argument(
        "--confirm", action="store_true", required=True,
        help="Confirm that the native harness execution is no longer running.",
    )
    uncertainty = experiments.add_parser("uncertainty", help="Report deterministic paired-bootstrap uncertainty intervals.")
    uncertainty.add_argument("experiment_id")
    uncertainty.add_argument("--variant", dest="comparison_variant")
    uncertainty.add_argument("--iterations", type=int, default=5000)
    uncertainty.add_argument("--quality-source", choices=("deterministic", "latest-human"), default="deterministic")
    promote = experiments.add_parser("promote", help="Record an evidence-gated promotion; optionally activate a pinned routing profile.")
    promote.add_argument("experiment_id")
    promote.add_argument("--decision-id", required=True)
    promote.add_argument("--variant", required=True)
    promote.add_argument("--previous-fingerprint")
    promote.add_argument("--activate-routing", action="store_true",
                         help="Activate the supplied evidence-backed profile for opt-in task preparation.")
    promote.add_argument("--profile-file", type=Path,
                         help="Candidate profile JSON emitted by the feedback command.")
    promote.add_argument("--confirm", action="store_true", required=True, help="Confirm this promotion or activation action.")
    rollback = experiments.add_parser("rollback", help="Record rollback of an active evaluation promotion.")
    rollback.add_argument("experiment_id")
    rollback.add_argument("promotion_id")
    rollback.add_argument("--reason", required=True)
    rollback.add_argument("--confirm", action="store_true", required=True, help="Confirm this rollback audit action.")

    environment_commands = commands.add_parser(
        "environment", help="Inspect and prepare managed runtime dependencies."
    ).add_subparsers(dest="environment_action", required=True)
    environment_commands.add_parser("inspect", help="Show dependency, integration, and service state.")
    environment_plan = environment_commands.add_parser("plan", help="Preview integration installation without changes.")
    environment_plan.add_argument("integrations", nargs="*", help="Optional integration identifiers.")
    environment_install = environment_commands.add_parser("install", help="Install declared integration dependencies.")
    environment_install.add_argument("integrations", nargs="*", help="Optional integration identifiers.")
    environment_install.add_argument("--offline", action="store_true", help="Do not access package indexes.")
    environment_install.add_argument("--wheelhouse", type=Path, help="Use this local wheelhouse.")

    services = commands.add_parser("services", help="Inspect or operate managed services.")
    service_actions = services.add_subparsers(dest="service_action")
    service_actions.add_parser("list", help="List registered managed services.")
    for action in ("start", "stop"):
        action_parser = service_actions.add_parser(action, help=f"{action.title()} a managed service.")
        action_parser.add_argument("identifier", help="Registered service identifier.")
    recover_service = service_actions.add_parser("recover", help="Retry transient service startup failures safely.")
    recover_service.add_argument("identifier", help="Registered service identifier.")
    recover_service.add_argument("--attempts", type=int, choices=(1, 2, 3), default=2)

    projects = commands.add_parser("project", help="Create and manage registered projects and checkouts.")
    project_actions = projects.add_subparsers(dest="project_action", required=True)
    project_create = project_actions.add_parser(
        "create", help="Create project metadata and register its checkout atomically."
    )
    project_create.add_argument("path", type=Path, help="Existing or new checkout directory.")
    project_create.add_argument("--id", dest="project_id", required=True, help="Stable lowercase project ID.")
    project_create.add_argument("--name", help="Display name (defaults to the project ID).")
    project_create.add_argument(
        "--type", dest="project_type",
        choices=("generic", "python", "python-ai", "web", "uefn-verse", "game-dev"),
        default="generic",
    )
    project_create.add_argument("--description")
    project_create.add_argument(
        "--harness", choices=("codex", "hermes", "omp", "direct"), default="direct",
        help="Initial executor harness (default: direct).",
    )
    project_register = project_actions.add_parser(
        "register", help="Register an existing checkout with a valid .frankenstein/project.yaml."
    )
    project_register.add_argument("path", type=Path)
    project_register.add_argument(
        "--inactive", action="store_true",
        help="Register without changing the project's active checkout.",
    )
    project_actions.add_parser("list", help="List registered projects and checkout locations.")

    workers = commands.add_parser("worker", help="Run an independent task worker.")
    worker_actions = workers.add_subparsers(dest="worker_action", required=True)
    worker_provision_supervisor = worker_actions.add_parser(
        "provision-supervisor",
        help="Create a fresh protected per-user Windows detached-supervisor deployment.",
    )
    worker_provision_supervisor.add_argument(
        "--root-id", required=True,
        help="Stable deployment identifier for the newly provisioned execution root.",
    )
    worker_run = worker_actions.add_parser(
        "run", help="Run a foreground worker until it is stopped."
    )
    worker_status = worker_actions.add_parser(
        "status", help="Show concise worker lifecycle and recovery diagnostics."
    )
    worker_status.add_argument("--worker-id", required=True)
    worker_status.add_argument("--json", action="store_true", help="Emit a stable JSON diagnostic record.")
    worker_diagnose = worker_actions.add_parser(
        "diagnose", help="Explain worker health and safe next steps without changing worker state."
    )
    worker_diagnose.add_argument("--worker-id", required=True)
    worker_diagnose.add_argument("--json", action="store_true", help="Emit a stable JSON diagnostic record.")
    worker_stop = worker_actions.add_parser(
        "stop", help="Request graceful shutdown of a running worker."
    )
    worker_stop.add_argument("--worker-id", required=True)
    worker_stop.add_argument(
        "--wait", action="store_true",
        help="Wait for the worker process to publish a clean stopped state (never force-kills it).",
    )
    worker_stop.add_argument(
        "--timeout", type=float, default=60.0,
        help="Maximum seconds to wait for graceful shutdown (default: 60).",
    )
    worker_stop.add_argument(
        "--poll-interval", type=float, default=0.5,
        help="Status polling interval while --wait is active (default: 0.5).",
    )
    worker_install = worker_actions.add_parser(
        "install", help="Register same-user Windows logon startup and restart behavior."
    )
    worker_install.add_argument("--worker-id", required=True)
    worker_install.add_argument(
        "--authorization-policy", type=Path,
        default=Path(__file__).resolve().parents[1] / "config" / "task-authorization-policy.json",
    )
    def add_supervisor_deployment_arguments(target):
        target.add_argument("--supervisor-deployment-config", type=Path)
        target.add_argument("--supervisor-root-id")
        target.add_argument("--supervisor-trusted-directory-volume-serial", type=int)
        target.add_argument("--supervisor-trusted-directory-file-index", type=int)
        target.add_argument("--supervisor-trusted-directory-dacl-sddl")
        target.add_argument("--supervisor-trusted-file-dacl-sddl")

    add_supervisor_deployment_arguments(worker_install)
    worker_start = worker_actions.add_parser(
        "start", help="Start the installed Windows scheduled worker now."
    )
    worker_start.add_argument("--worker-id", required=True)
    worker_start.add_argument(
        "--wait", action="store_true",
        help="Wait until the worker publishes a fresh ready status (never terminates it).",
    )
    worker_start.add_argument(
        "--timeout", type=float, default=60.0,
        help="Maximum seconds to wait for readiness (default: 60).",
    )
    worker_start.add_argument(
        "--poll-interval", type=float, default=0.5,
        help="Status polling interval while --wait is active (default: 0.5).",
    )
    worker_status_task = worker_actions.add_parser(
        "scheduled-status", help="Show Windows Task Scheduler state for an installed worker."
    )
    worker_status_task.add_argument("--worker-id", required=True)
    worker_uninstall = worker_actions.add_parser(
        "uninstall", help="Remove an installed Windows scheduled worker after it has stopped."
    )
    worker_uninstall.add_argument("--worker-id", required=True)
    worker_run.add_argument(
        "--worker-id", required=True,
        help="Stable worker identity used for leases and recovery.",
    )
    worker_run.add_argument("--poll-interval", type=float, default=1.0)
    worker_run.add_argument("--max-active-executions", type=int, default=1)
    worker_run.add_argument("--max-recoveries-per-cycle", type=int, default=2)
    worker_run.add_argument("--max-consecutive-failures", type=int, default=5)
    worker_run.add_argument("--maximum-backoff", type=float, default=30.0)
    run_mode = worker_run.add_mutually_exclusive_group()
    run_mode.add_argument(
        "--idle-timeout", type=float, default=10.0,
        help="Exit after this many idle seconds once no execution is active (default: 10).",
    )
    run_mode.add_argument(
        "--persistent", action="store_true",
        help="Keep the worker running until explicitly stopped.",
    )
    worker_run.add_argument(
        "--shutdown-timeout", type=float, default=60.0,
        help="Seconds before reporting overdue graceful shutdown; does not kill active executions.",
    )
    worker_run.add_argument(
        "--authorization-policy",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "config" / "task-authorization-policy.json",
        help="Deployment-owned task authorization policy JSON file.",
    )
    add_supervisor_deployment_arguments(worker_run)

    tasks = commands.add_parser("task", help="Create or inspect orchestration tasks.")
    task_actions = tasks.add_subparsers(dest="task_action", required=True)
    submit = task_actions.add_parser("submit", help="Persist a new task request.")
    submit.add_argument("request", nargs="+", help="Task instruction.")
    submit.add_argument("--project", dest="project_id", help="Registered project identifier.")
    submit.add_argument("--checkout", dest="checkout_id", help="Registered checkout location UUID.")
    submit.add_argument("--outcome", default="", help="Intended outcome.")
    submit.add_argument("--requirement", action="append", default=[], help="Explicit requirement (repeatable).")
    submit.add_argument("--criterion", action="append", default=[], help="Acceptance criterion (repeatable).")
    submit.add_argument("--constraint", action="append", default=[], help="User constraint (repeatable).")
    submit.add_argument(
        "--authorization-requirement", action="append", default=[],
        help="Opaque policy requirement identifier (repeatable).",
    )
    show = task_actions.add_parser("show", help="Show a persisted task.")
    show.add_argument("task_id", help="Task identifier.")
    task_actions.add_parser("ready", help="Inspect the next task eligible for worker dispatch.")
    task_actions.add_parser("targets", help="Discover verified harness/model targets.")
    prepare = task_actions.add_parser(
        "prepare", help="Analyze, explicitly approve, plan and queue a task (never dispatch)."
    )
    prepare.add_argument("task_id", help="Created task identifier.")
    prepare.add_argument("--approved-by", required=True, help="Human reviewer identity.")
    prepare.add_argument("--task-type", help="Reviewer-approved task type.")
    prepare.add_argument(
        "--require-capability", action="append", default=[],
        help="Reviewer-approved capability requirement (repeatable).",
    )
    prepare.add_argument(
        "--acceptance-criteria", action="append", default=[],
        help="Reviewer-approved acceptance criterion (repeatable).",
    )
    prepare.add_argument(
        "--config", dest="planning_config",
        help="Planning configuration JSON (defaults to config/orchestration-planning.json).",
    )
    prepare.add_argument(
        "--use-promoted-routes", action="store_true",
        help="Include explicitly activated evaluation promotion profiles in routing selection.",
    )
    cancel = task_actions.add_parser("cancel", help="Cancel a task that must not be dispatched.")
    cancel.add_argument("task_id", help="Task identifier.")
    cancel.add_argument("--cancelled-by", required=True, help="Human operator identity.")
    cancel.add_argument("--reason", required=True, help="Audited cancellation reason.")
    progress = task_actions.add_parser(
        "progress", help="Show persisted task and execution-attempt progress."
    )
    progress.add_argument("task_id", help="Task identifier.")
    progress.add_argument("--event-limit", type=int, default=20)
    task_actions.add_parser(
        "result", help="Show the safe, persisted outcome summary for a task."
    ).add_argument("task_id", help="Task identifier.")
    events = task_actions.add_parser("events", help="Show append-only task event history.")
    events.add_argument("task_id", help="Task identifier.")
    events.add_argument("--after-sequence", type=int, default=0)
    events.add_argument("--limit", type=int, default=100)
    artifacts = task_actions.add_parser(
        "artifacts", help="List verified artifact metadata for a terminal attempt."
    )
    artifacts.add_argument("task_id", help="Task identifier.")
    artifacts.add_argument("attempt_id", help="Execution attempt identifier.")
    artifact = task_actions.add_parser(
        "artifact", help="Export one verified artifact to an explicit new file."
    )
    artifact.add_argument("task_id", help="Task identifier.")
    artifact.add_argument("attempt_id", help="Execution attempt identifier.")
    artifact.add_argument("artifact_id", help="Opaque artifact identifier.")
    artifact.add_argument("--output", required=True, type=Path, help="New destination file path; existing files are never overwritten.")

    authorization = task_actions.add_parser(
        "authorize", help="Approve, reject, or revoke execution authorization."
    )
    authorization_actions = authorization.add_subparsers(
        dest="authorization_action", required=True
    )
    approve = authorization_actions.add_parser(
        "approve", help="Approve a pending execution-authorization request."
    )
    approve.add_argument("task_id")
    approve.add_argument("--approved-by", required=True, help="Human approver identity.")
    approve.add_argument("--reason", default="")
    reject = authorization_actions.add_parser(
        "reject", help="Reject a pending execution-authorization request."
    )
    reject.add_argument("task_id")
    reject.add_argument("--rejected-by", required=True, help="Human reviewer identity.")
    reject.add_argument("--reason", required=True)
    revoke = authorization_actions.add_parser(
        "revoke", help="Revoke existing execution authorization."
    )
    revoke.add_argument("task_id")
    revoke.add_argument("--revoked-by", required=True, help="Human operator identity.")
    revoke.add_argument("--reason", required=True)

    return parser


def _print_services(
    environment: EnvironmentManager,
    application: ApplicationRuntime | None = None,
) -> int:
    services = (
        application.list_managed_services()
        if application is not None
        else environment.services.list_services()
    )
    if not services:
        print("No managed services are registered.")
        return 0

    for spec in services:
        inspection = (
            application.inspect_managed_service(spec.identifier)
            if application is not None
            else environment.services.inspect(spec.identifier)
        )
        health = (
            "healthy" if inspection.healthy is True
            else "unhealthy" if inspection.healthy is False
            else "not checked"
        )
        print(
            f"{spec.identifier}: {inspection.state} "
            f"[{inspection.ownership}; {health}]"
        )
        if inspection.diagnostic:
            print(f"  {inspection.diagnostic}")
    return 0


def _print_task(task) -> None:
    status = getattr(task.status, "value", task.status)
    print(f"Task: {task.id}")
    print(f"Status: {status}")
    print(f"Version: {task.version}")
    print(f"Created: {task.created_at.isoformat()}")
    print(f"Request: {task.request.request}")


def _write_artifact_export(destination: Path, content: bytes) -> Path:
    """Create an explicit artifact destination without following links or overwriting."""
    destination = Path(destination)
    if not isinstance(content, bytes):
        raise ValueError("Artifact export requires verified byte content.")
    parent = destination.parent
    try:
        resolved_parent = parent.resolve(strict=True)
        absolute_parent = Path(os.path.abspath(parent))
        if os.path.normcase(str(absolute_parent)) != os.path.normcase(str(resolved_parent)):
            raise ValueError("Artifact export refuses a symlinked or redirected parent directory.")
        if not resolved_parent.is_dir():
            raise ValueError("Artifact export parent must be an existing directory.")
        if destination.exists() or destination.is_symlink():
            raise ValueError("Artifact export destination already exists.")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        descriptor = os.open(str(destination), flags, 0o600)
    except FileExistsError:
        raise ValueError("Artifact export destination already exists.") from None
    except ValueError:
        raise
    except OSError:
        raise ValueError("Artifact export destination is unavailable or unsafe.") from None

    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError:
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        raise ValueError("Artifact export could not be completed.") from None
    return destination




def _evaluation_experiment_from_file(path: Path):
    from core.evaluation import EvaluationExperiment

    def reject_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key.")
            result[key] = value
        return result

    try:
        payload = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=reject_duplicate_keys,
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("The evaluation experiment definition could not be read as valid JSON.") from None
    if not isinstance(payload, dict):
        raise ValueError("The evaluation experiment definition must be a JSON object.")
    tuple_fields = {
        "comparison_variants", "control_conditions", "metric_names",
        "success_criteria", "regression_criteria",
    }
    pair_fields = {"variant_fingerprints", "workload_versions", "fixture_fingerprints"}
    allowed = {
        "experiment_id", "objective", "hypothesis", "baseline_variant",
        "comparison_variants", "variant_fingerprints", "fixture_fingerprints", "variable_under_test",
        "control_conditions", "workload_versions", "metric_names",
        "success_criteria", "regression_criteria", "max_runs",
        "rollback_strategy", "created_at", "max_cost_usd", "max_duration_ms",
    }
    if set(payload) - allowed:
        raise ValueError("The evaluation experiment definition contains unsupported fields.")
    try:
        for name in tuple_fields:
            if name in payload:
                if not isinstance(payload[name], list):
                    raise ValueError("Experiment collection fields must be JSON arrays.")
                payload[name] = tuple(payload[name])
        for name in pair_fields:
            if name in payload:
                if not isinstance(payload[name], list) or any(
                    not isinstance(item, list) or len(item) != 2 for item in payload[name]
                ):
                    raise ValueError("Experiment reference fields must be arrays of pairs.")
                payload[name] = tuple(tuple(item) for item in payload[name])
        if isinstance(payload.get("created_at"), str):
            payload["created_at"] = datetime.fromisoformat(payload["created_at"])
        return EvaluationExperiment(**payload)
    except (TypeError, ValueError, KeyError):
        raise ValueError("The evaluation experiment definition failed contract validation.") from None


def _dispatch_evaluation(args: argparse.Namespace, application: ApplicationRuntime) -> int:
    if args.evaluation_group == "fixtures":
        from core.evaluation import (
            get_frankenstein_baseline_workloads,
            load_evaluation_fixtures,
        )
        registry = load_evaluation_fixtures(
            args.directory, get_frankenstein_baseline_workloads(),
        )
        rendered = {
            "workload_versions": registry.workload_versions,
            "fixture_fingerprints": registry.fingerprints,
        }
        print(json.dumps(rendered, indent=2, sort_keys=True))
        return 0
    if args.evaluation_group == "routes":
        from core.evaluation import EvaluationRoute
        if (
            args.routes.is_symlink()
            or (callable(getattr(args.routes, "is_junction", None)) and args.routes.is_junction())
            or not args.routes.is_file()
            or args.routes.stat().st_size > 1024 * 1024
        ):
            raise ValueError("The routes file must be a regular file no larger than 1 MiB.")
        def reject_route_duplicates(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError("Duplicate route JSON keys are not permitted.")
                value[key] = item
            return value
        try:
            payload = json.loads(
                args.routes.read_text(encoding="utf-8"),
                object_pairs_hook=reject_route_duplicates,
            )
            if not isinstance(payload, dict):
                raise ValueError("Routes must be a JSON object.")
            routes = {
                variant: EvaluationRoute(
                    harness_id=item["harness_id"], model_id=item["model_id"],
                    execution_mode=item.get("execution_mode", "local"),
                    estimated_cost_usd_per_run=item.get("estimated_cost_usd_per_run"),
                )
                for variant, item in payload.items()
                if isinstance(item, dict)
                and not (set(item) - {"harness_id", "model_id", "execution_mode", "estimated_cost_usd_per_run"})
                and {"harness_id", "model_id"} <= set(item)
            }
            if len(routes) != len(payload) or not routes:
                raise ValueError("Each route must define harness_id, model_id, and optional execution_mode.")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
            raise ValueError("The routes file is unreadable or invalid.") from None
        rendered = {"variant_fingerprints": {
            variant: route.fingerprint for variant, route in sorted(routes.items())
        }}
        print(json.dumps(rendered, indent=2, sort_keys=True))
        return 0
    if application is None or application.database_runtime is None:
        raise RuntimeError("Evaluation operations require configured PostgreSQL.")
    from core.evaluation import PostgresEvaluationStore

    store = PostgresEvaluationStore(application.database_runtime)
    action = args.evaluation_action
    if action == "create":
        experiment = _evaluation_experiment_from_file(args.definition)
        result = store.create_experiment(experiment)
        rendered = asdict(result)
    elif action == "run":
        from core.evaluation import (
            EvaluationRoute, EvaluationService, LiveHarnessEvaluationExecutor,
            get_frankenstein_baseline_workloads, load_evaluation_fixtures,
        )
        if application.harness_registry is None:
            raise RuntimeError("The application has no configured native harness registry.")
        experiment = store.get_experiment(args.experiment_id)
        workloads_by_key = {
            (item.workload_id, item.dataset_version): item
            for item in get_frankenstein_baseline_workloads()
        }
        try:
            workloads = tuple(workloads_by_key[key] for key in experiment.workload_versions)
        except KeyError:
            raise ValueError("The experiment references a workload version not available in this Frankenstein build.") from None
        if (
            args.routes.is_symlink()
            or (callable(getattr(args.routes, "is_junction", None)) and args.routes.is_junction())
            or not args.routes.is_file()
            or args.routes.stat().st_size > 1024 * 1024
        ):
            raise ValueError("The routes file must be a regular file no larger than 1 MiB.")
        def reject_route_duplicates(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError("Duplicate route JSON keys are not permitted.")
                value[key] = item
            return value
        try:
            route_payload = json.loads(
                args.routes.read_text(encoding="utf-8"),
                object_pairs_hook=reject_route_duplicates,
            )
            if not isinstance(route_payload, dict) or any(
                not isinstance(item, dict) or set(item) - {"harness_id", "model_id", "execution_mode", "estimated_cost_usd_per_run"}
                or not {"harness_id", "model_id"} <= set(item)
                for item in route_payload.values()
            ):
                raise ValueError("Routes must map variant names to harness_id, model_id, and optional execution_mode.")
            routes = {
                variant: EvaluationRoute(
                    harness_id=item["harness_id"], model_id=item["model_id"],
                    execution_mode=item.get("execution_mode", "local"),
                    estimated_cost_usd_per_run=item.get("estimated_cost_usd_per_run"),
                )
                for variant, item in route_payload.items()
            }
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
            raise ValueError("The routes file is unreadable or invalid.") from None
        fixtures = load_evaluation_fixtures(args.fixtures, workloads)
        executor = LiveHarnessEvaluationExecutor(
            fixtures=fixtures, harness_registry=application.harness_registry,
            routes=routes, poll_interval_seconds=args.poll_interval,
            timeout_seconds=args.timeout,
            database_runtime=application.database_runtime,
            experiment_id=args.experiment_id,
        )
        service = EvaluationService(store, executor)
        result = service.run_experiment(
            args.experiment_id, workloads, runs_per_workload=args.runs_per_workload,
        )
        rendered = asdict(result)
    elif action == "list":
        rendered = [asdict(item) for item in store.list_experiments(limit=args.limit)]
    elif action == "get":
        rendered = asdict(store.get_experiment(args.experiment_id))
    elif action == "samples":
        rendered = [
            asdict(item) for item in store.list_samples(
                args.experiment_id, variant=args.variant, limit=args.limit,
            )
        ]
    elif action == "reviews":
        rendered = list(store.list_quality_reviews(
            args.experiment_id, run_id=args.run_id, limit=args.limit,
        ))
    elif action == "review":
        from core.evaluation import (
            AcceptanceCriterionResult,
            create_human_quality_assessment,
            get_frankenstein_baseline_workloads,
        )
        def reject_review_duplicates(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("Duplicate quality review JSON key.")
                result[key] = value
            return result
        if (
            args.criteria_file.is_symlink()
            or not args.criteria_file.is_file()
            or args.criteria_file.stat().st_size > 1024 * 1024
        ):
            raise ValueError("The quality review file must be a regular file no larger than 1 MiB.")
        try:
            review_payload = json.loads(
                args.criteria_file.read_text(encoding="utf-8"),
                object_pairs_hook=reject_review_duplicates,
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("The quality review file is unreadable or invalid JSON.") from None
        if not isinstance(review_payload, list) or not 1 <= len(review_payload) <= 1000:
            raise ValueError("The quality review file must contain 1–1000 criterion results.")
        criteria = []
        for item in review_payload:
            if not isinstance(item, dict) or set(item) != {"criterion", "passed", "evidence_reference"}:
                raise ValueError("Each review criterion must contain criterion, passed, and evidence_reference.")
            criteria.append(AcceptanceCriterionResult(
                item["criterion"], item["passed"], item["evidence_reference"],
            ))
        samples = store.list_samples(args.experiment_id, limit=100000)
        sample = next((item for item in samples if item.run_id == args.run_id), None)
        if sample is None:
            raise ValueError("The requested completed evaluation run was not found.")
        workload = next((
            item for item in get_frankenstein_baseline_workloads()
            if (item.workload_id, item.dataset_version)
            == (sample.workload_id, sample.dataset_version)
        ), None)
        if workload is None:
            raise ValueError("No built-in Frankenstein workload definition matches this sample.")
        if os.name != "nt":
            raise RuntimeError("Human quality reviews through the CLI currently require a Windows process-token identity.")
        from integrations.windows_control_identity import WindowsProcessTokenPrincipalProvider
        reviewer = WindowsProcessTokenPrincipalProvider().resolve_current_principal()
        assessment = create_human_quality_assessment(
            workload, sample, reviewer_id=reviewer.subject, criteria=tuple(criteria),
        )
        rendered = {"review_id": store.record_quality_review(
            args.experiment_id, workload, assessment,
        )}
    elif action == "compare":
        rendered = asdict(store.compare_variants(
            args.experiment_id, comparison_variant=args.comparison_variant,
            quality_source=args.quality_source,
        ))
    elif action == "feedback":
        from core.evaluation import (
            EvaluationDecisionPolicy, EvaluationRoute,
            build_evaluation_routing_feedback, evaluate_workflow_comparison,
        )
        experiment = store.get_experiment(args.experiment_id)
        if isinstance(args.minimum_samples, bool) or not 5 <= args.minimum_samples <= 100000:
            raise ValueError("--minimum-samples must be between 5 and 100000.")
        if args.variant not in experiment.comparison_variants:
            raise ValueError("The feedback variant is not a declared comparison variant.")
        if (
            args.routes.is_symlink()
            or (callable(getattr(args.routes, "is_junction", None)) and args.routes.is_junction())
            or not args.routes.is_file()
            or args.routes.stat().st_size > 1024 * 1024
        ):
            raise ValueError("The routes file must be a regular file no larger than 1 MiB.")
        def reject_feedback_route_duplicates(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError("Duplicate route JSON keys are not permitted.")
                value[key] = item
            return value
        try:
            route_payload = json.loads(
                args.routes.read_text(encoding="utf-8"),
                object_pairs_hook=reject_feedback_route_duplicates,
            )
            if not isinstance(route_payload, dict):
                raise ValueError("Routes must be a JSON object.")
            routes = {
                variant: EvaluationRoute(
                    harness_id=item["harness_id"], model_id=item["model_id"],
                    execution_mode=item.get("execution_mode", "local"),
                    estimated_cost_usd_per_run=item.get("estimated_cost_usd_per_run"),
                )
                for variant, item in route_payload.items()
                if isinstance(item, dict)
                and not (set(item) - {"harness_id", "model_id", "execution_mode", "estimated_cost_usd_per_run"})
                and {"harness_id", "model_id"} <= set(item)
            }
            if len(routes) != len(route_payload):
                raise ValueError("Every route must define a valid harness and model.")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
            raise ValueError("The routes file is unreadable or invalid.") from None
        pinned = dict(experiment.variant_fingerprints)
        if {name: route.fingerprint for name, route in routes.items()} != pinned:
            raise ValueError("Route configuration fingerprints do not match the experiment pins.")
        snapshot_marker = store.get_snapshot_marker(args.experiment_id)
        if snapshot_marker[1] != 0:
            raise ValueError("An evaluation run is active; wait for all runs to reach a terminal state.")
        samples = store.list_samples(
            args.experiment_id, limit=100000, quality_source=args.quality_source,
        )
        comparison = store.compare_variants(
            args.experiment_id, comparison_variant=args.variant,
            quality_source=args.quality_source,
        )
        policy = EvaluationDecisionPolicy()
        decision = evaluate_workflow_comparison(comparison, policy)
        decision_id = store.record_decision(
            args.experiment_id, comparison_variant=args.variant,
            decision=decision, policy=policy, snapshot_marker=snapshot_marker,
            quality_source=args.quality_source,
        )
        report = build_evaluation_routing_feedback(
            samples, baseline_variant=experiment.baseline_variant,
            variant=args.variant, route=routes[args.variant],
            decision=replace(decision, decision_id=decision_id),
            minimum_samples=args.minimum_samples,
            quality_source=args.quality_source,
        )
        rendered = asdict(report)
        if args.write_profile is not None:
            if not report.eligible_for_operator_review or report.candidate_profile is None:
                raise ValueError("An ineligible routing feedback report cannot be written as a promotion profile.")
            target = args.write_profile
            if (
                target.exists() or target.is_symlink()
                or (callable(getattr(target, "is_junction", None)) and target.is_junction())
                or not target.parent.is_dir()
            ):
                raise ValueError("The profile output must be a new file in an existing directory.")
            with target.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(report.candidate_profile, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
            rendered["profile_file"] = str(target)
    elif action == "evaluate":
        from core.evaluation import EvaluationDecisionPolicy, evaluate_workflow_comparison
        experiment = store.get_experiment(args.experiment_id)
        selected_variant = args.comparison_variant or experiment.comparison_variants[0]
        snapshot_marker = store.get_snapshot_marker(args.experiment_id)
        if snapshot_marker[1] != 0:
            raise ValueError("An evaluation run is active; wait for all runs to reach a terminal state.")
        comparison = store.compare_variants(
            args.experiment_id, comparison_variant=selected_variant,
            quality_source=args.quality_source,
        )
        decision = evaluate_workflow_comparison(comparison, EvaluationDecisionPolicy())
        decision_id = store.record_decision(
            args.experiment_id, comparison_variant=selected_variant,
            decision=decision, policy=EvaluationDecisionPolicy(),
            snapshot_marker=snapshot_marker, quality_source=args.quality_source,
        )
        rendered = asdict(replace(decision, decision_id=decision_id))
    elif action == "runs":
        rendered = list(store.list_runs(args.experiment_id))
    elif action == "native-attempt":
        from core.evaluation.live_executor import PostgresEvaluationAttemptRepository
        rendered = PostgresEvaluationAttemptRepository.inspect(
            application.database_runtime,
            experiment_id=args.experiment_id,
            run_id=args.run_id,
        )
    elif action == "reconcile-run":
        rendered = {
            "reconciled": store.reconcile_interrupted_run(
                args.experiment_id, args.run_id,
            ),
            "warning": "Only use after confirming the native process is no longer active.",
        }
    elif action == "uncertainty":
        from core.evaluation import paired_bootstrap_uncertainty
        experiment = store.get_experiment(args.experiment_id)
        selected_variant = args.comparison_variant or experiment.comparison_variants[0]
        rendered = asdict(paired_bootstrap_uncertainty(
            store.list_samples(
                args.experiment_id, limit=100000, quality_source=args.quality_source,
            ),
            baseline_variant=experiment.baseline_variant,
            comparison_variant=selected_variant,
            experiment_id=args.experiment_id,
            iterations=args.iterations,
        ))
    elif action == "promote":
        experiment = store.get_experiment(args.experiment_id)
        fingerprints = dict(experiment.variant_fingerprints)
        if args.variant not in fingerprints:
            raise ValueError("The requested variant is not pinned by this experiment.")
        routing_profile = None
        if args.activate_routing:
            if args.profile_file is None:
                raise ValueError("--activate-routing requires --profile-file from an eligible feedback report.")
            profile_path = args.profile_file
            if (
                profile_path.is_symlink()
                or (callable(getattr(profile_path, "is_junction", None)) and profile_path.is_junction())
                or not profile_path.is_file()
                or profile_path.stat().st_size > 1024 * 1024
            ):
                raise ValueError("The promotion profile must be a regular file no larger than 1 MiB.")
            def reject_profile_duplicates(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:
                        raise ValueError("Duplicate promotion profile JSON keys are not permitted.")
                    value[key] = item
                return value
            try:
                routing_profile = json.loads(
                    profile_path.read_text(encoding="utf-8"),
                    object_pairs_hook=reject_profile_duplicates,
                )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                raise ValueError("The promotion profile file is unreadable or invalid JSON.") from None
        elif args.profile_file is not None:
            raise ValueError("--profile-file requires --activate-routing.")
        rendered = {"promotion_id": store.promote_variant(
            args.experiment_id,
            decision_id=args.decision_id,
            variant=args.variant,
            target_fingerprint=fingerprints[args.variant],
            previous_fingerprint=args.previous_fingerprint,
            routing_profile=routing_profile,
        )}
    elif action == "rollback":
        rendered = {"rolled_back": store.rollback_promotion(
            args.experiment_id, args.promotion_id, reason=args.reason,
        )}
    else:
        raise ValueError("Unsupported evaluation command.")
    print(json.dumps(rendered, indent=2, sort_keys=True, default=str))
    return 0


def _dispatch_control_server(args: argparse.Namespace, application: ApplicationRuntime) -> int:
    """Run the explicitly requested loopback HTTP API and operator dashboard."""
    if application is None or application.database_runtime is None:
        raise RuntimeError("The Control HTTP interface requires configured PostgreSQL.")
    if os.name != "nt":
        raise RuntimeError("The configured Control CLI identity adapter is currently Windows-only.")
    token = os.environ.get("FRANKENSTEIN_CONTROL_HTTP_TOKEN")
    if not token:
        raise RuntimeError(
            "Set FRANKENSTEIN_CONTROL_HTTP_TOKEN to a locally generated 32–512 character URL-safe secret.",
        )
    from core.control import (
        AuthenticatedControlAuthorizer, ControlApi, ControlCommandPolicy,
        ControlOperationReconciler, PostgresControlStore,
    )
    from core.control.http import BearerTokenAuthenticator, ControlHttpServer
    from core.control.recovery import create_environment_operation_resolver_registry
    from integrations.windows_control_identity import WindowsProcessTokenPrincipalProvider

    store = PostgresControlStore(application.database_runtime)
    provider = WindowsProcessTokenPrincipalProvider()
    policy = ControlCommandPolicy(
        allowed_commands={
            "operations.list", "operations.get", "operations.events",
            "operations.reconnect", "operations.cancel", "services.list",
            "environment.inspect", "tasks.list", "tasks.get", "tasks.submit",
            "tasks.prepare", "tasks.cancel", "tasks.progress", "tasks.events",
            "tasks.results", "tasks.artifacts.list", "capabilities.discover",
            "evaluation.experiments.list", "evaluation.experiments.get",
            "projects.list", "projects.get", "workers.status",
            "tasks.approvals.list", "tasks.approve", "tasks.reject",
        },
        trusted_issuers={provider.issuer},
        trusted_provider_ids={provider.provider_id},
    )
    authorizer = AuthenticatedControlAuthorizer(provider, policy)
    registry = create_environment_operation_resolver_registry(application.environment)
    reconciler = ControlOperationReconciler(store, outcome_resolver=registry)
    from integrations.worker_status import WorkerStatusStore
    api = ControlApi(
        application, authorizer=authorizer, operation_store=store,
        operation_reconciler=reconciler,
        worker_status_provider=WorkerStatusStore.read,
    )
    authenticator = BearerTokenAuthenticator(token, actor=provider.resolve_current_principal().subject)
    try:
        server = ControlHttpServer(api, authenticator, port=args.port)
    except OSError as exc:
        raise RuntimeError("The local Control HTTP listener could not bind the requested port.") from exc
    host, port = server.address
    print(f"Frankenstein Control dashboard: http://{host}:{port}/")
    print("HTTP API: /v1/commands | Ctrl+C stops the listener.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Frankenstein Control HTTP listener.")
    finally:
        server.close()
    return 0


def _dispatch_control_operation(args: argparse.Namespace, application: ApplicationRuntime) -> int:
    """Run durable operation commands exclusively through the shared Control API."""
    if application is None or application.database_runtime is None:
        raise RuntimeError("Durable Control operations require configured PostgreSQL.")
    if os.name != "nt":
        raise RuntimeError("The current Control CLI identity adapter is available only on Windows.")

    from core.control import (
        AuthenticatedControlAuthorizer, ControlApi, ControlCommand,
        ControlCommandPolicy, ControlOperationReconciler, PostgresControlStore,
    )
    from core.control.recovery import create_environment_operation_resolver_registry
    from integrations.windows_control_identity import WindowsProcessTokenPrincipalProvider

    store = PostgresControlStore(application.database_runtime)
    provider = WindowsProcessTokenPrincipalProvider()
    action = args.operation_action
    command_name = f"operations.{action}"
    allowed_commands = {
        "operations.list", "operations.get", "operations.events", "operations.reconnect",
    }
    if action in {"cancel", "reconcile"} and args.confirm:
        allowed_commands.add(command_name)
    policy = ControlCommandPolicy(
        allowed_commands=allowed_commands,
        trusted_issuers={provider.issuer},
        trusted_provider_ids={provider.provider_id},
    )
    authorizer = AuthenticatedControlAuthorizer(provider, policy)
    resolver_registry = create_environment_operation_resolver_registry(application.environment)
    reconciler = ControlOperationReconciler(store, outcome_resolver=resolver_registry)
    api = ControlApi(
        application,
        authorizer=authorizer,
        operation_store=store,
        operation_reconciler=reconciler,
    )

    payload = {}
    if action == "list":
        payload = {"state": args.state, "limit": args.limit}
    elif action == "get":
        payload = {"operation_id": args.operation_id}
    elif action in {"events", "reconnect"}:
        payload = {
            "operation_id": args.operation_id,
            "after_sequence": args.after_sequence,
            "limit": args.limit,
        }
    elif action in {"cancel", "reconcile"}:
        if not args.confirm:
            raise PermissionError("State-changing Control commands require --confirm.")
        payload = {"operation_id": args.operation_id}
    else:
        raise ValueError("Unsupported Control operation command.")

    try:
        principal = provider.resolve_current_principal()
    except Exception:
        # Identity acquisition is a fail-closed security boundary. Native API
        # failures, malformed provider output, and adapter errors all produce
        # the same concise denial instead of leaking a traceback to the CLI.
        raise RuntimeError(
            "Windows process-token identity could not be established; Control command denied.",
        ) from None
    command = ControlCommand(
        command_id=f"cli-{uuid4().hex}",
        name=command_name,
        actor=principal.subject,
        payload=payload,
        confirmed=getattr(args, "confirm", False),
    )
    result = api.dispatch(command)
    rendered = {
        "success": result.success,
        "data": ControlApi._plain(result.data),
        "error": ControlApi._plain(result.error),
    }
    print(json.dumps(rendered, indent=2, sort_keys=True, default=str))
    return 0 if result.success else 1


def _dispatch_project(args: argparse.Namespace) -> int:
    """Run project-registry operations without starting the application runtime."""
    registry = ProjectLocationRegistry()

    if args.project_action == "create":
        checkout = Path(args.path).expanduser()
        created_directory = False
        if checkout.exists():
            if not checkout.is_dir():
                raise ValueError(f"Project checkout path is not a directory: {checkout}")
        else:
            # Create only the requested leaf directory; never create or remove
            # arbitrary parent paths as a side effect.
            checkout.mkdir()
            created_directory = True

        manifest = {
            "schema_version": 1,
            "id": args.project_id,
            "name": args.name or args.project_id,
            "project_type": args.project_type,
        }
        if args.description:
            manifest["description"] = args.description

        roles = {
            "schema_version": 2,
            "roles": {
                "executor": {
                    "enabled": True,
                    "harnesses": [{"name": args.harness, "priority": 100}],
                }
            },
        }
        resource_lock = {
            "schema_version": 1,
            "lock_version": 1,
            "generated_by": "frank project create",
            "resources": [
                {
                    "id": "core.safety-baseline",
                    "type": "instruction",
                    "version": "1.0.0",
                    "source": "builtin",
                }
            ],
        }

        try:
            location = registry.create_project(
                checkout,
                manifest=manifest,
                roles=roles,
                resource_lock=resource_lock,
            )
        except Exception:
            if created_directory:
                try:
                    checkout.rmdir()
                except OSError:
                    pass
            raise

        print("Project created and checkout registered.")
        print(f"Project: {args.project_id}")
        print(f"Checkout: {location.display_path}")
        print(f"Location ID: {location.location_id}")
        return 0

    if args.project_action == "register":
        location = registry.register(
            args.path,
            make_active=not args.inactive,
        )
        print("Checkout registered.")
        print(f"Checkout: {location.display_path}")
        print(f"Location ID: {location.location_id}")
        return 0

    if args.project_action == "list":
        projects = registry.list_projects()
        if not projects:
            print("No projects are registered.")
            return 0
        for project in projects:
            print(f"{project.project_id}: {len(project.locations)} checkout(s)")
            for location in project.locations:
                active = "*" if location.location_id == project.active_location_id else " "
                print(f"  {active} {location.display_path} [{location.location_id}]")
        return 0

    raise ValueError(f"Unsupported project action: {args.project_action}")


def _dispatch(
    args: argparse.Namespace,
    environment: EnvironmentManager,
    orchestration=None,
    application: ApplicationRuntime | None = None,
) -> int:
    if args.command == "evaluation":
        return _dispatch_evaluation(args, application)

    if args.command == "control":
        if args.control_action == "serve":
            return _dispatch_control_server(args, application)
        return _dispatch_control_operation(args, application)

    if args.command in (None, "status"):
        return _print_services(environment, application)

    if args.command == "environment":
        action = args.environment_action
        if action == "inspect":
            snapshot = (
                application.inspect_environment()
                if application is not None
                else environment.diagnose_environment()
            )
            if hasattr(snapshot, "__dataclass_fields__"):
                rendered_snapshot = asdict(snapshot)
            elif isinstance(snapshot, dict):
                rendered_snapshot = snapshot
            elif hasattr(snapshot, "__dict__"):
                rendered_snapshot = vars(snapshot)
            else:
                rendered_snapshot = snapshot
            print(json.dumps(rendered_snapshot, indent=2, sort_keys=True, default=str))
            return 0
        if action == "plan":
            plan = (
                application.plan_environment_installation(args.integrations or None)
                if application is not None
                else environment.plan_installation(args.integrations or None)
            )
            print(json.dumps(plan, indent=2, sort_keys=True, default=str))
            return 0
        if action == "install":
            results = (
                application.ensure_integrations(
                    args.integrations or None,
                    wheelhouse=args.wheelhouse,
                    offline=args.offline,
                )
                if application is not None
                else environment.ensure_integrations(
                    args.integrations or None,
                    wheelhouse=args.wheelhouse,
                    offline=args.offline,
                )
            )
            print(json.dumps(results, indent=2, sort_keys=True, default=str))
            return 0 if all(item.get("success") for item in results) else 1

    if args.command == "doctor":
        failures = []
        inspections = (
            application.diagnose_managed_services()
            if application is not None
            else environment.services.diagnose_services()
        )
        for inspection in inspections:
            print(f"{inspection.identifier}: {inspection.state}")
            if inspection.diagnostic:
                print(f"  {inspection.diagnostic}")
            if inspection.state in {"unknown", "degraded", "unhealthy", "failed"}:
                failures.append(inspection.identifier)
        if failures:
            print("Health problems: " + ", ".join(failures), file=sys.stderr)
            return 1
        return 0

    if args.command == "services":
        action = args.service_action or "list"
        if action == "list":
            return _print_services(environment, application)
        if action == "start":
            if application is not None:
                starter = getattr(application, "start_managed_service", None)
                if callable(starter):
                    result, inspection = starter(args.identifier)
                else:
                    result = environment.services.start(args.identifier)
                    inspection = environment.services.health_check(args.identifier)
            else:
                result = environment.services.start(args.identifier)
                inspection = environment.services.health_check(args.identifier)
            observed_health = getattr(inspection, "healthy", None)
            observed_state = str(getattr(inspection, "state", "")).lower()
            health = (
                "healthy" if observed_health is True or (
                    observed_health is None and observed_state in {"healthy", "ready"}
                )
                else "unhealthy" if observed_health is False
                else "health=unknown"
            )
            print(f"{result.identifier}: {result.state} ({health})")
            if result.diagnostic:
                print(result.diagnostic)
            return 0 if result.success else 1
        if action == "recover":
            if application is not None:
                result, inspection = application.recover_managed_service(
                    args.identifier, max_attempts=args.attempts,
                )
            else:
                result = environment.services.recover(
                    args.identifier, max_attempts=args.attempts,
                )
                inspection = environment.services.inspect(args.identifier)
            health = "healthy" if inspection.healthy is True else "unhealthy" if inspection.healthy is False else "health=unknown"
            print(f"{result.identifier}: {result.state} ({health})")
            if result.diagnostic:
                print(result.diagnostic)
            return 0 if result.success else 1
        if action == "stop":
            if application is not None:
                result, inspection = application.stop_managed_service(args.identifier)
            else:
                result = environment.services.stop(args.identifier)
                inspection = environment.services.inspect(args.identifier)
            print(f"{result.identifier}: {inspection.state}")
            if result.diagnostic:
                print(result.diagnostic)
            return 0 if result.success else 1

    if args.command == "worker":
        if args.worker_action == "provision-supervisor":
            from integrations.windows_supervisor_provisioning import (
                provision_current_user_supervisor_deployment,
            )
            result = provision_current_user_supervisor_deployment(root_id=args.root_id)
            print("Supervisor deployment provisioned.")
            print(f"Deployment config: {result.deployment_config}")
            print(f"Supervisor root: {result.root_path}")
            print("Use these exact arguments for worker install and worker run:")
            print(" ".join(result.to_cli_arguments()))
            return 0
        from integrations.worker_status import WorkerStatusStore
        if args.worker_action in {"install", "start", "scheduled-status", "uninstall"}:
            from integrations.windows_task_scheduler import WindowsTaskScheduler
            policy_path = getattr(
                args, "authorization_policy",
                Path(__file__).resolve().parents[1] / "config" / "task-authorization-policy.json",
            )
            supervisor_options = _supervisor_deployment_cli_options(args)
            if args.worker_action == "install" and supervisor_options:
                from integrations.windows_acl_handles import WindowsDirectoryIdentity
                from integrations.windows_supervisor_deployment import load_trusted_deployment_config
                deployment = load_trusted_deployment_config(
                    args.supervisor_deployment_config,
                    trusted_directory_identity=WindowsDirectoryIdentity(
                        args.supervisor_trusted_directory_volume_serial,
                        args.supervisor_trusted_directory_file_index,
                    ),
                    trusted_directory_dacl_sddl=args.supervisor_trusted_directory_dacl_sddl,
                    trusted_file_dacl_sddl=args.supervisor_trusted_file_dacl_sddl,
                )
                if deployment.resolve_root(args.supervisor_root_id) is None:
                    raise ValueError("Selected supervisor root is not present in the trusted deployment.")
            manager = WindowsTaskScheduler(
                args.worker_id,
                policy_path=policy_path,
                working_directory=Path.cwd(),
                supervisor_options=supervisor_options if args.worker_action == "install" else (),
            )
            if args.worker_action == "install":
                if not policy_path.is_file():
                    raise ValueError(f"Authorization policy does not exist: {policy_path}")
                manager.install()
                print(f"Worker {args.worker_id}: installed for current-user logon.")
                print("The task uses an interactive token; no password is stored.")
                return 0
            if args.worker_action == "start":
                if args.wait:
                    for option_name, option_value in (
                        ("--timeout", args.timeout),
                        ("--poll-interval", args.poll_interval),
                    ):
                        if not math.isfinite(option_value) or option_value <= 0:
                            raise ValueError(f"{option_name} must be positive and finite")
                previous_status = (
                    WorkerStatusStore.read(args.worker_id) if args.wait else None
                )
                manager.start()
                if not args.wait:
                    print(f"Worker {args.worker_id}: scheduled task start requested.")
                    return 0
                from integrations.worker_startup import wait_for_worker_ready
                outcome = wait_for_worker_ready(
                    args.worker_id,
                    timeout_seconds=args.timeout,
                    poll_interval_seconds=args.poll_interval,
                    previous_pid=previous_status.get("pid") if previous_status else None,
                    previous_started_at=(
                        previous_status.get("started_at") if previous_status else None
                    ),
                )
                if outcome.status == "ready":
                    print(
                        f"Worker {args.worker_id}: ready "
                        f"after {outcome.elapsed_seconds:.1f}s."
                    )
                    return 0
                print(
                    f"Worker {args.worker_id}: startup {outcome.status} "
                    f"after {outcome.elapsed_seconds:.1f}s (last state: "
                    f"{outcome.last_state}); scheduled task was not force-stopped.",
                    file=sys.stderr,
                )
                return 1
            if args.worker_action == "scheduled-status":
                print(manager.status())
                return 0
            manager.uninstall()
            print(f"Worker {args.worker_id}: scheduled task uninstalled.")
            return 0
        if args.worker_action == "stop":
            if args.wait:
                for option_name, option_value in (
                    ("--timeout", args.timeout),
                    ("--poll-interval", args.poll_interval),
                ):
                    if (
                        not math.isfinite(option_value)
                        or option_value <= 0
                    ):
                        raise ValueError(f"{option_name} must be positive and finite")
            from integrations.worker_control import WorkerControlStore
            record = WorkerStatusStore.read(args.worker_id)
            if record is None:
                print(f"Worker {args.worker_id}: no status record", file=sys.stderr)
                return 1
            service = record["service"]
            state = service.get("state", "unknown")
            already_stopping = state == "stopped"
            if already_stopping and record["process_alive"] is False:
                if service.get("can_exit") is True:
                    print(f"Worker {args.worker_id}: already stopped; process exit confirmed.")
                    return 0
                print(
                    f"Worker {args.worker_id}: process exited, but the service did not confirm a clean shutdown.",
                    file=sys.stderr,
                )
                return 1
            if already_stopping and not args.wait:
                print(
                    f"Worker {args.worker_id}: service reports stopped but its process is still alive; use --wait to confirm process exit.",
                    file=sys.stderr,
                )
                return 1
            if state == "failed" or not record["process_alive"]:
                print(
                    f"Worker {args.worker_id}: service state is {state!r}; refusing to claim a clean stop.",
                    file=sys.stderr,
                )
                return 1
            if record["heartbeat_stale"]:
                print(
                    f"Worker {args.worker_id}: stale heartbeat; refusing stop request.",
                    file=sys.stderr,
                )
                return 1
            if not already_stopping:
                if os.name == "nt":
                    from integrations.windows_task_scheduler import WindowsTaskScheduler
                    scheduler = WindowsTaskScheduler(
                        args.worker_id,
                        policy_path=Path(__file__).resolve().parents[1] / "config" / "task-authorization-policy.json",
                        working_directory=Path.cwd(),
                    )
                    scheduler.disable()
                WorkerControlStore(args.worker_id).request_stop()
            else:
                print(
                    f"Worker {args.worker_id}: service already reports stopped; waiting for process exit.",
                    flush=True,
                )
            if not args.wait:
                print(f"Worker {args.worker_id}: graceful shutdown requested.")
                return 0
            from integrations.worker_lifecycle import wait_for_worker_stop
            outcome = wait_for_worker_stop(
                args.worker_id,
                timeout_seconds=args.timeout,
                poll_interval_seconds=args.poll_interval,
            )
            if outcome.status == "stopped":
                print(
                    f"Worker {args.worker_id}: stopped cleanly "
                    f"after {outcome.elapsed_seconds:.1f}s."
                )
                return 0
            print(
                f"Worker {args.worker_id}: graceful shutdown {outcome.status} "
                f"after {outcome.elapsed_seconds:.1f}s; no process was terminated.",
                file=sys.stderr,
            )
            return 1
        if args.worker_action in {"status", "diagnose"}:
            from integrations.worker_diagnostics import (
                build_worker_diagnostic, render_worker_diagnostic,
            )
            record = WorkerStatusStore.read(args.worker_id)
            if record is None:
                diagnostic = {
                    "worker_id": args.worker_id,
                    "status": "unknown",
                    "severity": "unknown",
                    "summary": "No worker status record exists for this worker ID.",
                    "recommended_action": (
                        "Confirm the worker ID. If this worker should be running, "
                        "check its Windows scheduled-task state and worker logs; "
                        "a missing record is not evidence that native executions stopped."
                    ),
                    "process": {
                        "pid": None, "alive": False,
                        "heartbeat_age_seconds": None, "heartbeat_stale": True,
                    },
                    "service": {
                        "state": "unknown", "ready": False,
                        "active_execution_count": 0, "consecutive_failures": 0,
                        "last_error": None, "can_exit": False,
                    },
                    "recovery": {
                        "outcome": "unknown", "deferred_this_cycle": False,
                        "deferred_total": 0, "observed_at": None,
                        "error_type": None, "error": None,
                    },
                    "active_executions": [],
                }
                if args.json:
                    print(json.dumps(diagnostic, indent=2, sort_keys=True))
                else:
                    print(render_worker_diagnostic(diagnostic))
                return 1
            diagnostic = build_worker_diagnostic(record)
            if args.json:
                print(json.dumps(diagnostic, indent=2, sort_keys=True))
            else:
                print(render_worker_diagnostic(diagnostic))
            return 1 if diagnostic["severity"] in {"critical", "error", "warning"} else 0
        if args.worker_action != "run":
            return 2
        if application is None:
            raise RuntimeError("Worker hosting requires the application runtime.")
        for diagnostic in getattr(application, "diagnostics", ()):
            if "Hindsight" in diagnostic or "OpenWiki" in diagnostic:
                print(f"Context provider: {diagnostic}", flush=True)
        policy = JsonTaskAuthorizationPolicy.from_file(
            args.authorization_policy,
            expected_worker_id=args.worker_id,
        )
        application.authorization_evaluator = policy
        application.policy_context_provider = policy.policy_context
        provider_diagnostic_start = len(getattr(application, "diagnostics", ()))
        service = application.create_worker_service(
            worker_id=args.worker_id,
            poll_interval_seconds=args.poll_interval,
            max_active_executions=args.max_active_executions,
            max_recoveries_per_cycle=args.max_recoveries_per_cycle,
            max_consecutive_failures=args.max_consecutive_failures,
            maximum_backoff_seconds=args.maximum_backoff,
            idle_timeout_seconds=(None if args.persistent else args.idle_timeout),
            startup_recovery=getattr(application, "_windows_supervisor_startup_recovery", None),
            recover_before_ready=bool(getattr(application, "_windows_supervisor_recover_before_ready", False)),
        )
        for diagnostic in getattr(application, "diagnostics", ())[provider_diagnostic_start:]:
            print(f"Context provider: {diagnostic}", flush=True)

        def _ready(snapshot):
            print("Worker ready: " + json.dumps(snapshot, sort_keys=True), flush=True)
            if args.persistent:
                print("Persistent mode: press Ctrl+C to request graceful shutdown.", flush=True)
            else:
                print(
                    f"On-demand mode: worker will exit after {args.idle_timeout:g} idle seconds.",
                    flush=True,
                )

        def _shutdown_overdue(snapshot):
            print(
                "Worker shutdown overdue; continuing to drain active executions: "
                + json.dumps(snapshot, sort_keys=True),
                file=sys.stderr,
                flush=True,
            )

        from integrations.worker_control import WorkerControlStore
        status_store = WorkerStatusStore(args.worker_id)
        control_store = WorkerControlStore(args.worker_id)
        status_store.acquire()
        try:
            control_store.clear()
            status_store.publish({"state": "starting", "ready": False})

            def _publish_status(snapshot):
                health = snapshot.pop("health", None)
                status_store.publish(snapshot, health=health)

            def _on_ready(snapshot):
                _ready(snapshot)
                _publish_status(snapshot)

            result = WorkerHost(service).run(
                on_ready=_on_ready,
                on_status=_publish_status,
                should_stop=control_store.consume_stop_request,
                on_shutdown_overdue=_shutdown_overdue,
                shutdown_timeout_seconds=args.shutdown_timeout,
            )
        except Exception as exc:
            status_store.close({
                "state": "failed",
                "ready": False,
                "can_exit": True,
                "startup_error": type(exc).__name__,
            })
            raise
        finally:
            final_snapshot = result.snapshot if "result" in locals() else None
            health_method = getattr(service, "health_snapshot", None)
            try:
                final_health = health_method() if callable(health_method) else None
            except Exception:
                final_health = None
            status_store.close(final_snapshot, health=final_health)
        print(
            "Worker stopped: " + json.dumps(result.snapshot, sort_keys=True),
            flush=True,
        )
        if result.error:
            print(f"Worker host error: {result.error}", file=sys.stderr)
        return result

    if args.command == "task":
        if args.task_action == "targets":
            if application is None:
                raise RuntimeError("Capability discovery requires the application runtime.")
            inventory = application.discover_capabilities()
            if not inventory.targets:
                print("No verified harness/model targets are currently available.")
            for target in inventory.targets:
                capabilities = ", ".join(sorted(target.verified_capabilities)) or "(none verified)"
                print(
                    f"{target.harness.descriptor.identifier}/{target.model.identifier} "
                    f"[{target.model.provider}; context={target.model.context_window or 'unknown'}]"
                )
                print(f"  verified capabilities: {capabilities}")
            inspections = {
                item.descriptor.identifier: item
                for item in inventory.harness_inspections
            }
            for target in inventory.targets:
                inspections.setdefault(
                    target.harness.descriptor.identifier, target.harness
                )
            for identifier, inspection in sorted(inspections.items()):
                descriptor = inspection.descriptor
                availability = getattr(
                    inspection.availability, "value", inspection.availability
                )
                print(f"  adapter inspection: {identifier} [{availability}]")
                for evidence in descriptor.capabilities:
                    status = getattr(evidence.status, "value", evidence.status)
                    print(
                        f"    adapter capability {evidence.capability}: {status}"
                    )
                    if evidence.source:
                        print(f"      evidence source: {evidence.source}")
                    if evidence.details:
                        print(f"      details: {evidence.details}")
            for diagnostic in inventory.diagnostics:
                print(f"  diagnostic: {diagnostic}")
            return 0
        if orchestration is None:
            raise RuntimeError(
                "Task operations are unavailable: persistent orchestration "
                "database configuration is not loaded."
            )
        if args.task_action == "submit":
            request = TaskRequest(
                request=" ".join(args.request),
                intended_outcome=args.outcome,
                explicit_requirements=tuple(args.requirement),
                acceptance_criteria=tuple(args.criterion),
                user_constraints=tuple(args.constraint),
                authorization_requirements=tuple(args.authorization_requirement),
                project_id=args.project_id,
                checkout_id=args.checkout_id,
            )
            task = orchestration.create_task(request)
            print(f"Task created: {task.id}")
            print(f"Status: {getattr(task.status, 'value', task.status)}")
            print("The request is persisted; execution has not been dispatched.")
            return 0
        if args.task_action == "show":
            _print_task(orchestration.get_task(args.task_id))
            return 0
        if args.task_action == "ready":
            task = orchestration.find_ready_task()
            if task is None:
                print("No task is currently eligible for worker dispatch.")
                return 0
            _print_task(task)
            return 0
        if args.task_action == "cancel":
            task = orchestration.get_task(args.task_id)
            updated = orchestration.transition_task(
                task.id,
                TaskStatus.CANCELLED,
                expected_version=task.version,
                reason=args.reason,
                actor=args.cancelled_by,
            )
            print(f"Task {updated.id}: {updated.status.value}")
            return 0
        if args.task_action == "progress":
            snapshot = orchestration.get_task_progress(
                args.task_id, event_limit=args.event_limit,
            )
            task = snapshot.task
            print(f"Task: {task.id}")
            print(f"Status: {task.status.value}")
            print(f"Attempts: {len(snapshot.attempts)}")
            print(
                "Attempt states: "
                f"succeeded={snapshot.succeeded_attempts} "
                f"failed={snapshot.failed_attempts} "
                f"running={snapshot.running_attempts} "
                f"queued={snapshot.queued_attempts}"
            )
            print(f"Last activity: {snapshot.last_activity_at.isoformat()}")
            print(
                f"Recent events: {len(snapshot.recent_events)} "
                f"(latest sequence {snapshot.latest_event_sequence})"
            )
            for attempt in snapshot.attempts:
                print(
                    f"  Attempt {attempt.id}: {attempt.status.value} "
                    f"harness={attempt.harness_id or '-'} "
                    f"model={attempt.model_id or '-'}"
                )
            for event in snapshot.recent_events:
                print(
                    f"  Event {event.sequence}: {event.event_type} "
                    f"[{event.occurred_at.isoformat()}]"
                )
            return 0
        if args.task_action == "result":
            snapshot = orchestration.get_task_progress(
                args.task_id, event_limit=1,
            )
            task = snapshot.task
            print(f"Task: {task.id}")
            print(f"Outcome: {task.status.value}")
            if not snapshot.attempts:
                print("Execution: no persisted attempts.")
            results_by_attempt = {
                item.attempt_id: item
                for item in orchestration.get_task_results(args.task_id)
            }
            for attempt in snapshot.attempts:
                print(f"Attempt: {attempt.id}")
                print(f"  Status: {attempt.status.value}")
                print(f"  Harness: {attempt.harness_id or '-'}")
                print(f"  Model: {attempt.model_id or '-'}")
                print(f"  Started: {attempt.started_at.isoformat() if attempt.started_at else '-'}")
                print(f"  Finished: {attempt.finished_at.isoformat() if attempt.finished_at else '-'}")
                print(f"  Failure category: {attempt.failure_category or '-'}")
                result = results_by_attempt.get(str(attempt.id))
                if result is not None:
                    print("  Output:")
                    print(result.output if result.output else "  (empty)")
            if not results_by_attempt:
                print("Output: not available; no persisted redacted result exists.")
            print("Artifacts: use task artifacts TASK_ID ATTEMPT_ID to list verified deliverables.")
            return 0
        if args.task_action == "artifacts":
            artifacts = orchestration.list_task_artifacts(
                args.task_id, args.attempt_id,
            )
            if not artifacts:
                print("No artifacts are available for this attempt.")
                return 0
            for item in artifacts:
                print(
                    f"{item.artifact_id}  {item.name}  "
                    f"{item.media_type}  {item.size_bytes} bytes  sha256={item.sha256}"
                )
            return 0
        if args.task_action == "artifact":
            stored = orchestration.get_task_artifact(
                args.task_id, args.attempt_id, args.artifact_id,
            )
            if stored is None:
                raise ValueError("Artifact not found for this task and attempt.")
            artifact, content = stored
            destination = _write_artifact_export(args.output, content)
            print(f"Exported {artifact.name} ({artifact.size_bytes} bytes) to {destination}")
            return 0
        if args.task_action == "events":
            for event in orchestration.list_task_events(
                args.task_id,
                after_sequence=args.after_sequence,
                limit=args.limit,
            ):
                print(
                    f"{event.sequence}: {event.event_type} "
                    f"[{event.occurred_at.isoformat()}] actor={event.actor} "
                    f"{event.from_status.value if event.from_status else '-'}"
                    f"->{event.to_status.value if event.to_status else '-'}"
                )
                if event.payload:
                    print("  " + json.dumps(event.payload, sort_keys=True, default=str))
            return 0
        if args.task_action == "authorize":
            task = orchestration.get_task(args.task_id)
            if args.authorization_action == "revoke":
                actor = validate_approver_identity(args.revoked_by)
                updated = orchestration.revoke_authorization(
                    task.id,
                    expected_version=task.version,
                    actor=actor,
                    reason=args.reason,
                )
                _print_task(updated)
                print("Execution authorization revoked; any prior approval is invalidated.")
                return 0

            history = []
            after_sequence = 0
            while True:
                page = orchestration.list_task_events(
                    task.id, after_sequence=after_sequence, limit=1000,
                )
                history.extend(page)
                if len(page) < 1000:
                    break
                after_sequence = page[-1].sequence
            requests = [
                event for event in history
                if event.event_type == "authorization.approval_requested"
            ]
            if not requests:
                raise ValueError(
                    "No durable execution-authorization request exists for this task."
                )
            request_event = requests[-1]
            payload = request_event.payload
            if (
                not isinstance(payload, dict)
                or payload.get("outcome") != "requires_human_approval"
                or not isinstance(payload.get("requirements"), list)
                or not isinstance(payload.get("approval_required_requirements"), list)
                or not isinstance(payload.get("policy_context_fingerprint"), str)
                or not isinstance(payload.get("policy_reference"), str)
            ):
                raise ValueError("Latest authorization request evidence is malformed.")
            if any(
                event.sequence > request_event.sequence
                and event.event_type in (
                    "authorization.approved",
                    "authorization.rejected",
                    "authorization.revoked",
                )
                for event in history
            ):
                raise ValueError(
                    "The latest authorization request already has a decision or revocation."
                )
            requirements = tuple(payload["requirements"])
            if args.authorization_action == "approve":
                actor = validate_approver_identity(args.approved_by)
                updated = orchestration.approve_task(
                    task.id,
                    expected_version=task.version,
                    approver_id=actor,
                    requirements_covered=requirements,
                    policy_reference=payload["policy_reference"],
                    policy_context_fingerprint=payload["policy_context_fingerprint"],
                    reason=args.reason,
                )
                _print_task(updated)
                print("Execution authorization approved. Dispatch still requires worker revalidation.")
                return 0
            if args.authorization_action == "reject":
                actor = validate_approver_identity(args.rejected_by)
                updated = orchestration.reject_task(
                    task.id,
                    expected_version=task.version,
                    approver_id=actor,
                    requirements_rejected=requirements,
                    policy_reference=payload["policy_reference"],
                    policy_context_fingerprint=payload["policy_context_fingerprint"],
                    reason=args.reason,
                )
                _print_task(updated)
                print("Execution authorization rejected.")
                return 0
        if args.task_action == "prepare":
            if application is None:
                raise RuntimeError("Task preparation requires the application runtime.")
            config_path = (
                Path(args.planning_config)
                if args.planning_config
                else Path(__file__).resolve().parents[1] / "config" / "orchestration-planning.json"
            )
            roles, profiles, context_tokens = load_planning_configuration(config_path)
            if args.use_promoted_routes:
                if application.database_runtime is None:
                    raise RuntimeError("Promoted routing profiles require configured PostgreSQL.")
                from core.evaluation import PostgresEvaluationStore
                promoted_profiles = PostgresEvaluationStore(
                    application.database_runtime,
                ).list_active_routing_profiles()
                merged_profiles = {
                    (profile.harness_id.casefold(), profile.model_id.casefold()): profile
                    for profile in profiles
                }
                for item in promoted_profiles:
                    promoted = RoutingCandidate(
                        harness_id=item["harness_id"],
                        model_id=item["model_id"],
                        local=item["local"],
                        quality_score=float(item["quality_score"]),
                        latency_seconds=float(item["latency_seconds"]),
                        estimated_cost=float(item["estimated_cost"]),
                        metadata=item.get("metadata", {}),
                    )
                    merged_profiles[(promoted.harness_id.casefold(), promoted.model_id.casefold())] = promoted
                profiles = tuple(merged_profiles.values())
            task = orchestration.get_task(args.task_id)
            approved_by = validate_approver_identity(args.approved_by)
            if args.task_type is not None and not args.task_type.strip():
                raise ValueError("--task-type must be non-empty when supplied.")
            approved_capabilities = tuple(args.require_capability)
            if any(not value.strip() for value in approved_capabilities):
                raise ValueError("--require-capability values must be non-empty.")
            if len({value.casefold() for value in approved_capabilities}) != len(approved_capabilities):
                raise ValueError("--require-capability values must be unique.")
            acceptance_criteria = tuple(args.acceptance_criteria)
            if any(not value.strip() for value in acceptance_criteria):
                raise ValueError("--acceptance-criteria values must be non-empty.")

            analysis = approval = None
            if task.status == TaskStatus.PLANNING:
                history = []
                after_sequence = 0
                while True:
                    page = orchestration.list_task_events(
                        task.id, after_sequence=after_sequence, limit=1000,
                    )
                    history.extend(page)
                    if len(page) < 1000:
                        break
                    after_sequence = page[-1].sequence
                proposals = [e for e in history if e.event_type == "task_analysis.proposed"]
                approvals = [e for e in history if e.event_type == "task_analysis.approved"]
                if (
                    len(proposals) != 1
                    or len(approvals) != 1
                    or approvals[0].sequence <= proposals[0].sequence
                ):
                    raise ValueError(
                        "PLANNING task must have exactly one ordered durable analysis proposal "
                        "and approval; ambiguous evidence cannot be resumed safely."
                    )
                proposal, approval_event = proposals[0].payload, approvals[0]
                approval_payload = approval_event.payload
                if not isinstance(proposal, dict) or not isinstance(approval_payload, dict):
                    raise ValueError("Persisted task-analysis evidence is malformed.")
                evidence_payload = proposal.get("evidence")
                if not isinstance(evidence_payload, list):
                    raise ValueError("Persisted task-analysis evidence excerpts are malformed.")
                try:
                    analysis = TaskAnalysis(
                        suggested_task_type=proposal.get("suggested_task_type"),
                        suggested_capabilities=tuple(proposal.get("suggested_capabilities", ())),
                        acceptance_criteria=tuple(proposal.get("acceptance_criteria", ())),
                        evidence=tuple(TaskEvidence(**item) for item in evidence_payload),
                        confidence=proposal["confidence"],
                        analyzer_id=proposal["analyzer_id"],
                    )
                    approval = ApprovedTaskAnalysis(
                        task_type=approval_payload["task_type"],
                        required_capabilities=tuple(approval_payload["required_capabilities"]),
                        acceptance_criteria=tuple(approval_payload["acceptance_criteria"]),
                        approved_by=approval_event.actor,
                        analyzer_id=approval_payload["analyzer_id"],
                        request_fingerprint=approval_payload["request_fingerprint"],
                        analysis_fingerprint=approval_payload["analysis_fingerprint"],
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("Persisted task-analysis approval evidence is invalid.") from exc
                if (
                    proposal.get("schema_version") != 1
                    or approval_payload.get("schema_version") != 1
                    or proposal.get("analysis_fingerprint") != approval.analysis_fingerprint
                    or proposal.get("request_fingerprint") != approval.request_fingerprint
                    or proposal.get("analyzer_id") != approval.analyzer_id
                ):
                    raise ValueError("Persisted task-analysis fingerprints or schema versions do not match.")
                if (
                    (args.task_type is not None and args.task_type != approval.task_type)
                    or (args.require_capability and approved_capabilities != approval.required_capabilities)
                    or (args.acceptance_criteria and acceptance_criteria != approval.acceptance_criteria)
                ):
                    raise ValueError("Resume options conflict with the persisted human approval.")
                print("Resuming PLANNING task from its persisted analysis and approval.")
            elif task.status != TaskStatus.CREATED:
                raise ValueError(
                    "Task preparation requires CREATED or an approved PLANNING task; "
                    f"found {task.status.value}."
                )
            inventory = application.discover_capabilities()
            candidates = build_routing_candidates(inventory, profiles)
            if not candidates:
                raise ValueError(
                    "No configured routing profile matches a currently verified target. "
                    "Run 'frank task targets' and update the planning configuration."
                )
            if task.status == TaskStatus.CREATED:
                role = assign_role(
                    roles,
                    required_capabilities=approved_capabilities,
                    task_type=args.task_type,
                )
                if role is None:
                    raise ValueError(
                        "No configured role satisfies the explicitly approved task type/capabilities."
                    )
                route = select_route(
                    candidates,
                    RoutingPolicy(
                        required_capabilities=frozenset(approved_capabilities),
                        required_context_tokens=context_tokens,
                    ),
                )
                if route.selected is None:
                    raise ValueError(
                        "No verified target satisfies the approved capabilities and context requirement."
                    )

            coordinator = application.create_task_preparation_coordinator(
                analyzer=ExplicitTaskAnalyzer(),
                routing_profiles=profiles,
                roles=roles,
                required_context_tokens=context_tokens,
            )
            if task.status == TaskStatus.CREATED:
                analyzed = coordinator.analyze(
                    task.id, expected_version=task.version, actor=approved_by,
                )
                approved = coordinator.approve(
                    task.id,
                    analyzed.analysis,
                    expected_version=analyzed.task.version,
                    approved_by=approved_by,
                    task_type=args.task_type,
                    required_capabilities=approved_capabilities,
                    acceptance_criteria=acceptance_criteria,
                )
                analysis = analyzed.analysis
                approval = approved.approval
                expected_version = approved.task.version
            else:
                expected_version = task.version
            submission = coordinator.prepare(
                task.id, analysis, approval,
                expected_version=expected_version, actor=approved_by,
            )
            print(f"Task prepared: {submission.task.id}")
            print(f"Status: {submission.task.status.value}")
            print(f"Role: {submission.plan.role.role_id if submission.plan.role else 'none'}")
            print(
                f"Route: {submission.plan.route.selected.harness_id}/"
                f"{submission.plan.route.selected.model_id}"
            )
            print("Execution is queued; no harness has been dispatched.")
            return 0

    return 2


def _interactive(environment: EnvironmentManager, orchestration=None, application=None) -> int:
    print("Frankenstein")
    print("Local-first AI orchestration")
    print("Type 'help' for commands; 'exit' to quit.")
    while True:
        try:
            line = input("frank> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

        if not line:
            continue
        if line.casefold() in {"exit", "quit"}:
            return 0
        if line.casefold() in {"help", "?"}:
            print("Commands: status, services [list|start ID|stop ID], doctor")
            print("          worker run --worker-id ID [--idle-timeout SECONDS | --persistent]")
            print("          worker status|diagnose --worker-id ID [--json]")
            print("          worker stop|install|start|scheduled-status|uninstall --worker-id ID")
            print("          task submit \"INSTRUCTION\" [--project ID] [--checkout UUID]")
            print("          task show TASK_ID | task events TASK_ID | task targets")
            print("          task prepare TASK_ID --approved-by ID [--task-type TYPE] [--require-capability CAP]")
            print("          task authorize approve|reject|revoke TASK_ID [identity/reason options]")
            print("          control operations list|get|events|reconnect|cancel|reconcile ...")
            continue

        try:
            args = _build_parser().parse_args(shlex.split(line))
            code = _dispatch(args, environment, orchestration, application)
            if isinstance(code, WorkerHostResult):
                if code.snapshot.get("can_exit") is not True:
                    setattr(application, "_preserve_runtime_on_exit", True)
                code = code.exit_code
            if code:
                print(f"Command failed (exit code {code}).", file=sys.stderr)
        except SystemExit as exc:
            if exc.code not in (0, None):
                print(f"Invalid command (exit code {exc.code}).", file=sys.stderr)
        except (KeyError, PermissionError, RuntimeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)


def _supervisor_deployment_cli_options(args) -> tuple[str, ...]:
    """Validate and serialize explicit installer trust anchors for worker CLI."""
    names = (
        "supervisor_deployment_config", "supervisor_root_id",
        "supervisor_trusted_directory_volume_serial",
        "supervisor_trusted_directory_file_index",
        "supervisor_trusted_directory_dacl_sddl",
        "supervisor_trusted_file_dacl_sddl",
    )
    values = {name: getattr(args, name, None) for name in names}
    if values["supervisor_deployment_config"] is None:
        if any(value is not None for name, value in values.items() if name != "supervisor_deployment_config"):
            raise ValueError("Supervisor trust anchors require --supervisor-deployment-config.")
        return ()
    missing = [name for name, value in values.items() if value is None]
    if missing:
        raise ValueError("Detached supervisor configuration requires all installer trust anchors.")
    config_path = Path(values["supervisor_deployment_config"])
    if not config_path.is_absolute():
        raise ValueError("Supervisor deployment config path must be absolute.")
    if not isinstance(values["supervisor_root_id"], str) or not values["supervisor_root_id"].strip():
        raise ValueError("Supervisor root ID must be non-empty.")
    for name in ("supervisor_trusted_directory_volume_serial", "supervisor_trusted_directory_file_index"):
        if type(values[name]) is not int or values[name] < 0:
            raise ValueError("Supervisor directory identity values must be non-negative integers.")
    if values["supervisor_trusted_directory_file_index"] == 0:
        raise ValueError("Supervisor directory file index must be positive.")
    for name in ("supervisor_trusted_directory_dacl_sddl", "supervisor_trusted_file_dacl_sddl"):
        if not isinstance(values[name], str) or not values[name].strip():
            raise ValueError("Supervisor trust DACL anchors must be non-empty strings.")
    pairs = (
        ("--supervisor-deployment-config", str(values["supervisor_deployment_config"])),
        ("--supervisor-root-id", values["supervisor_root_id"]),
        ("--supervisor-trusted-directory-volume-serial", str(values["supervisor_trusted_directory_volume_serial"])),
        ("--supervisor-trusted-directory-file-index", str(values["supervisor_trusted_directory_file_index"])),
        ("--supervisor-trusted-directory-dacl-sddl", values["supervisor_trusted_directory_dacl_sddl"]),
        ("--supervisor-trusted-file-dacl-sddl", values["supervisor_trusted_file_dacl_sddl"]),
    )
    return tuple(item for pair in pairs for item in pair)


def _default_global_resource_root() -> Path:
    """Return the managed global resource store, honoring an explicit override."""
    configured = os.environ.get("FRANKENSTEIN_GLOBAL_RESOURCE_ROOT")
    if configured is not None:
        if not configured.strip():
            raise ValueError("FRANKENSTEIN_GLOBAL_RESOURCE_ROOT must not be empty.")
        return Path(configured).expanduser()

    if os.name == "nt":
        data_root = Path(
            os.environ.get("LOCALAPPDATA")
            or (Path.home() / "AppData" / "Local")
        )
    else:
        data_root = Path(
            os.environ.get("XDG_DATA_HOME")
            or (Path.home() / ".local" / "share")
        ).expanduser()
    return data_root / "Frankenstein" / "resources" / "global"


def _create_cli_application(args=None) -> ApplicationRuntime:
    """Compose the shared runtime and start configured required services."""
    config_root = Path(__file__).resolve().parents[1] / "config"
    required_configuration = (
        config_root / "orchestration-database.json",
        config_root / "credential-references.json",
        config_root / "credential-authorization-policy.json",
    )
    database_configured = all(path.is_file() for path in required_configuration)

    registry_factory = None
    composition_holder = {}
    if args is not None and getattr(args, "command", None) == "worker" and getattr(args, "worker_action", None) == "run":
        supervisor_options = _supervisor_deployment_cli_options(args)
        if supervisor_options:
            from integrations.windows_acl_handles import WindowsDirectoryIdentity
            from integrations.windows_supervisor_deployment import load_trusted_deployment_config
            from integrations.windows_supervisor_worker_composition import (
                build_installed_windows_supervisor_worker_composition,
            )

            def registry_factory(database):
                if database is None:
                    raise RuntimeError("Detached Windows supervisors require configured PostgreSQL.")
                deployment = load_trusted_deployment_config(
                    args.supervisor_deployment_config,
                    trusted_directory_identity=WindowsDirectoryIdentity(
                        args.supervisor_trusted_directory_volume_serial,
                        args.supervisor_trusted_directory_file_index,
                    ),
                    trusted_directory_dacl_sddl=args.supervisor_trusted_directory_dacl_sddl,
                    trusted_file_dacl_sddl=args.supervisor_trusted_file_dacl_sddl,
                )
                composition = build_installed_windows_supervisor_worker_composition(
                    database=database,
                    deployment=deployment,
                    worker_id=args.worker_id,
                    root_id=args.supervisor_root_id,
                    deployment_config_path=args.supervisor_deployment_config,
                    database_config_root=config_root,
                    trusted_directory_identity=WindowsDirectoryIdentity(
                        args.supervisor_trusted_directory_volume_serial,
                        args.supervisor_trusted_directory_file_index,
                    ),
                    trusted_directory_dacl_sddl=args.supervisor_trusted_directory_dacl_sddl,
                    trusted_file_dacl_sddl=args.supervisor_trusted_file_dacl_sddl,
                )
                composition_holder["value"] = composition
                return composition.harness_registry

    worker_session = (
        args is not None
        and getattr(args, "command", None) == "worker"
        and getattr(args, "worker_action", None) == "run"
    )
    application = create_application(
        auto_activate_integrations=worker_session,
        database_bootstrap_config_root=(config_root if database_configured else None),
        global_resource_root=_default_global_resource_root(),
        harness_registry_factory=registry_factory,
    )
    composition = composition_holder.get("value")
    if composition is not None:
        application._windows_supervisor_startup_recovery = composition.startup_recovery
        application._windows_supervisor_recover_before_ready = True
    try:
        application.start_required_services()
    except Exception:
        application.close()
        raise
    if not database_configured:
        application.diagnostics.append(
            "Persistent orchestration is not configured; task operations "
            "remain unavailable until local database and credential "
            "configuration is completed."
        )
    return application


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI command or interactive terminal session."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "credentials":
        from core.credentials.cli import main as credentials_main
        return credentials_main(arguments[1:])
    parser = _build_parser()
    args = parser.parse_args(arguments)

    if args.command == "project":
        try:
            return _dispatch_project(args)
        except (ProjectLocationRegistryError, KeyError, OSError, PermissionError, TypeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    if args.command == "evaluation" and args.evaluation_group in {"fixtures", "routes"}:
        try:
            return _dispatch_evaluation(args, None)
        except (KeyError, OSError, PermissionError, RuntimeError, TypeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    if args.command == "worker" and args.worker_action in {
        "status", "diagnose", "stop", "install", "start", "scheduled-status", "uninstall",
    }:
        try:
            return _dispatch(args, None)
        except (KeyError, PermissionError, RuntimeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    # Read-only environment operations must not bootstrap the orchestration
    # runtime or start PostgreSQL. Keep them independent of database config.
    if (
        args.command == "doctor"
        or (
            args.command == "services"
            and args.service_action in {None, "list"}
        )
        or (
            args.command == "environment"
            and args.environment_action in {"inspect", "plan"}
        )
    ):
        environment = None
        try:
            environment = EnvironmentManager()
            return _dispatch(args, environment, None, None)
        except (KeyError, PermissionError, RuntimeError, ValueError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        finally:
            if environment is not None:
                environment.close()

    try:
        if args.command == "worker" and args.worker_action == "run":
            application = _create_cli_application(args)
        else:
            application = _create_cli_application()
    except Exception as exc:
        print(
            f"Frankenstein startup failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1

    try:
        if args.command is None:
            if application.diagnostics:
                for diagnostic in application.diagnostics:
                    print(f"Notice: {diagnostic}")
            return _interactive(application.environment, getattr(application, "orchestration", None), application)
        result = _dispatch(
            args, application.environment,
            getattr(application, "orchestration", None), application,
        )
        if isinstance(result, WorkerHostResult):
            if result.snapshot.get("can_exit") is not True:
                setattr(application, "_preserve_runtime_on_exit", True)
            return result.exit_code
        return result
    except (KeyError, PermissionError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        if not getattr(application, "_preserve_runtime_on_exit", False):
            application.close()


if __name__ == "__main__":
    raise SystemExit(main())
