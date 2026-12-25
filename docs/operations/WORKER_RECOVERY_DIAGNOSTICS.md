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
