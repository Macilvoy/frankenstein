# Independent Worker Service

**Status:** The local foreground worker, application-runtime factory,
signal-aware host, CLI controls, task authorization, on-demand lifecycle,
bounded recovery, and native Hermes/OMP worker execution are implemented and
verified. The default execution path uses native harness adapters and does not
require a detached supervisor or platform-specific worker service. Persistent
worker operation and same-user Windows Task Scheduler integration are optional
deployment features, not prerequisites for local execution.

The shared worker and execution coordinator use platform-neutral contracts.
Optional execution providers are injected behind `HarnessExecutionProvider`;
platform-specific process management stays outside the worker and harness
adapters. The detached Windows supervisor is an experimental opt-in provider,
not the default execution path. Target-Windows worker-kill/replacement
acceptance has passed for both Hermes and OMP; see the acceptance record below.
See `EXECUTION_PROVIDER_BOUNDARY.md` and `ROADMAP.md`.

`WorkerService` is the long-lived process boundary for executing prepared tasks independently of a CLI or dashboard session.

## Current priority

The real PostgreSQL worker-to-native-harness path has been verified for both
Hermes and Oh My Pi. The ordinary local path remains process-local and does
not require the optional detached Windows supervisor. The M31 detached
Windows supervisor remains experimental opt-in infrastructure; worker-kill/
replacement reattachment acceptance has passed on the target machine for both
Hermes and OMP. These results do not make the supervisor a normal-execution
dependency or change the default process-local path.

The worker and execution coordinator persist and consume adapter-declared
recovery capabilities through a platform-neutral contract. Shared recovery
selection does not branch on harness or operating system; provider-specific
identity checks remain inside the configured provider. Adapters without the
required capability remain uncertain and are not silently redispatched.

The optional M31 detached Windows supervisor has passed the native worker-kill/
replacement acceptance with both Hermes/Qwen4 and OMP/Qwen4 on the target
machine. This verifies that opt-in provider path only; it does not change the
default process-local path or make the supervisor a normal-execution dependency.

The PostgreSQL execution-result and execution-artifact repositories use the same
credential connection boundary as task and worker operations. Their five
operation identifiers must be explicitly allowed in both the local database
operation registry and every exact-match layer in
`config/credential-authorization-policy.json` (user, project, task, and
harness). The policy regression test verifies all four layers; adding an
operation only to the code-level registry is insufficient and correctly fails
closed during credential resolution.

The native-session affinity repository follows the same rule. Its four
operations (`native_session_affinity.reserve`, `.record`, `.finish`, and
`.get`) are registered in the local database operation allowlist and in all
four exact-match credential policy layers.

Use the foreground worker host for ordinary local execution. Same-user Windows
Task Scheduler integration is an optional deployment feature; neither it nor
the experimental detached supervisor is required for normal operation. Do not
block local execution on SCM service installation, broker IPC, or managed
credential delivery. The target-Windows real-harness worker path has been
verified separately for Hermes and OMP; see the acceptance record below.

## Ownership

- `ApplicationRuntime` composes the shared database, authorization, context and harness services.
- `HarnessWorker` owns task claims, authorization rechecks, leases, checkpoints and execution reconciliation.
- `WorkerService` owns the process supervision loop, readiness state, bounded recovery batches, concurrency limit, backoff and graceful drain.
- Harness adapters retain their native execution loops. The service never launches a replacement execution when persisted dispatch state is ambiguous.

## Default execution request construction

`ApplicationRuntime.create_harness_worker()` and
`create_worker_service()` can now use the built-in
`TaskExecutionRequestFactory` when no custom factory is supplied. The
factory converts the persisted task request, assigned attempt, verified
Context Engine result, and durable `task_analysis.proposed` /
`task_analysis.approved` events into a `HarnessExecutionRequest`.

The factory verifies that the approval belongs to the current task request,
requires a complete persisted role/model/harness assignment, carries the
approved task type, required capabilities and acceptance criteria into the
execution prompt, and includes prepared context. For project tasks it pins
the request to the verified checkout returned by the Context Engine and
resolves the working directory through the trusted project-location registry.
The worker passes the same durable events into context preparation so
approved criteria and capabilities can guide retrieval. Recovery rebuilds
context from the same approval evidence.

A custom request factory remains supported for deployments that need
specialized prompt construction. Managed credential delivery is not part of
this default factory and remains disabled until its broker and output
protections are independently verified.

## Host lifecycle

