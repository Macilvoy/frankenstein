# Control CLI Operations

The Control CLI is the current operator interface for durable Control operations.
It uses the shared transport-neutral Control API and PostgreSQL operation store;
it does not implement a second lifecycle path.

## Prerequisites

- Run on Windows. The current CLI identity adapter reads the current process
  access token's user SID. It identifies the process account; it is not an
  interactive sign-in or a fresh credential prompt.
- Configure the local PostgreSQL runtime and apply the repository migrations
  before using durable operation commands.
- Start Frankenstein through the normal `frank` CLI entry point. The
  application lifecycle starts and verifies configured required services.

## Commands

List recent operations:

```powershell
frank control operations list
frank control operations list --state running --limit 25
```

Inspect a snapshot or read its event history:

```powershell
frank control operations get OPERATION_ID
frank control operations events OPERATION_ID
frank control operations events OPERATION_ID --after-sequence 12 --limit 100
```

Reconnect from an event cursor. The response contains a fresh operation
snapshot, the events after the exclusive cursor, the next sequence, and
whether another page is available:

```powershell
frank control operations reconnect OPERATION_ID --after-sequence 12 --limit 100
```

Request cancellation or evidence-based reconciliation:

```powershell
frank control operations cancel OPERATION_ID --confirm
frank control operations reconcile OPERATION_ID --confirm
```

The CLI help distinguishes queued-only cancellation from evidence-based reconciliation of running operations. Both state-changing commands require the explicit `--confirm` flag. They are
also added to the per-invocation command allowlist only when that flag is
present. All commands are authorized through the shared Control API.

## Lifecycle and safety boundaries

- **Cancellation:** the generic Control store cancels queued operations only.
  It does not mark a running operation cancelled without a safe interruption
  signal from its owning execution subsystem.
- **Reconciliation:** only running operations with uncertain outcomes can be
  reconciled. The resolver must obtain authoritative service or integration
  state and return explicit evidence. Reconciliation never replays the original
  command or retries its side effect.
- **Supported automatic evidence resolvers:** managed service start, stop,
  and recover operations, plus managed integration installation. Other
  operation types remain unresolved until an authoritative resolver exists.
- **Concurrency:** operation execution, cancellation, and reconciliation are
  serialized by the durable per-operation lock. Lifecycle changes remain
  version-checked and event-backed.
- **Identity:** the Windows process-token provider creates short-lived
  principal assertions from the current process SID. The authorizer checks
  issuer, provider, actor/subject binding, expiry, and assertion freshness.
  The command policy is immutable and explicitly allowlists command names.
- **Output:** Control API serialization recursively redacts credential-bearing
  fields and local filesystem paths before CLI output.

## Shared interface boundary

The CLI, local HTTP transport, and dashboard consume the same transport-neutral
Control API. Domain state changes remain in application services. The optional
HTTP listener is explicit opt-in and never starts automatically.


Identity acquisition is fail-closed: native token errors, malformed SID/provider output, and adapter failures all produce the same concise denial. No command is dispatched when the current process identity cannot be established.


## Optional local HTTP interface and dashboard

The CLI remains the primary headless operator interface. An optional local
HTTP listener and browser dashboard can be started explicitly:

```powershell
$env:FRANKENSTEIN_CONTROL_HTTP_TOKEN = "<locally-generated-URL-safe-secret>"
frank control serve --port 8765
```

Use a cryptographically random URL-safe token of 32–512 characters. Keep it
in the process environment or an approved local secret store; do not commit it,
paste it into logs, or share it. The dashboard prompts for the token and keeps
it only in page memory. It does not write the token to localStorage or
sessionStorage.

Open `http://127.0.0.1:8765/`. The server refuses non-loopback bind addresses
and rejects requests whose peer or Host header is not loopback. It exposes
`GET /health` and `POST /v1/commands`; the command envelope contains
`command_id`, `name`, and `payload`. Actor identity is derived from the
authenticated listener configuration, never from client JSON. The command envelope
may include `confirmed: true` for a consequential action; the shared Control
API rejects unconfirmed mutations before authorization. The shared
Control authorizer independently checks the actor against the current
Windows process-token principal and its explicit allowlist.

The dashboard supports bounded task discovery and submission, explicit
planning/approval/preparation, task inspection and progress/event history,
persisted results and artifact metadata, and version-checked cancellation.
It also provides the pending-approval queue with policy-fingerprint and task-
version checks, redacted project inspection and project-to-task context
selection, on-demand verified harness/model capability discovery, worker
health, managed-service/environment inspection, and read-only evaluation
evidence (experiments, samples, paired comparisons, uncertainty, human reviews,
decisions, and promotion/rollback audit). The overview refreshes every 30
seconds and surfaces source failures, failed work, pending approvals, degraded
services, and unknown worker health. Preparation queues a verified attempt but
does not dispatch a harness. Evaluation remains read-only; the dashboard does
not promote or roll back routes. Worker health is injected by the Windows host
adapter; the transport-neutral Control API does not import platform-specific
worker status code. Task and project reads continue through the application
authorization boundary and the Control API's path/secret redaction.

The dashboard includes token rotation at POST /v1/auth/rotate. It requires the
currently authenticated token and a new 32–512 character URL-safe token. The
server replaces the in-memory token immediately; the previous token stops
working. The new token is not returned by the server. Update the launching
PowerShell environment or approved secret store before restarting the listener,
because a process restart loads FRANKENSTEIN_CONTROL_HTTP_TOKEN again. Token
rotation is protected by the same loopback and request authentication checks.

