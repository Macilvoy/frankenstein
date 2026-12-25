# Worker recovery diagnostics

This document describes the read-only operational evidence published by the local worker. It does not introduce a new recovery policy or authorize intervention.

## Inspecting the worker

Use the existing status command:

```powershell
.\.venv\Scripts\frank.exe worker status --worker-id worker-main
```

The status record separates service lifecycle state from execution health. It is operational telemetry only; PostgreSQL task/attempt state and the configured adapter's authenticated recovery identity remain authoritative.

## Recovery fields

The service snapshot includes:

- `deferred_recoveries`: cumulative number of task-scoped recoveries deferred during this process lifetime.
- `recovery_deferred`: whether the latest supervision cycle deferred a recovery.
- `last_recovery_outcome`: `not_attempted`, `deferred`, `no_recoverable_execution`, or `reattached`.
- `last_recovery_at`: UTC timestamp of the latest recovery scan outcome.
- `last_recovery_error_type`: exception class for the latest deferred recovery, when present.
- `last_recovery_error`: bounded, whitespace-normalized `HarnessWorkerError` diagnostic text.

A clean scan that finds no eligible execution does not erase the last actionable deferred-recovery reason. A successful reattachment clears that transient error. The cumulative deferred counter is never reset by a later success.

## Safe interpretation

- `deferred` means the service retained the existing execution evidence and deferred that recovery item. It does not mean the native process stopped.
- `no_recoverable_execution` means this scan did not return a live session; it does not prove a prior deferred execution was reconciled.
- `reattached` means the adapter recovery path returned an execution session. Normal lease renewal and polling still determine subsequent progress.
- `last_recovery_error` contains only the worker's authored `HarnessWorkerError` message. Arbitrary adapter exception text, exception representations, prompts, output, credentials, lease tokens, and native process command lines are not copied into these fields.

An operator should use the reported reason to select the documented reconciliation path. Never redispatch, kill a native process, release a lease, or discard persisted execution evidence solely because a recovery was deferred or a scan returned no session. Continue to use the task/attempt records and adapter-specific identity checks as the source of truth.

## Behavioural guarantees

These fields are observational. They do not change claim limits, retry budgets, backoff, authorization, lease ownership, native process lifecycle, terminal finalization, or completion acknowledgement. A deferred recovery continues to leave unrelated active sessions eligible for polling and does not by itself consume the service's consecutive infrastructure-failure budget.


## CLI diagnosis

The status reader is a local, read-only operation and does not start the
application runtime or connect to PostgreSQL:

```powershell
frank worker status --worker-id frankenstein-worker-01
frank worker diagnose --worker-id frankenstein-worker-01
frank worker diagnose --worker-id frankenstein-worker-01 --json
```

The status and diagnose commands use the same diagnostic snapshot. Status is
the concise daily view; diagnose makes the read-only diagnostic intent
explicit. The JSON flag emits a stable structured record for scripts.

The text view reports process liveness separately from service lifecycle,
heartbeat age, active execution count, consecutive failures, recovery outcome,
cumulative deferred count, last safe recovery reason, and active-session
classifications when available. It ends with a severity, short explanation,
and a conservative next step. Exit code is zero only for a healthy ready worker
or a cleanly stopped worker whose process has exited. Starting workers,
running-but-not-ready workers, workers still completing graceful shutdown, and
stopped workers whose process remains alive return a warning/nonzero result.
This makes the command suitable for both interactive use and simple health
checks without mistaking an intermediate lifecycle snapshot for readiness.

A no_recoverable_execution scan can coexist with a retained prior recovery
error. The CLI shows both facts rather than implying the prior execution was
reconciled. A suspected_stuck or terminal-pending classification is advisory;
it never authorizes termination, lease release, or redispatch. The JSON output
omits native execution IDs and arbitrary health payload fields; it includes
only bounded identifiers and fields intended for operator diagnosis.


## Confirming graceful shutdown

`frank worker stop` requests a one-shot graceful stop and returns
immediately. For automation or an operator who needs completion confirmation,
use:

```powershell
frank worker stop --worker-id frankenstein-worker-01 --wait
frank worker stop --worker-id frankenstein-worker-01 --wait --timeout 120 --poll-interval 1
```

The bounded observer reports success only when the published service state is
`stopped`, `can_exit` is true, and the process is confirmed exited. It treats
missing or malformed status, stale heartbeat, failed service, and process exit
without a clean terminal snapshot as failures. On timeout it returns without
terminating anything: graceful shutdown continues to drain active native
executions. A nonzero result is not permission to kill a process, release a
lease, or redispatch a task. Use the read-only diagnosis and authoritative
task/attempt records to decide the next safe action.


## Confirming scheduled worker startup

Use `frank worker start --wait` when an operator or automation needs a
readiness result instead of merely confirming that Task Scheduler accepted a
launch request:

```powershell
frank worker start --worker-id frankenstein-worker-01 --wait
frank worker start --worker-id frankenstein-worker-01 --wait --timeout 120 --poll-interval 1
```

The CLI captures the previous worker PID/start timestamp before requesting launch. A previous generation's failed, stopped, or stale snapshot is not mistaken for the new launch's outcome; polling waits for a new identity to publish. An already-live ready worker can satisfy the request.

Readiness is deliberately strict: a fresh status heartbeat, live worker
process, `running` service state, and `ready=true` must all be present in the
same published snapshot. Failed, stale, invalid, and prematurely exited
workers produce distinct non-success outcomes. Timeout does not cancel or
terminate the scheduled task; it may still be initializing. Inspect the
read-only worker diagnosis and Task Scheduler status before intervention.


### Already-stopped service with a live process

A published state=stopped is not sufficient when the worker PID is still
alive. In that case frank worker stop returns nonzero and directs the operator
to frank worker stop --wait; wait mode observes the existing shutdown and
does not send a duplicate stop control. Each poll reads a fresh status
snapshot; success requires service state stopped, can_exit=true, and process
exit to be confirmed together. Timeout or stale status remains a failure and
never authorizes process termination. A stopped
snapshot with an exited process can be reported as already stopped immediately.

The CLI's already-stopped fast path also requires the service's explicit can_exit confirmation; process exit alone is not enough to claim a clean shutdown.