1. Start required environment services and construct `ApplicationRuntime`.
2. Create a worker service with a stable worker ID and a request factory. The runtime factory starts and verifies configured required services (including PostgreSQL when orchestration is enabled) before returning the service.
3. Run `frank worker run --worker-id <stable-id>` in a dedicated foreground process, or embed `WorkerHost` around the service. The CLI defaults to on-demand mode and exits after ten seconds with no active execution or newly claimed work; use `--idle-timeout SECONDS` to tune this or `--persistent` to opt into an always-running worker. The host starts the service, reports readiness, and runs the supervisor loop on a dedicated thread.
4. Ctrl+C / SIGTERM only sets a host stop event; the main thread then calls `request_shutdown()`. The service stops accepting new work and continues polling active sessions until they are terminal.
5. The host restores prior signal handlers and returns only after the supervisor thread exits. Close `ApplicationRuntime` only after the service reports `state="stopped"` and `can_exit=true`.
6. `frank worker run` loads a deployment-owned policy from
   `config/task-authorization-policy.json` by default; use
   `--authorization-policy PATH` to select another file. The configured
   worker ID must exactly match `--worker-id`. The policy explicitly
   classifies opaque requirement IDs as satisfied, approval-required, or
   denied. Unclassified requirements are UNKNOWN and block dispatch.
7. The JSON policy identity is a deployment configuration binding, not
   cryptographic OS/user authentication. Protect the policy file and its
   parent directories with restrictive filesystem ACLs. External identity
   attestation and managed policy distribution remain future work.
8. Tasks may declare requirements using repeatable
   `frank task submit ... --authorization-requirement REQUIREMENT`.
   Requirements classified as approval-required need separate durable
   `authorization.approved` evidence; task-analysis approval alone is not
   a substitute. Use `frank task authorize approve|reject|revoke` to manage
   this separate execution-authorization evidence. The CLI derives the
   requirement set and policy-context fingerprint from the pending durable
   approval request rather than accepting caller-supplied fingerprints.

`run_once()` is available for embedding in an external scheduler or deterministic tests. Do not call it concurrently to create additional worker capacity; configure `max_active_executions` instead.

## Detached supervisor terminal-ACK startup recovery

For deployments using detached Windows Hermes/OMP supervisors, construct the
recovery component from the installer-verified deployment configuration with
create_installed_supervisor_ack_recovery(...), then pass its recover_pending
method to WorkerService(startup_recovery=...). The recovery callback runs
synchronously before the service becomes ready or can claim/dispatch work.
Each pending row is independently checked against the finalized current task
and attempt, trusted root attestation, DPAPI-protected capability, authenticated
manifest, and supervisor process creation identity. Only then is the existing
execution-scoped IPC endpoint acknowledged. Recovery never launches a
replacement harness or supervisor. Failures remain pending and are reported
as deferred in the recovery report; operators should inspect unresolved rows
rather than clearing them manually.

The factory is an explicit composition seam, not an implicit global default.
A deployment must wire it into the WorkerService constructor. A process that
does not configure startup_recovery does not perform detached-supervisor
outbox recovery and must not be treated as restart-recovery enabled.

For an installed detached-supervisor worker, pass the explicitly composed
`build_windows_supervisor_harness_registry(...)` result as
`harness_registry` to `create_application()`. The application factory now
accepts that registry and uses it for the execution coordinator; it continues
to use the ordinary registry when the argument is omitted. Bind Hermes and OMP
launch providers to the same verified deployment and worker identity, and
supply durable output persistence factories. Separately construct
`create_installed_supervisor_ack_recovery(deployment=...)` from the same
installer-verified deployment object and pass its `recover_pending` method
as `startup_recovery` to `ApplicationRuntime.create_worker_service()`.
Neither detached execution nor restart recovery is enabled implicitly.

The application factory exposes the same explicit barrier: callers may
supply `startup_recovery` to `ApplicationRuntime.create_worker_service()`,
which forwards it unchanged to `WorkerService`. For detached Windows
supervisors, construct the callback from the installer-verified deployment
configuration with `create_installed_supervisor_ack_recovery()`. This keeps
the worker CLI's default behavior unchanged while making the supported
application composition path capable of enforcing recovery-before-readiness.

## Detached supervisor live-reconnect startup

For Hermes/OMP adapters that use detached Windows supervisors, create a trusted
live reconnect provider with
`create_installed_supervisor_live_reconnect_provider(deployment=...)` and
pass it as the matching `hermes_reconnect_provider` and/or
`omp_reconnect_provider` to `build_windows_supervisor_harness_registry(...)`.
The provider is opt-in and never launches a process. The adapter advertises
`LIVE_PROCESS_REATTACHMENT` only when this provider is explicitly configured.
Its persistence factory must return a durable output-store object exposing
both `next_sequence` and `output_bytes()`; a callback-only writer is rejected
for restart restoration.

For an installed worker, the supported composition helper is
`build_installed_windows_supervisor_worker_composition(...)`. It binds both
harness launch providers, both durable PostgreSQL output-store factories, one
shared live-reconnect provider, and the terminal-ACK recovery callback to the
same `DatabaseRuntime`, verified deployment object, worker ID, and selected
root. The supervisor process is launched with the current Python interpreter
and `integrations.windows_supervisor_entrypoint`. Prepared credentials remain
rejected until a deployment supplies an explicitly authorized credential
transfer and matching redaction-material provider.

