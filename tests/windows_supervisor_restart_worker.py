"""Child process used by the opt-in Windows detached-supervisor restart acceptance test.

This is deliberately a real process boundary: the parent test terminates this
worker with TerminateProcess while the independently hosted supervisor remains
alive, then starts a replacement worker against the same PostgreSQL schema.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from threading import Thread
from dataclasses import replace
from pathlib import Path

from core.application import create_application
from core.orchestrator.bootstrap import create_local_database_runtime
from core.orchestrator.database import DatabaseRuntime
from core.policies.task_authorization import JsonTaskAuthorizationPolicy
from integrations.contracts import HarnessExecutionRequest
from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_supervisor_deployment import load_trusted_deployment_config
from integrations.windows_supervisor_worker_composition import (
    build_installed_windows_supervisor_worker_composition,
)
from integrations.worker_service import WorkerService


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--schema", required=True)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--harness-id", choices=("hermes", "omp"), required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--marker", required=True)
    parser.add_argument("--ready-file", required=True, type=Path)
    parser.add_argument("--status-file", required=True, type=Path)
    parser.add_argument("--stop-file", required=True, type=Path)
    parser.add_argument("--deployment-config", required=True, type=Path)
    parser.add_argument("--root-id", required=True)
    parser.add_argument("--trusted-volume-serial", required=True, type=int)
    parser.add_argument("--trusted-file-index", required=True, type=int)
    parser.add_argument("--trusted-directory-dacl", required=True)
    parser.add_argument("--trusted-file-dacl", required=True)
    parser.add_argument("--database-config-root", type=Path)
    parser.add_argument("--model-id", default="Qwen4")
    parser.add_argument("--working-directory", required=True, type=Path)
    args = parser.parse_args()

    if os.name != "nt":
        raise RuntimeError("Windows supervisor restart acceptance is Windows-only.")
    database_config_root = (
        args.database_config_root.resolve()
        if args.database_config_root is not None
        else Path(__file__).resolve().parents[1] / "config"
    )
    configured = create_local_database_runtime(
        config_root=database_config_root,
    )
    database = DatabaseRuntime(
        settings=replace(configured.settings, schema=args.schema),
        connection_factory=configured.connection_factory,
    )
    deployment = load_trusted_deployment_config(
        args.deployment_config,
        trusted_directory_identity=WindowsDirectoryIdentity(
            args.trusted_volume_serial, args.trusted_file_index,
        ),
        trusted_directory_dacl_sddl=args.trusted_directory_dacl,
        trusted_file_dacl_sddl=args.trusted_file_dacl,
    )
    composition = build_installed_windows_supervisor_worker_composition(
        database=database,
        deployment=deployment,
        worker_id=args.worker_id,
        root_id=args.root_id,
        deployment_config_path=args.deployment_config,
        trusted_directory_identity=WindowsDirectoryIdentity(
            args.trusted_volume_serial, args.trusted_file_index,
        ),
        trusted_directory_dacl_sddl=args.trusted_directory_dacl,
        trusted_file_dacl_sddl=args.trusted_file_dacl,
        database_config_root=database_config_root,
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-windows-supervisor-restart-acceptance",
        worker_id=args.worker_id,
        identity_id="windows-supervisor-restart-acceptance",
        role="integration-worker",
        satisfied=("integration.execute",),
        approval_required=(),
        denied=(),
    )
    application = create_application(
        database_runtime=database,
        auto_activate_integrations=False,
        authorization_evaluator=policy,
        policy_context_provider=policy.policy_context,
        harness_registry=composition.harness_registry,
    )

    def request_factory(task, attempt, context_result, events=()):
        if str(task.id) != args.task_id or str(attempt.id) != args.attempt_id:
            raise RuntimeError("Acceptance worker received an unexpected task.")
        return HarnessExecutionRequest(
            task_id=args.task_id,
            attempt_id=args.attempt_id,
            role_id=attempt.role_id or "integration",
            prompt=(
                "Do not use tools, modify files, or execute commands. "
                "Write a continuous, detailed explanation of the importance "
                "of reliable software systems, using approximately 100 words. "
                f"Include this exact marker near the end: {args.marker}"
            ),
            model_id=args.model_id,
            metadata={
                "harness_id": args.harness_id,
                "model": args.model_id,
                "cwd": str(args.working_directory),
            },
        )

    try:
        worker = application.create_harness_worker(
            request_factory=request_factory,
            worker_id=args.worker_id,
            lease_seconds=12,
        )
        service = WorkerService(
            worker,
            poll_interval_seconds=0.4,
            max_active_executions=1,
            max_recoveries_per_cycle=1,
            max_consecutive_failures=8,
            startup_recovery=composition.startup_recovery,
            recover_before_ready=True,
        )
        snapshot = service.start()
        temporary = args.ready_file.with_suffix(args.ready_file.suffix + ".tmp")
        temporary.write_text(json.dumps(snapshot, sort_keys=True), encoding="utf-8")
        os.replace(temporary, args.ready_file)

        def watch_stop_request():
            while service.snapshot()["state"] in {"running", "stopping"}:
                if args.stop_file.is_file():
                    service.request_shutdown()
                    return
                time.sleep(0.2)

        watcher = Thread(target=watch_stop_request, name="acceptance-stop-watcher", daemon=True)
        watcher.start()

        def publish_status():
            while service.snapshot()["state"] in {"running", "stopping"}:
                try:
                    status = service.health_snapshot()
                    temporary_status = args.status_file.with_suffix(
                        args.status_file.suffix + ".tmp"
                    )
                    temporary_status.write_text(
                        json.dumps(status, sort_keys=True, default=str),
                        encoding="utf-8",
                    )
                    os.replace(temporary_status, args.status_file)
                except Exception:
                    # Diagnostics must never interfere with worker execution.
                    pass
                time.sleep(0.5)

        status_thread = Thread(
            target=publish_status,
            name="acceptance-status-publisher",
            daemon=True,
        )
        status_thread.start()
        service.run_forever()
        return 0 if service.snapshot()["state"] == "stopped" else 1
    finally:
        application.close()


if __name__ == "__main__":
    raise SystemExit(main())