The SSE endpoint accepts either the after_sequence query parameter or the
Last-Event-ID header for reconnect. Streams are bounded to 60 seconds and
clients should reconnect with the last received sequence. The HTTP interface
is not remotely accessible and is not started automatically.


## Approval queue and decisions

The loopback dashboard exposes a bounded pending-approval queue. It lists only tasks in `waiting_for_approval` and uses the task repository's project-scope checks before returning records. Approve and reject actions require explicit browser confirmation and the shared Control API confirmation flag. The API derives the approver identity from the authenticated Windows process principal; the browser cannot submit an arbitrary approver ID. Each decision is bound to the current task version, policy reference, policy-context SHA-256 fingerprint, requirements covered/rejected, and operator reason. A stale task version or changed policy context is rejected by the orchestration repository. No approval is performed by merely opening or refreshing the dashboard.



## M35.6 target-Windows release acceptance

After installing the project development dependencies, run the consolidated
acceptance script from the repository root:

```powershell
.\scripts\accept_m35_6_windows.ps1
```

The script reports each stage and stops at the first failure:

1. Verify the project Python environment and locate a Chromium-compatible browser
   (installed Brave is preferred; Chromium is the fallback).
2. Exercise the authenticated loopback HTTP server and real Chromium dashboard
   interactions.
3. Run live PostgreSQL worker, Control operation, and project-authorization
   integration tests. Each test creates and removes its own random schema; the
   configured application schema is not migrated or dropped.
4. Run the actual PostgreSQL → WorkerService → Hermes → persisted-result path,
   then repeat it for OMP. These are native harness executions, not mocks.

The script temporarily enables the live integration flags and restores their
previous process-environment values when it exits. Native harness tests have
bounded per-harness timeouts and request cancellation before failing. Keep the
configured local PostgreSQL service and both native harness installations
available before running it. The browser fixture tests do not need live
PostgreSQL or model calls; the final stages do.

A successful run is the target-machine acceptance evidence for this milestone.
GitHub Windows CI remains a separate cross-version regression gate and does not
claim that the user's local database or configured harnesses were exercised.

### Recorded M35.6 acceptance evidence (2026-12-25)

The target-machine gates were executed as separate commands for this acceptance
record; the consolidated script above was not run as one uninterrupted command:

- Browser/API acceptance: **11 passed** with the installed Brave executable.
- Live PostgreSQL worker, Control operation, and project-authorization modules:
  **30 passed, 3 skipped**. The skipped opt-in cases were subsequently exercised
  separately where required.
- Real Hermes worker dispatch with a persisted PostgreSQL result: **1 passed**.
- Sequential real Hermes session reuse: **1 passed**.
- Detached-supervisor worker restart and recovery with real Hermes: **1 passed
  in 192.89s**. The replacement worker reattached to the existing execution and
  completed terminal reconciliation without duplicate dispatch.
- Windows CI [run #100](https://github.com/Macilvoy/frankenstein/actions/runs/51800271803)
  passed the complete regression suite and acceptance-script syntax validation
  on Python 3.12 and 3.13. CI disables live PostgreSQL/model execution; it is not
  represented as target-machine integration evidence.


## Worker recovery diagnosis from the CLI

Worker health can be inspected without starting the application runtime:

```powershell
frank worker status --worker-id frankenstein-worker-01
frank worker diagnose --worker-id frankenstein-worker-01
frank worker diagnose --worker-id frankenstein-worker-01 --json
```

The commands read the cross-process status snapshot only. They distinguish
process liveness, stale heartbeat, service state, active-execution health,
and task-scoped recovery outcomes. The text output includes a conservative
recommended action; JSON is intended for scripts. A warning or degraded
diagnostic returns a nonzero exit code. These are advisory observations, not
authority to stop native processes, release leases, or redispatch tasks.


## Waiting for graceful worker shutdown

The default stop command remains non-blocking and only requests a graceful
shutdown. Add `--wait` when the calling script or operator needs confirmation
that the worker has actually drained and exited:

```powershell
frank worker stop --worker-id frankenstein-worker-01 --wait
frank worker stop --worker-id frankenstein-worker-01 --wait --timeout 120 --poll-interval 1
```

The default wait deadline is 60 seconds and the polling interval is 0.5
seconds. A successful result requires all three facts from the status channel:
the service published `stopped`, `can_exit=true`, and the worker process is
no longer alive. A failed service, stale/missing/invalid status, unclean
process exit, or timeout returns a nonzero exit code. Timeout does not kill
the worker; it may still be draining native executions. Inspect
`frank worker diagnose` and preserve task/attempt evidence before taking
further action.


## Waiting for scheduled worker readiness

The default `frank worker start` enables the owned scheduled task and requests
an immediate launch, then returns. Add `--wait` when a script needs to know
that the worker completed initialization:

```powershell
frank worker start --worker-id frankenstein-worker-01 --wait
frank worker start --worker-id frankenstein-worker-01 --wait --timeout 120 --poll-interval 1
```

The CLI captures the previous PID and worker start timestamp before launching. If the status file still describes that previous generation (including a failed or stopped process), the wait allows Task Scheduler's asynchronous replacement to publish its new identity before classifying the launch. An already-live, ready worker can satisfy the wait without requiring a new process.

The wait deadline defaults to 60 seconds and polling to 0.5 seconds. Success
requires a fresh status heartbeat, a live process, service state `running`,
and `ready=true`. A failed service, stale or malformed status, early process
exit, or timeout returns nonzero. The observer does not restart, stop, or
terminate the scheduled task. A timeout means readiness was not confirmed
within the deadline; inspect `frank worker diagnose` and
`frank worker scheduled-status` before deciding what to do next.