The CLI can now opt into this composition without changing the default
registry. Supply all installer trust anchors to both `worker install` and
`worker run`:

```powershell
frank worker install --worker-id <worker-id> --authorization-policy <policy.json> `
  --supervisor-deployment-config <absolute-path> --supervisor-root-id <root-id> `
  --supervisor-trusted-directory-volume-serial <volume-serial> `
  --supervisor-trusted-directory-file-index <directory-file-index> `
  --supervisor-trusted-directory-dacl-sddl "<expected-parent-DACL-SDDL>" `
  --supervisor-trusted-file-dacl-sddl "<expected-config-file-DACL-SDDL>"

frank worker run --worker-id <worker-id> --persistent --authorization-policy <policy.json> `
  --supervisor-deployment-config <absolute-path> --supervisor-root-id <root-id> `
  --supervisor-trusted-directory-volume-serial <volume-serial> `
  --supervisor-trusted-directory-file-index <directory-file-index> `
  --supervisor-trusted-directory-dacl-sddl "<expected-parent-DACL-SDDL>" `
  --supervisor-trusted-file-dacl-sddl "<expected-config-file-DACL-SDDL>"
```

The install command first verifies the deployment file and selected root against
those anchors, then persists the arguments in the same-user Task Scheduler
definition; `worker start` launches that exact definition. The worker repeats
the same verification at every startup. The run command
opens the config directory by handle, verifies its identity and protected
DACL, opens the config file relative to that handle, and verifies its file
DACL before parsing the strict deployment JSON. The supplied identity and
DACL values must come from the trusted installation record; do not derive
expected values from the candidate config directory at runtime. Protect the
Task Scheduler definition and the source of these arguments as deployment
configuration.

The CLI passes the resulting registry into `create_application` through a
database-bound registry factory. It also wires the same composition's
terminal-ACK recovery callback into `ApplicationRuntime.create_worker_service`
with `recover_before_ready=True`. The service drains pending terminal ACK
intents first, then performs a bounded live-execution recovery scan,
reconstructing each task request, authenticating the existing supervisor, and
restoring its committed output cursor before it reports ready. Recovery never
calls adapter `start()`. A failed reconnect leaves the service unready and
the lease/evidence intact for a later retry. The scan is bounded by both
`max_recoveries_per_cycle` and `max_active_executions`; remaining work is
recovered in subsequent cycles before new dispatch can use available capacity.

## Recovery and failure behavior

- Startup does not claim new work. When `recover_before_ready=True`, configured recovery sessions are restored before readiness; otherwise the first supervision cycle attempts recovery before dispatch.
- Recovery work is capped by `max_recoveries_per_cycle`; active work is capped by `max_active_executions`.
- Recovery support is an explicit adapter contract: `LIVE_PROCESS_REATTACHMENT` and `TERMINAL_STATE_RECONCILIATION`. The worker checks the required capability before polling or finalizing a recovered execution; undeclared or invalid capabilities fail closed.
- PostgreSQL candidate discovery and lease acquisition use the adapter-declared recovery capabilities persisted with each attempt. Running executions require `live_process_reattachment`; terminal executions awaiting reconciliation require `terminal_state_reconciliation`. The shared query does not inspect harness IDs, operating-system names, or provider-specific metadata. The configured adapter/provider validates its own persisted identity after selection.
- Reattachment continues to use the worker's current authorization and adapter-specific identity checks. The service does not weaken those checks or add adapter recovery support.
- A task-scoped `HarnessWorkerError` during recovery is recorded as a deferred recovery and does not abort polling or dispatch for unrelated work. The worker retains its lease/evidence; infrastructure exceptions still consume the service failure budget. Inspect `recovery_deferred`, `deferred_recoveries`, and `last_recovery_error` in the service snapshot.
- Each supervision poll checks pending task controls before native status polling and forwards cancellation to the adapter. Cancellation remains pending until the native execution reaches a terminal state; pause remains cooperative and does not claim to suspend the native process.
- Transient supervision failures use bounded exponential backoff. After `max_consecutive_failures`, the service enters `failed`, stops accepting work and exits its loop. It does not release active leases or terminate native processes; those remain subject to durable lease expiry and the existing recovery/reconciliation rules.
- A failed service is not a successful graceful drain. Inspect its health snapshot and persisted task/attempt state before treating the deployment as healthy.

## Safe task result summary

```powershell
.\\.venv\\Scripts\\frank.exe task result <task-id>
```

The command authorizes the task through the orchestration service and displays
persisted task/attempt outcome, harness/model assignment, timestamps, failure
category, and separately stored terminal output. Attempt metadata, native
paths, diagnostics, and arbitrary artifact contents are never used as result
sources. When managed credentials are supplied, the coordinator registers
their values with an execution-scoped redactor before dispatch and applies a
second redaction pass to every returned output before persistence or return to
the worker. Redaction failure or oversized output fails closed and persists a failure
marker on the attempt, so a restarted coordinator cannot fall back to raw
output. Any adapter that enables managed credential delivery must also redact
its durable output stream before writing it. Codex has this capture hook, but
managed credential delivery remains disabled until its isolation is verified.
Artifact discovery and retrieval remain blocked pending separate path
validation and artifact-specific authorization.

## Task progress inspection

The CLI exposes a read-only progress view backed by the shared
`OrchestrationService` boundary:

```powershell
.\.venv\Scripts\frank.exe task progress <task-id>
.\.venv\Scripts\frank.exe task progress <task-id> --event-limit 50
```

The service authorizes the task (including registered project/checkout
scope) before reading its persisted attempt and append-only event records.
The view reports task state, attempt-state counts, assigned harness/model,
last activity, and a bounded recent event window. It does not poll or mutate
a native harness, expose execution output, or claim a percentage complete.
The event count shown is the number of events in the requested recent window,
not a lifetime total.

## Cross-process worker health and status

The worker publishes an atomic JSON status record under the per-user state
directory:

- Windows: `%LOCALAPPDATA%\Frankenstein\workers`
- macOS: `~/Library/Application Support/Frankenstein/workers`
- Linux: `$XDG_STATE_HOME/frankenstein/workers` (default
  `~/.local/state/frankenstein/workers`)

The filename is a SHA-256 digest of the worker ID. A process holds an
exclusive OS lock for that identity for its lifetime, preventing two
instances from publishing under the same worker ID. Updates use a temporary
file and atomic replacement. On POSIX, the directory and status record use
restrictive permissions.

The record includes the worker ID, PID, process start time, last update time,
service snapshot, and worker health snapshot. The host refreshes it every five seconds. Query it from another terminal without starting the application
runtime or connecting to PostgreSQL:

```powershell
.\.venv\Scripts\frank.exe worker status --worker-id worker-main
```

A heartbeat older than fifteen seconds or a PID that no longer exists is reported
as stale and returns a nonzero exit code. A failed worker also returns a
nonzero exit code. A stopped worker remains visible as a terminal record.
Status is operational telemetry only: it is not authoritative task state,
an authorization decision, or an external identity attestation. A live PID
with a stale heartbeat may indicate a blocked worker; investigate rather than
automatically terminating it.

## Cross-process graceful stop requests

A same-user operator can request a graceful stop without sending an OS signal
to the worker process:

```powershell
.\.venv\Scripts\frank.exe worker stop --worker-id worker-main
```

The command verifies that the worker has a live PID and a fresh heartbeat,
then atomically writes a one-shot control request beside the status record.
The worker host consumes that request and calls the same graceful shutdown
barrier used by Ctrl+C/SIGTERM. The service stops claiming new work and drains
active executions; the control command never terminates a process or native
harness directly. Stale requests are cleared when a worker acquires its
identity lease before startup. The control file is separate from status
telemetry and is scoped to the same local user profile.

This control channel is an operator convenience, not an authentication
boundary against other processes running as the same OS user. Malformed
requests fail closed and cause the worker to begin shutdown rather than
continue accepting work.

## Windows Task Scheduler integration

Register a same-user scheduled worker from an elevated terminal only if your
deployment requires elevation; the task itself is always configured to run
with the current user's least-privilege interactive token:

```powershell
.\\.venv\\Scripts\\frank.exe worker install --worker-id worker-main
.\\.venv\\Scripts\\frank.exe worker start --worker-id worker-main
.\\.venv\\Scripts\\frank.exe worker scheduled-status --worker-id worker-main
```

Installation creates a deterministic root-level Task Scheduler entry for the
worker identity. This is an explicit opt-in to persistent background operation.
It runs at that user's logon and can also be started on demand. The task uses `InteractiveToken`, `LeastPrivilege`, ignores duplicate
instances, has no execution time limit, and retries an unexpected nonzero
worker exit up to three times at one-minute intervals. It does not store a
password, run under SYSTEM, or run when that user has no interactive logon
token. A normal logoff/logon cycle is the supported startup boundary.

The scheduled action invokes the installed `frank.exe` (or the active Python
interpreter with `core.cli` when invoked from a source checkout) in explicit
`--persistent` mode, with the selected deployment authorization-policy path
and repository working directory. The worker still acquires its normal identity lock, validates the
policy's worker ID, publishes status, and uses the existing graceful drain.
Task Scheduler's `IgnoreNew` policy and the worker's OS lock both prevent
duplicate instances.

Use `worker stop` for graceful shutdown; do not use Task Scheduler's forced
End operation. Remove the registration only after the worker has exited:

```powershell
.\.venv\Scripts\frank.exe worker stop --worker-id worker-main
.\\.venv\\Scripts\\frank.exe worker status --worker-id worker-main
.\.venv\Scripts\frank.exe worker uninstall --worker-id worker-main
```

Uninstall refuses to remove the task while the worker PID is still alive and
refuses to overwrite/delete a task whose ownership description does not match
the Frankenstein worker identity. The task definition is operational
configuration, not external identity attestation. Protect the executable,
working directory, policy file, and parent directories with appropriate
filesystem ACLs. Target-machine installation, scheduled start, sustained worker health,
graceful stop, uninstall, and restart after abnormal worker exit are verified
on the target Windows machine (M28.24).

## Lease-expiry recovery of live native executions

Every worker poll renews the task lease before reading task controls or polling
the native execution. If the lease has expired or ownership has changed, the
worker must not continue using the stale lease and must not start a replacement
native process. It asks the normal task-scoped recovery path to reacquire the
same task/attempt under a fresh lease and to authenticate/reattach the existing
native execution using its persisted adapter identity. The replacement session
then resumes the ordinary heartbeat, control-delivery, and poll path.

A recovery result is accepted only when both task ID and attempt ID match the
session that lost its lease. A missing recovery result is accepted only when
the exact current attempt is already durably terminal and finalized; only then
may the terminal completion-acknowledgement retry proceed. Failed or ambiguous
reattachment retains the execution evidence and fails closed. It never creates
a new attempt, redispatches the harness, releases an active lease, or treats
lease expiry as proof that the native process has stopped.

This applies after long worker outages as well as ordinary lease expiry: the
database lease is a time-bounded ownership claim, while the persisted
task/attempt and adapter recovery identity remain the source of truth for
whether an existing native execution can safely be reattached. Adapters that
do not declare live-process reattachment remain manual-reconciliation cases.

## Bounded graceful-shutdown reporting

`frank worker run` accepts `--shutdown-timeout SECONDS` (default 60). This is an
operational grace-period threshold, not a process-kill deadline. Once a stop
signal has initiated the worker shutdown barrier, the host measures elapsed
drain time. If the threshold is crossed, it emits a shutdown-overdue diagnostic
and continues supervising the worker until active executions are terminal and
the service exits. `WorkerHostResult.shutdown_overdue` and
`shutdown_elapsed_seconds` expose the outcome to embedded callers.

The host deliberately does not terminate its supervisor thread or native
harness processes at the threshold. Doing so could abandon live executions,
invalidate runtime ownership, or leave detached native processes without
reliable recovery (notably for Hermes and OMP). Operators should treat an
overdue message as an alert requiring investigation; it does not imply that
the worker is safe to kill. The threshold is evaluated by the host's polling
loop and is not a hard real-time bound on signal handling or process exit.

## Persisted execution output

Process and Codex adapters already redact credential-bearing output
streams before durable capture when a prepared delivery is supplied, and
discard captured data if that redaction fails. The coordinator adds a second
execution-scoped redaction pass to the returned result before persistence or
return to its caller. It retains only the redactor for the lifetime of the
active execution and aborts it after terminal persistence. Oversized or
unredactable output fails closed. This defense-in-depth path is covered even
though managed credential delivery remains disabled by adapter capability
flags until model-isolation guarantees are verified.

Frankenstein stores the resulting text in a dedicated
frank_execution_results table, separate from attempt metadata and lifecycle
events, with a one-megabyte bound per attempt. The result row is written only
after the attempt reaches a terminal state and is retried on subsequent
terminal polls if persistence previously failed.

frank task result obtains results through the task-authorized result service
and prints only the separately stored output. It never reads native output
paths or trusts adapter metadata as a result source. An optional bounded
artifact contract and Codex per-execution source now exist; artifacts remain
unavailable through the CLI until durable task/attempt registration,
artifact-specific authorization, and bounded retrieval are implemented.
See `TASK_ARTIFACTS.md`.

## On-demand default and persistent opt-in

Ordinary `frank` commands do not start a worker. Task submission and
preparation remain durable, explicit operations; they do not dispatch work.
When an operator runs `frank worker run`, the default ten-second idle timeout
allows queued READY work and recoverable executions to be processed, then
closes the claim gate and gracefully exits after the worker has no active
sessions. Long-running native executions keep the process alive until they
reach a terminal state. `--idle-timeout SECONDS` changes the idle window;
`--persistent` disables idle exit. The Task Scheduler adapter uses persistent
mode because its registration is an explicit request for background operation.

To stop an existing Windows logon/watchdog registration from starting the
worker automatically, gracefully stop any live worker and uninstall its task:

```powershell
.\.venv\Scripts\frank.exe worker stop --worker-id worker-main
.\.venv\Scripts\frank.exe worker uninstall --worker-id worker-main
```

Uninstalling the scheduled task does not remove Frankenstein or disable
manual `frank worker run` use.

## Scope

The foreground host, `frank worker run`, `frank worker status`, and
`frank worker stop` provide a usable process boundary for manual supervision.
The Windows Task Scheduler adapter adds same-user logon startup and bounded
restart-on-failure registration. Target-machine installation, start,
sustained idle operation, graceful stop, and uninstall are verified;
automatic restart after abnormal exit was verified in M28.24 on the target Windows machine.
No Windows service, daemon, container definition, HTTP control API, or
dashboard is provided. The CLI now loads an explicit deployment-owned task
policy; missing, invalid, mismatched, or unclassified policy decisions fail
closed. The policy file identity is a local deployment binding, not external
authentication.
## Opt-in deployment verification

The normal unit suite deliberately does not connect to the configured PostgreSQL
instance or launch an installed model harness. Run the live checks explicitly
from the repository root in PowerShell:

```powershell
$env:FRANKENSTEIN_POSTGRES_INTEGRATION = "1"
.venv\Scripts\python.exe -m pytest -q tests\test_live_postgres_worker_integration.py tests\test_live_postgres_project_authorization_integration.py
```

The PostgreSQL integration fixtures use randomly generated disposable schemas,
apply the repository migrations there, and drop only those schemas during
cleanup. They retain the configured credential resolver and connection factory.
The worker integration suite exercises real PostgreSQL transactions through
ApplicationRuntime, WorkerService, trusted HarnessWorker, and
HarnessExecutionCoordinator, using a deterministic adapter. It covers
satisfied policy, durable approval, denial, revocation, policy-context changes,
lease ownership, and persisted attempt state. It does not launch a real model.

A separate opt-in native-harness check can exercise the complete PostgreSQL
worker-to-Hermes or OMP path. Set
`FRANKENSTEIN_REAL_HARNESS_INTEGRATION=1` and
`FRANKENSTEIN_REAL_HARNESS=hermes` (or `omp`) alongside the PostgreSQL
integration flag, then select `-k real_harness`. The selected native CLI
must be installed and configured with a working model provider. Hermes can take
several minutes to return even a short response on a slower model provider, so
its default completion timeout is 420 seconds; OMP receives a 660-second default to accommodate the configured Qwen provider's 5–9 minute response time.
Override either default with `FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS` (valid
range: 1–1800 seconds). Timeout still requests native cancellation and waits
for bounded terminal reconciliation before failing. This check persists the
redacted terminal output in `frank_execution_results`; it does not require an
Unsloth server unless the selected harness is configured to use one. The result
table is part of the repository's explicit table allowlist.

Target-Windows verification (2026-12-22): both native-harness variants passed.
The Hermes run completed in 422.96 seconds (`1 passed, 10 deselected`); the
OMP run completed in 165.13 seconds (`1 passed, 10 deselected`). Each run
exercised native harness execution through the worker, terminal task/attempt
state, and persisted marker-bearing execution output. This verifies the
single-task worker-to-harness path for both harnesses; it does not establish
cross-task native process/session reuse, production IPC mediation, or
helper-process policy.

The installed Hermes/OMP process smoke test is separate:

```powershell
.venv\Scripts\python.exe scripts\test_live_process_adapters.py
```

That diagnostic invokes the installed harness CLIs with a constrained
one-shot marker prompt and records artifacts/coordinator_diagnostic.json.
It tests the native process adapters and execution coordinator using an
in-memory attempt repository; it is not a PostgreSQL or authorization-worker
integration test. Do not treat either check as a substitute for the other.


## Native harness session continuity

M29 verified one-shot native execution for Hermes and OMP. M30 changes
each adapter invocation to one native CLI turn while preserving conversation
identity through the harness's saved-session API. It does not keep an
interactive CLI process alive and does not claim process restart recovery.

The adapter-level session protocol is:

- Hermes supports `hermes chat -q PROMPT --format stream-json` for a
  newline-delimited event stream. The `system` initialization event and
  terminal `result` record both carry `session_id`; the terminal record
  also carries the turn exit code. Diagnostics and the human-readable
  `session_id:` line are sent to stderr. A later invocation resumes that
  conversation with `--resume SESSION_ID`. The structured stream requires
  query mode; do not combine it with the legacy `-z` one-shot interface.
- Oh My Pi supports `--session-id UUID` to open an existing saved session
  or create one under that stable lowercase UUID. Its `--print` mode remains
  a single process/turn by default, but the saved conversation can be reopened
  by supplying the same ID on a later invocation. This is saved-session
  continuity, not a persistent CLI process.
- Session affinity must be explicit and isolated by project, checkout,
  harness, model, and role. Never use a global `latest` session selector.
- A session must not be shared by concurrent executions. The worker must
  serialize work per affinity key or allocate separate native sessions.
- OMP now creates or validates a lowercase UUID and passes it through
  `--session-id`; the returned execution exposes that ID immediately.
- Hermes now invokes query mode with `--format stream-json`, extracts the
  session ID only from structured `system` / `result` events, and exposes it
  in terminal result metadata. A subsequent invocation can pass that ID via
  `--resume`; human-readable output is not scraped.
- Migration 007 plus migration 008 and `NativeSessionAffinityRepository` now provide a
  durable opt-in affinity store. The scope digest includes the explicit
  affinity key plus project, checkout, harness, model, and role; the raw
  affinity key is not stored. Reservations are exclusive and idempotent for
  the same worker/task/attempt. A confirmed terminal turn releases the
  reservation for reuse; an unconfirmed finish quarantines it as
  `uncertain`, and no timeout or worker restart silently makes it reusable.
- Worker dispatch now opts in only when request metadata contains an
  explicit `native_session_affinity_key`. The default task request factory
  exposes this as an optional constructor setting; it is unset by default.
  Before dispatch, the worker reserves the scoped affinity and injects an
  existing native session ID into the adapter request. The raw key is removed
  before the harness is called; only the SHA-256 scope digest is persisted
  with dispatch intent and confirmed execution metadata.
- On terminal polling or terminal recovery reconciliation, the worker records
  the adapter's native session ID and releases the reservation only after task
  finalization/control acknowledgement succeeds. Missing IDs and ambiguous
  dispatch outcomes remain quarantined. The worker's stable ID is part of
  reservation ownership, so automatic recovery must use the same configured
  worker identity.
- `NativeSessionAffinityRepository.reconcile_for_scope()` provides an
  explicit compare-and-set operator reconciliation path for uncertain rows.
  The operator must supply the observed session ID, choose `reuse` only
  after independently verifying the native session, or choose `discard`
  to clear it, and provide an identity and reason. Migration 009 records the
  reconciliation actor, reason, and timestamp.
- Live PostgreSQL tests now exercise the worker reservation/finalization path
  across two sequential task IDs and both explicit reconciliation decisions.
  Requests without an explicit affinity key continue to use one-shot behavior.
  Actual multi-turn Hermes/OMP end-to-end continuity and worker-process restart
  recovery still require runtime verification.
- Keep one-shot execution as a fallback when the installed harness version
  does not expose the required session interface. Do not silently claim reuse.
- Verify two sequential tasks with the same affinity reuse the same native
  session, while different projects/checkouts/roles/models remain isolated.
  Also verify worker restart behavior and ensure a failed/ambiguous dispatch
  cannot attach a later task to an uncertain session.

The adapter-level CLI contract is implemented but has not yet been
verified against the installed harnesses. The target machine's installed help
output confirmed the required Hermes `--format stream-json` / `--resume`
options and OMP `--session-id` / `--print` options. The documented Hermes
stream contract uses JSONL records with `system.session_id` and
`result.session_id`; the adapter captures the ID from the structured event.
Durable affinity and concurrency-safe lifecycle management are now
implemented, including audited reconciliation and sequential worker-level
PostgreSQL coverage. The opt-in target-Windows two-task test passed for both
Hermes (487.90 seconds) and OMP (32.34 seconds): each second task received the
first task's native session ID and recalled a random token from the same
conversation.

Restart safety now has an explicit, opt-in detached Windows supervisor
path for Hermes and OMP. When the deployment-bound launch provider, live
reconnect provider, and durable output store are supplied through
`build_windows_supervisor_harness_registry(...)`, those adapters advertise
live-process reattachment and can restore an authenticated existing
supervisor without launching a second harness. The ordinary default registry
still uses process-local adapters and does not gain this capability.

The code-level recovery path and live PostgreSQL lease eligibility have
passed focused regression suites, including negative manifest-identity and
PID-reuse checks. Native target-Windows restart acceptance now passes for
Hermes: the worker is terminated while the detached execution remains active,
and a replacement worker reconnects to the same supervisor and durable output
cursor without redispatch, then completes task finalization and terminal ACK.
At the time of this earlier M31 note, OMP's restart scenario had not yet
been exercised. Subsequent M35.6 target-Windows acceptance passed the
worker-kill/replacement recovery scenario for both Hermes and OMP. This does
not change the detached Windows provider's optional status or make it the
default path. Do not add harness-specific acceptance behavior to the generic
worker or coordinator.

The CLI integration is opt-in and fails closed: omitting the supervisor
deployment arguments retains the default process-local registry; supplying a
partial trust tuple is rejected. The detached provider remains opt-in; there is no plan to enable it
by default. Official references: Hermes CLI commands
(https://github.com/NousResearch/hermes-agent/blob/main/apps/docs/content/en/reference/cli-commands.md)
and Oh My Pi CLI reference
(https://github.com/can1357/oh-my-pi/blob/main/docs/cli-reference.md).

## Windows scheduled worker watchdog

The Windows task has two triggers: current-user logon and a repeating
one-minute time trigger (bounded to ten years). The time trigger is the
crash watchdog: `MultipleInstancesPolicy=IgnoreNew` prevents overlapping
worker instances while the worker is alive; after an abnormal process exit,
the next trigger can launch the configured worker again through the same
executable, worker ID, authorization-policy path, and working directory.

A graceful `frank worker stop` disables the owned scheduled task before
publishing the one-shot shutdown request. This prevents the watchdog or a
subsequent logon trigger from undoing an intentional stop. An explicit
`frank worker start` re-enables the task before requesting an immediate
launch. Reinstalling the task also restores its enabled state. The watchdog
does not kill an active process, does not infer native execution exit, and
does not itself prove that recovered harness work is safe to reattach.

The previous `RestartOnFailure` XML setting was removed because it did not
restart an action that Task Scheduler had successfully launched and that
later exited abnormally. The target-machine abnormal-exit exercise is the
acceptance test for this behavior; do not mark it complete based only on XML
inspection or mocked tests.


## M31 optional provider verification

On 2026-12-23, the opt-in native Windows acceptance test passed for the
configured Hermes/Qwen4 deployment (1 passed, 16 deselected; 562.86 seconds).
It verified durable output continuity, replacement-worker recovery of the
same execution, no redispatch, task/attempt completion, and terminal
acknowledgement. The test exposed missing `FILE_LIST_DIRECTORY` rights on
trusted directory handles; the Windows handle adapter was corrected and its
focused ACL/relative-open regression suite passed 70 tests in 0.68 seconds.

The original OMP launch/completion check did not include a restart test.
The later M35.6 target-Windows acceptance has since verified worker-kill/
replacement recovery for both Hermes and OMP. The detached Windows provider
remains optional; ordinary local execution continues to use the native
process adapters. See `EXECUTION_PROVIDER_BOUNDARY.md`.


## Worker-service duplicate-session safety

Each active task/attempt pair may have only one supervised session. If recovery
or dispatch returns an identity already present in the active-session registry,
the service refuses to overwrite the existing session. Duplicate recovery is
recorded as deferred while existing sessions continue to be polled; duplicate
new dispatch fails the current supervision cycle. Dispatch attempts are bounded
by the capacity available at the start of the dispatch phase, so a faulty
worker cannot spin indefinitely by repeatedly returning the same identity.
Recovery and dispatch counters are updated at the moment each session is
registered; a later poll or dispatch failure cannot erase evidence of work
already accepted in that cycle.


A duplicate recovery result is classified as a task-scoped deferred recovery
(`HarnessWorkerError`): the existing session is preserved, the recovery is
counted in the deferred-recovery diagnostics, and the service continues polling
already-supervised work. A duplicate result from new dispatch is a service
coordination failure and is not accepted as another active session.


## Recovery diagnostics

The service snapshot exposes the latest recovery outcome, UTC observation time,
exception category, and bounded authored diagnostic. A clean scan with no
recoverable execution does not erase a prior deferred-recovery reason; a
successful reattachment clears that transient error. These fields are
observational only and do not change lease, authorization, dispatch, or
reconciliation policy. See `../operations/WORKER_RECOVERY_DIAGNOSTICS.md` for
operator interpretation and safety guidance.


## Worker timing configuration

The supervision poll interval and maximum exponential-backoff interval must
both be numeric, positive, and finite. The maximum backoff must be greater
than or equal to the poll interval. NaN, positive/negative infinity, and
numeric values too large to represent as finite runtime intervals are rejected
during WorkerService construction, before the service can become ready or
perform claims, recovery, or polling. The optional idle timeout follows the
same positive-finite rule. Invalid timing is a configuration error, not a
runtime supervision failure.


## Target-Windows live PostgreSQL and Hermes acceptance — 2026-12-28

The user-reported target-machine checks establish the following distinct
boundaries:

- `frank.exe doctor` reported `postgresql: ready`. The diagnostic is
  read-only and independent of orchestration startup; it confirms the existing
  database service was healthy at the time of inspection.
- The opt-in live PostgreSQL worker integration suite, excluding real-harness
  cases, passed **14 tests**, with **1 skipped** and **2 deselected**, in
  **12.41 seconds**. The fixture applies migrations in an isolated test schema.
- The real Hermes worker execution/persistence acceptance passed **1 test**
  in **471.31 seconds** (16 deselected). A model-backed task was dispatched
  through WorkerService and its terminal result was persisted.
- The sequential native Hermes session-reuse acceptance passed **1 test**
  in **716.81 seconds** (16 deselected). Sequential worker tasks reused the
  native session.

These are user-reported Windows target-machine results, not hosted-CI tests.
They verify existing live PostgreSQL connectivity, worker dispatch, real
Hermes execution, result persistence, and sequential session continuity.
They do not verify automatic startup from a stopped PostgreSQL cluster,
stale-PID recovery, or Phase 7 benchmark quality/telemetry. Do not count the
14-test run as covering the two separately executed real-harness tests.

The detached-supervisor restart/replacement acceptance is separate: both
Hermes and OMP passed on 2026-12-23, as recorded in
[Windows Supervisor Bootstrap](WINDOWS_SUPERVISOR_BOOTSTRAP.md). Those results
remain specific to the provisioned Windows deployment and do not enable
detached supervision by default.
