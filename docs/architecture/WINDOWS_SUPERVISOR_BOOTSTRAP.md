# Windows Supervisor Bootstrap and Launch Ordering

## Status

Implemented and target-Windows verified for both supported native harnesses. The detached launcher/bootstrap transport, live reconnect provider, durable output restoration, terminal-ACK outbox recovery, and worker-kill/replacement path are implemented. Native Hermes/Qwen4 and OMP/Qwen4 restart acceptance both passed on 2026-12-23: after forced termination of the original worker, a replacement worker reattached to the existing supervisor, resumed durable output, observed successful task completion, and persisted terminal acknowledgement without redispatch. Detached supervision remains an explicit deployment opt-in; this acceptance does not enable it by default.

## Live reconnect boundary

`WindowsSupervisorLiveReconnectProvider` reloads the current running task/attempt identity, opens only the configured attested supervision root, retrieves the DPAPI-protected capability, authenticates the immutable manifest, verifies the supervisor PID creation time, and checks the remote endpoint is still live. It never launches a replacement process. The provider is wired into Hermes/OMP only through explicit registry composition; those adapters advertise `LIVE_PROCESS_REATTACHMENT` only when it is supplied. Restoration requires a durable output store exposing its committed cursor and accumulated bytes. `HarnessWorker.recover_next_execution()` rebuilds the request from verified task context and restores the adapter record before polling. `WorkerService(recover_before_ready=True)` runs a bounded recovery scan after terminal ACK outbox recovery and before readiness; a failed reconnect leaves the service unready.

## Goals

- Start one same-user supervisor process on demand for one execution.
- Keep the supervisor independent of the worker process lifetime.
- Ensure no native child can execute before its immutable identity manifest and recovery metadata are durable.
- Ensure a supervisor crash cannot leave an untracked child running.
- Keep command arguments, environment values, redaction material, and reconnect capability out of command lines, manifests, journals, task metadata, and logs.
- Reconcile only authenticated terminal journal state and a fully finalized redacted spool. Never infer success from process absence or a partial capture.

## Required launch protocol

The supervisor must receive its launch request over a one-shot inherited IPC channel, not through command-line arguments or a persisted request file. The detached process command line may contain only non-secret bootstrap selectors and inherited-handle values. The installed worker passes its active PostgreSQL schema as a non-secret bootstrap selector, so the supervisor writes reconciliation evidence to the same schema as the worker even when operating against an isolated schema. The channel must be explicitly allow-listed for inheritance, bounded, consumed once, and closed before the native harness child is created. The supervisor validates the complete request schema and rejects duplicate, unknown, or oversized fields. The worker must not report launch acceptance until the supervisor has acknowledged durable initialization.

The request carries the ephemeral command vector, working directory, child environment, task/attempt/execution identity, harness/worker identity, output quota, and the redaction context needed by the supervisor. These values remain in process memory and are never copied into the manifest or journal. The raw credential-delivery boundary remains disabled; this protocol is not authorization to pass managed credentials to a harness.

## Mandatory ordering

1. The worker validates task/attempt ownership and authorization before requesting a supervisor.
2. The worker starts a dedicated supervisor process with a single explicitly inherited bootstrap channel. No harness child is launched by the worker.
3. The supervisor validates the request, establishes its execution-scoped endpoint identity, generates a fresh 256-bit reconnect capability, and persists the DPAPI-protected capability under the verified supervision root.
4. The supervisor creates the native harness child **suspended**, with stdout/stderr redirected to supervisor-owned handles. It immediately assigns the process to a Job Object configured with kill-on-job-close and without breakaway. The supervisor retains the process, primary-thread, and Job Object handles.
5. While the child is still suspended, the supervisor inspects the process identity from the retained process handle, creates the bounded output spool, and writes the authenticated create-once manifest containing the now-known child PID, creation time, executable file identity, argv digest, task/attempt binding, endpoint, and spool path.
6. The supervisor appends and flushes the authenticated `starting` journal record. It starts output readers and the IPC service, then resumes the primary thread.
7. Only after successful resume does it append and flush the authenticated `running` journal transition. If resume or the transition fails, it terminates the child through the retained handle and records `uncertain` when possible. Failure to establish trustworthy state quarantines the execution; it is never reported as a normal completed run.
8. On child exit, the supervisor drains both output streams, finalizes and flushes the redacted spool footer, then appends and flushes the authenticated `terminal` journal transition. The worker independently commits its terminal task/attempt/result transaction before sending `ack_terminal`.
9. The supervisor exits only after the PostgreSQL reconciliation acknowledgement is durable. A worker disconnect does not end the supervisor or release the child.
10. After a supervisor crash, recovery authenticates the immutable manifest and complete journal chain, opens the spool relative to the retained trusted root, validates its footer, and reconciles against the current terminal task/attempt in PostgreSQL. An incomplete spool or nonterminal journal is quarantined, not resumed or acknowledged.

## Crash-safety rationale

The manifest schema includes the child PID and creation identity, so it cannot be written before process creation. Conversely, writing it after an ordinary running process has started creates an untracked-child crash window. Suspended creation resolves that ordering conflict: the child exists and has a stable inspectable identity, but cannot execute until the manifest and initial journal record are durable. The Job Object is assigned before resume and configured to terminate the child if the supervisor process exits unexpectedly, including a crash before manifest persistence. This requires a native launcher that retains the primary thread and Job Object handles; ordinary `subprocess.Popen` with `CREATE_NEW_PROCESS_GROUP` is not an equivalent guarantee.

A crash after resume but before the `running` journal transition may leave only a `starting` record. The Job Object prevents continued orphan execution if the supervisor process has died; recovery must treat the execution as uncertain unless a fully authenticated terminal journal and valid spool prove completion. A crash before spool finalization cannot be converted into a completed result.

### Slice 1 implementation status

`integrations/windows_supervisor_suspended_child.py` now provides `WindowsSuspendedChildProcess.create_suspended(...)`. Its native backend creates redirected stdout/stderr pipes, builds an explicit inherited-handle allow-list with `STARTUPINFOEX`, creates the child with `CREATE_SUSPENDED`, assigns it to a Job Object configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, and returns while the primary thread remains suspended. The caller must persist the immutable manifest and authenticated `starting` journal record before calling `resume()`. The child now exposes the runtime's `cancel()` contract through its retained process handle. `WindowsSupervisorExecutionRuntime` has an optional `on_started` launch barrier: it starts the output pump and reconnect service first, then invokes the hook before polling the child. The bootstrap host uses this hook to resume the child and append the authenticated `running` transition; a hook failure cancels the child and fails closed. The object retains process, primary-thread, and Job Object handles; `close()` closes the Job Object first and confirms process exit before releasing the remaining handles. Failure during assignment terminates the suspended process. This is now wired to the in-process runtime's explicit start barrier, but the host still has to persist the manifest and `starting` record before calling `run()`, and supply the callback that resumes and appends `running`. It is not yet a detached bootstrap transport or a complete lifecycle factory.

The new tests include deterministic ordering/cleanup coverage and opt-in native Windows checks that prove no output is produced before `resume()` and that closing the Job Object terminates a live child. Run them with `FRANKENSTEIN_RUN_WINDOWS_SUPERVISION_ROOT_TESTS=1` on the target Windows machine.

## Implementation slices and acceptance gates

1. **Native suspended child primitive:** create redirected pipes, create the child suspended, assign a kill-on-close Job Object before resume, retain process/thread/job handles, inspect identity from the owned handle, and provide terminate/resume/close semantics. Native Windows tests must prove the child does not execute before resume and is terminated when the owning Job Object closes.
2. **One-shot bootstrap transport:** start a distinct supervisor process with a restricted inherited-handle list; send one bounded launch request; validate peer/process identity and close the channel. Prove no request secrets appear in process command lines or durable files.
3. **Lifecycle composition:** wire root lease, capability store, manifest store, journal, spool, redactor, pipe service, child launcher, output pump, control plane, and PostgreSQL acknowledgement into one owner. Persist all preconditions before resuming the child.
4. **Failure and restart acceptance:** inject failures at each ordering boundary; verify no child executes before durable metadata, no orphan survives supervisor death, terminal recovery is idempotent, and incomplete output is quarantined. Then run the real Windows worker/supervisor restart test while Hermes and OMP are executing.

Until these gates pass, M31.2 must not advertise detached supervisor startup or process reattachment. The current verified recovery composition covers only completed executions whose journal and spool were already finalized.


### Slice 1.5 — runtime launch barrier

The suspended child implements `cancel()` as a retained-handle termination operation, satisfying the runtime child contract. `WindowsSupervisorExecutionRuntime(on_started=...)` starts capture and the reconnect IPC service before invoking the launch hook. The host can therefore make the critical transition explicit: persist manifest + `starting` journal record, start the runtime, then resume the child and append `running` from the hook. A hook exception triggers child cancellation and prevents the runtime from treating the execution as normally started. Focused tests verify ordering and fail-closed cancellation. This remains an injected composition seam; root provisioning, capability generation, stores, redaction, control-plane acknowledgement, and detached bootstrap are not automatically assembled by this runtime.


**Slice 1.5 verification (2026-12-22):** User-reported focused Windows run passed **13 tests in 1.04s** across the supervisor runtime and suspended-child suites. This verifies the runtime launch barrier and suspended-child contract on the target environment; it does not yet verify a complete persisted lifecycle or detached supervisor process.


### Slice 2 — composed execution lifecycle (implemented and target-Windows verified)

`integrations/windows_supervisor_lifecycle.py` adds `WindowsSupervisorExecutionLifecycle.from_trusted_root(...)`, which binds one execution to a caller-provisioned root lease and its attested directory/file DACL. It constructs the capability, manifest, journal, spool, and PostgreSQL reconciliation stores over that same retained root handle. For each execution it generates a fresh execution ID and 256-bit capability, persists the DPAPI-protected capability, creates the native child suspended, creates and verifies a new output spool file, initializes redaction-first capture, inspects process identity, persists the immutable manifest, and appends journal sequence 1 (`starting`).

Only after these durable prerequisites does it create the named-pipe service, output pump, and control plane. The runtime starts capture and IPC; its start hook resumes the child and appends sequence 2 (`running`). When the worker sends `ack_terminal` after its normal terminal task/attempt transaction, the callback verifies child exit and finalized capture, appends/reuses the terminal journal record, computes its authenticated envelope digest, and persists the idempotent PostgreSQL reconciliation row. The runtime returns only after that acknowledgement is confirmed. Failures before acknowledgement attempt to append `uncertain` from a nonterminal journal tail; incomplete capture is invalidated and never acknowledged. The host borrows, but does not close, the root lease.

The host also exposes completed-execution recovery using the stored DPAPI capability, authenticated manifest/journal, trusted spool store, and PostgreSQL reconciliation. It does not reattach to a live child. The detached one-shot bootstrap transport, launch-request handoff, worker-to-supervisor endpoint discovery, and real worker-restart acceptance remain separate gates. The focused lifecycle tests cover prerequisite ordering, the start barrier, terminal acknowledgement ordering, and fail-closed behavior when manifest persistence fails. The focused target-Windows regression run passed **38 tests in 1.37s** on 2026-12-22 across the lifecycle, runtime, suspended-child, reconciliation, and spool suites. This verifies the in-process composition; it does not verify a detached supervisor process or worker restart.


### Slice 3 — strict bootstrap message contract (implemented and target-Windows verified)

`integrations/windows_supervisor_bootstrap.py` defines a versioned, bounded request schema for the detached supervisor's one-shot inherited channel. It validates canonical task/attempt/nonce UUIDs, parent PID, harness/worker/root selectors, explicit Windows working directory, bounded argv/environment/output quota, and bounded redaction profile/material. JSON parsing rejects duplicate keys, unknown or missing fields, non-finite values, invalid UTF-8, and oversized frames. The request contains ephemeral execution inputs, including environment and redaction material; it is explicitly a transport object and must never be logged or persisted. The `SupervisorBootstrapReady` response binds the supervisor PID, execution ID, and endpoint ID to the launch nonce so the worker can reject stale or mismatched acknowledgements.

Focused protocol tests are added in `tests/test_windows_supervisor_bootstrap.py`. The actual inherited-handle transport, restricted-handle supervisor process launch, peer PID verification, and durable-ready acknowledgement wiring are not implemented by this slice and remain the next work.

**Slice 3 verification (2026-12-22):** User-reported target-Windows run passed **9 tests in 0.43s** for `tests/test_windows_supervisor_bootstrap.py`. This verifies the strict versioned request and nonce-bound readiness message validation only; inherited-handle transport and detached supervisor launch remain pending.


### Slice 4 — bounded inherited-pipe transport (implementation, verification pending)

`integrations/windows_supervisor_bootstrap_transport.py` adds a one-shot two-pipe channel for the ephemeral bootstrap request and nonce-bound readiness response. The parent endpoint writes the request and reads readiness; the supervisor endpoint reads the request and writes readiness. Each frame uses a four-byte network-order length prefix, enforces the existing 1 MiB request and 4 KiB response bounds before allocating payload buffers, handles partial reads/writes, rejects premature EOF, and permits only one send/receive in each direction. Endpoint roles are enforced in the API. The native backend creates inheritable anonymous-pipe handles, then clears inheritance on both parent-side handles; the launcher must still pass only the supervisor-side pair through `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` when creating the supervisor process. The module deliberately does not launch a process, pass handle values through command-line secrets, validate parent process identity, or claim readiness until the host has completed durable setup.

Tests in `tests/test_windows_supervisor_bootstrap_transport.py` use a deterministic partial-I/O pipe backend to cover request/ready transfer, role enforcement, one-shot use, close behavior, and nonce mismatch. The native pipe API and the full detached launch path still require target-Windows integration verification. Next slice: build the restricted-handle process launcher, close all parent copies of child pipe handles immediately after launch, verify the launched process identity against the inherited bootstrap channel, and wire readiness to a durable supervisor lifecycle host.


### Slice 5 — restricted-handle detached process launcher (implementation, verification pending)

`integrations/windows_supervisor_process_launcher.py` adds a Windows-only native launcher using `CreateProcessW`, `STARTUPINFOEX`, and `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`. The process receives exactly the supervisor-side request-read and readiness-write pipe handles; the parent-side pipe handles are explicitly non-inheritable. The supervisor's handle values are passed only as dedicated environment variables so the entrypoint can wrap them; the request payload itself remains on the pipe and never enters argv or a file. The launcher requires an absolute supervisor executable and working directory, rejects attempts to override the reserved handle variables, and binds the request's parent PID to the actual launching process. It verifies the new process's OS-reported parent PID before sending the request; this is the authoritative parent-identity check.

After process creation, the parent queries the new process's OS-reported inherited parent PID using `NtQueryInformationProcess` and rejects/terminates a child whose parent relationship does not match the request. It closes its copies of both supervisor-side pipe handles immediately after this check. The returned launch object owns the process handle and parent channel; it sends the request once, accepts only a nonce-matching readiness message whose supervisor PID equals the OS-created process PID, and terminates the child if readiness fails or the launch object is closed before readiness. A confirmed-ready supervisor is allowed to outlive the worker; closing the launch object then releases only the parent channel and process handle.

Tests use fake native backends to verify the exact inherited-handle allow-list, reserved environment handoff, no request secrets in argv, parent-PID binding, cleanup, and fail-closed termination. Native `CreateProcessW`/attribute-list behavior and an actual supervisor entrypoint that consumes the inherited handles are not yet target-Windows verified or implemented. The next slice must add the entrypoint, verify its own parent relationship before accepting the request, build the durable lifecycle from the request, and emit readiness only after durable startup. The current launch object's readiness read is synchronous and does not yet provide a bounded timeout; timeout/early-exit handling is a required hardening item before integration.


### Slice 6 — supervisor-side entrypoint and readiness barrier (implementation, verification pending)

`integrations/windows_supervisor_entrypoint.py` now consumes the two inherited handles from reserved environment variables, removes those variables immediately, and clears the OS inheritable flag on both handles before creating any child process. Parent identity is verified by the launcher against the OS-reported parent PID before it sends the request. The child trusts the one-shot request delivered over the restricted inherited pipe handles: only the child receives the read/write handles, while the parent's writer is non-inheritable. The entrypoint accepts an explicit lifecycle factory rather than importing an arbitrary module or evaluating a path from the request. It publishes the nonce-bound readiness acknowledgement through the inherited pipe only from the lifecycle's `on_ready` callback, and rejects a lifecycle that returns without publishing readiness. The supplied composition root must still construct the lifecycle from the supervisor's trusted root lease, DB runtime, and configured redactor.

The lifecycle/runtime readiness barrier is now ordered as follows: capability + immutable manifest + `starting` journal are persisted; output capture starts; the authenticated named-pipe service creates its OS endpoint; only then does the entrypoint send readiness; only after that acknowledgement does the suspended native child resume and the `running` journal transition persist. The pipe service exposes a readiness event set only after `CreateNamedPipeW` succeeds. If listener startup or readiness publication fails, the child is cancelled and cannot proceed as a successful launch.

The parent launch object now reads readiness on a dedicated reader thread, monitors the supervisor process handle, and enforces a bounded timeout (30 seconds by default, caller-configurable up to 300 seconds). Early supervisor exit, invalid nonce/PID, pipe failure, or timeout terminates the unconfirmed supervisor. Closing a launch that has not received readiness also terminates it.

Tests cover parent identity rejection, inherited-handle cleanup, lifecycle readiness gating, pipe-listener ordering, and early failure. Native Windows end-to-end detached startup is still pending. There is not yet an application composition root that constructs the lifecycle from the actual worker configuration, nor a verified worker-to-detached-supervisor handoff. Therefore the entrypoint and launcher are primitives, not yet a complete production detached supervisor.


Opt-in target-Windows smoke test for the actual `CreateProcessW` handle allow-list, inherited-pipe request/ready exchange, and OS parent-PID check (using a minimal fake lifecycle host, not the PostgreSQL/root composition):

```powershell
$env:FRANKENSTEIN_RUN_WINDOWS_SUPERVISOR_BOOTSTRAP_TESTS = "1"
.\.venv\Scripts\python.exe -m pytest -q tests\test_windows_supervisor_process_launcher.py -k opt_in_native
Remove-Item Env:FRANKENSTEIN_RUN_WINDOWS_SUPERVISOR_BOOTSTRAP_TESTS
```

This native smoke test is present but has not yet been run. It does not replace the full detached lifecycle/restart acceptance test.


### Slice 5–6 native smoke verification (2026-12-22)

The opt-in native Windows smoke test passed, user-reported **1 passed, 5 deselected in 0.92s**. It exercises actual `CreateProcessW` restricted-handle inheritance, the inherited anonymous-pipe request/readiness exchange, and OS parent-PID validation through the supervisor entrypoint. The test invokes the base Python executable directly and supplies the active virtual environment's `site-packages` via `PYTHONPATH`; this avoids a Python execution-alias/venv redirector spawning a second process and making the ready PID differ from the process created by the launcher. The child uses a minimal fake lifecycle host, so this is transport/process-launch verification—not the production trusted-root, PostgreSQL reconciliation, redaction-provider composition, worker handoff, or worker-restart acceptance. The complete focused regression suite remains to be run.


### Slice 5–6 focused regression verification (2026-12-22)

The user-reported target-Windows focused regression suite passed: **58 passed, 2 skipped in 1.27s** across bootstrap request validation, inherited-pipe transport, detached process launcher, supervisor entrypoint, runtime, lifecycle, authenticated IPC, and control-plane tests. Combined with the opt-in native launcher smoke (**1 passed, 5 deselected in 0.92s**), this verifies the detached bootstrap primitives and focused regressions. It does not verify the production trusted-root/PostgreSQL/redactor composition, worker handoff, or worker-restart recovery. M31.2 remains open until those integration steps are implemented and verified.


### Slice 7 — reopen an existing provisioned root (native verification complete)

Added `WindowsSupervisorRootProvisioner.open_existing()`. It reopens the root as a child of an already-open trusted parent handle and requires a trusted `WindowsSupervisionRootAttestation` supplied by the installer/configuration authority. It verifies the parent identity before and after the open, exact root path/name binding, non-reparse directory type, attested directory file identity, and protected DACL read-back. It does not create, repair, or infer the expected DACL/identity from the candidate root. A failed candidate handle is always closed. Unit tests cover successful reopen and identity/DACL mismatch; the opt-in native root test exercises actual handle-relative reopen. Durable DPAPI attestation storage and the detached composition root have since been implemented. The complete opt-in native root suite passed **13 passed in 0.54s**. Concrete installed trust configuration and real detached execution wiring remain outstanding.


### Slice 7 verification (2026-12-22)

The user-reported focused suite passed: **35 passed in 1.02s** across supervision-root provisioning/reopen, lifecycle, PostgreSQL reconciliation, and spool recovery. The command did not enable `FRANKENSTEIN_RUN_WINDOWS_SUPERVISION_ROOT_TESTS=1`; therefore this verifies the unit/portable reopen path only. The user subsequently enabled `FRANKENSTEIN_RUN_WINDOWS_SUPERVISION_ROOT_TESTS=1`; the complete root suite passed **13 passed in 0.54s**, including the opt-in native root/attestation file-handle paths.


### Slice 8 — durable trusted-root attestation (native verification complete)

Added `WindowsSupervisionRootAttestationStore` in `integrations/windows_process_supervision_root.py`. It persists the root's canonical path, volume serial/file index, and expected directory/file DACL SDDL into a bounded create-new DPAPI-protected record in the trusted parent directory. The record is deliberately outside the root it attests. Reads/writes require a caller-retained parent handle whose identity and protected DACL match installer/configuration-supplied values, and the attestation file itself must be a regular non-reparse file with the configured protected DACL. DPAPI optional entropy binds the ciphertext to the requested root path; writes are flushed and reopened for identity/read-back verification. Loading rejects duplicate JSON keys, unknown/missing fields, wrong version/path, invalid identity/DACL fields, and DPAPI authentication failure. Unit tests have been added but await target-Windows verification. Production wiring must source the parent identity and DACL policy from trusted installer configuration; a value read from the candidate root is never sufficient.

User-reported target-Windows verification for `tests/test_windows_process_supervision_root.py` passed **11 passed, 2 skipped in 0.53s**. This covers the attestation store's unit paths, including rejection of DPAPI ciphertext when loaded using a different absolute root path. The two opt-in native root tests were skipped in this initial run. They were subsequently enabled and the complete root suite passed **13 passed in 0.54s**, verifying native root/attestation file-handle behavior. Production wiring must source the parent identity and DACL policy from trusted installer configuration; a value read from the candidate root is never sufficient.

### Slice 9 — trusted detached composition root (focused verification complete; native root primitives verified)

`integrations/windows_supervisor_composition.py` adds an explicit production composition boundary. The installer/configuration authority supplies a `WindowsSupervisorRootTrust` record containing the selected root ID, absolute trusted-parent and root paths, expected parent volume/file identity, protected parent DACL, and attestation-file DACL. The root must be a direct child of that configured parent. The bootstrap request can select only the configured root ID; it cannot provide paths, expected identities, ACL policy, database configuration, current-user identity, or redactor implementation.

`configured_lifecycle_factory()` adapts deployment-owned resolvers into the callback expected by `run_supervisor_bootstrap()`: trusted-root lookup, database runtime creation, current-user SID retrieval, and allow-listed redactor factory resolution. `build_detached_supervisor_host()` opens the configured parent, verifies its directory type, non-reparse status, file identity, and protected DACL, loads the DPAPI attestation relative to that retained parent handle, then reopens the root relative to the same handle using the attested root identity and DACL. It separately opens the requested working directory, rejects reparse points, and captures its handle identity before constructing the existing lifecycle from the verified root lease. The returned host retains the parent and root handles for the complete run and closes them after the lifecycle exits.

Focused tests cover trust-record path constraints, deployment-owned dependency resolution, and rejection of an unknown root selector. User-reported target-Windows verification passed **16 passed, 2 skipped in 0.74s** across composition, root attestation, and lifecycle tests. The separate opt-in root suite subsequently passed **13 passed in 0.54s**, verifying native root/attestation primitives. End-to-end native composition with the real database and redaction providers remains unverified. `run_configured_supervisor_bootstrap()` now provides the executable-facing bridge: it creates the configured factory and passes it to `run_supervisor_bootstrap()`, preserving the existing inherited-handle consumption, strict request framing, lifecycle readiness callback, and nonce-bound ready response. A delegation test covers propagation of deployment providers and injected native APIs. User-reported target-Windows verification passed **17 passed in 0.56s** across composition, entrypoint, and bootstrap tests. The deployment still must supply concrete trusted configuration, database and redaction providers and invoke this bridge from its supervisor executable; worker handoff and restart acceptance remain outstanding. This slice does not claim native DPAPI/file-handle composition, real task execution, or worker-restart acceptance.

### Slice 10 — installed deployment providers (focused verification passed)

`integrations/windows_supervisor_deployment.py` adds a strict version-1 deployment configuration model for the configured supervision roots. The loader opens the configuration directory and its file through the handle-based Windows ACL adapter, verifies the directory identity and protected DACL against installer-supplied anchors, rejects reparse/non-regular files, verifies the file DACL, bounds the file to 1 MiB, rejects duplicate JSON keys and unknown/missing fields, and requires the declared database/config root to equal the verified containing directory. Root records contain only trust metadata (parent/root paths, parent volume/file identity, parent DACL and attestation-file DACL); no secret values are persisted there.

The installed provider bridge uses the existing `create_local_database_runtime()` so PostgreSQL credentials continue through the existing authorization and OS credential-store path. It obtains the supervisor's user SID from the current process token and constructs a `SecretRedactor` from the ephemeral redaction material received over the one-shot bootstrap channel. `run_installed_supervisor_bootstrap()` composes these providers with the existing trusted bootstrap entrypoint.

### Slice 11 — worker-side authenticated execution client (implementation added; verification pending)

Added `integrations/windows_supervisor_client.py` as the worker-facing reconnectable client for one supervisor endpoint. It sends a fresh execution-scoped authenticated IPC request for each status, bounded output-read, cancellation, or terminal-acknowledgement operation. Responses are parsed with duplicate-key rejection and exact field/type validation; output batches enforce the requested byte ceiling, strict base64 decoding, and monotonic sequence metadata. The client has no process-launch, PID-control, or filesystem operation, so the detached supervisor remains the sole native-process owner.

This is the worker-side IPC primitive only. It does not yet launch the supervisor from `ProcessHarnessAdapter`, recover the DPAPI capability and manifest from the trusted root, stream IPC output into the existing adapter capture path, or defer terminal acknowledgement until task/attempt/result persistence has committed. Hermes/OMP routing and worker-restart acceptance remain open.


Focused target-Windows regression verification passed **30 tests in 0.65s** across deployment configuration/providers, trusted composition, entrypoint, and bootstrap tests. This verifies the focused provider/configuration paths, not full native composition against an installed DPAPI-attested deployment, live PostgreSQL, and production redaction provider. The installer/deployment must still create the protected configuration file and supply its directory identity/DACL and file DACL anchors through a trusted installation channel. A packaged supervisor executable must call the installed bridge. This is not yet worker handoff: the current worker still starts native adapters in its own process, and live process restart/recovery acceptance remains outstanding.



### Slice 12 — persist-before-ack output handoff (implementation added; verification pending)

`integrations/windows_supervisor_output_handoff.py` composes the worker IPC client with an adapter-owned synchronous persistence callback. Each bounded output batch is persisted before the local sequence cursor advances; a callback exception or anything other than exact `True` leaves the cursor unchanged. An uncertain supervisor is not drained. Terminal acknowledgement is withheld until the supervisor reports terminal state and the output response confirms finalized capture, and it occurs only after the persistence callback has succeeded.

The handoff accepts an initial sequence cursor so a future adapter recovery provider can resume without replaying already committed records. The callback receives the batch's through-sequence for idempotent persistence. This slice is deliberately not described as adapter integration: Hermes/OMP `ProcessHarnessAdapter` routing, durable output storage/cursor transaction, task/attempt result commit ordering, and worker restart acceptance remain outstanding.


### Slice 13 — harness-facing detached adapter bridge (implementation added; verification pending)

`integrations/windows_supervisor_adapter.py` adds `DetachedSupervisorAdapterBridge`, a harness-contract bridge that receives a trusted launch provider and maps start, polling, output persistence, cancellation, and terminal completion to the authenticated supervisor client. The launch provider must return a client only after native bootstrap readiness and capability retrieval from the trusted DPAPI store; task metadata and the durable manifest are not capability sources. Output is committed through a per-execution persistence callback before the handoff cursor advances. The bridge deliberately drains terminal capture without acknowledging it; acknowledgement is deferred to the worker after execution-result and task finalization.

The bridge deliberately does not claim restart recovery and currently rejects prepared credential deliveries rather than silently moving credentials across an unverified channel. It is not yet wired into `HermesAdapter`, `OmpAdapter`, or the worker registry. Remaining integration includes a concrete trusted launch provider, explicit credential/redaction material transfer, durable task/attempt result reconciliation, and Windows native acceptance tests.


### Slice 14 — nonce-bound private capability handoff (implementation added; verification pending)

The readiness response now includes the 32-byte execution-scoped IPC capability. It travels only over the same one-shot inherited anonymous-pipe channel as the nonce-bound readiness acknowledgement. The launcher validates the launch nonce and OS-reported supervisor PID before exposing `create_client()`, which builds `WindowsSupervisorExecutionClient` from the verified endpoint, execution ID, and in-memory capability. The lifecycle/host exposes the capability only to the entrypoint readiness callback, after its durable capability/manifest/journal setup and capture/IPC startup barrier.

The capability remains absent from command-line arguments, environment variables, manifest, journal, and ordinary files; the existing DPAPI-protected capability store remains the durable recovery source. The private pipe is the one-time worker handoff. Remaining work is a concrete deployment-specific worker launch/request provider, secure prepared-credential and redaction-material integration, worker registry selection, and full native Windows acceptance.


### Slice 15 — worker-side launch-result completion (implementation added; verification pending)

`complete_detached_supervisor_launch()` composes the native launcher's one-shot request send, bounded readiness wait, nonce and OS-PID validation, and single-use capability transfer into `WindowsSupervisorExecutionClient`. `DetachedSupervisorLaunch.from_verified_ready()` binds the client to the exact native process handle; the adapter bridge retains that handle until terminal acknowledgement and then closes it without terminating a completed supervisor. Readiness identity validation uses the lifecycle's lowercase UUID-hex execution and endpoint identifiers. Capability bytes are excluded from readiness object representations.

This is the reusable handshake boundary, not yet the complete worker integration. A deployment-specific provider must still create the request/environment from the selected harness and project, supply the verified redaction/credential material, and be selected by the worker registry. Native end-to-end acceptance remains required.

### Slice 14–15 verification and startup-failure cleanup (2026-12-22)

The user-reported target-Windows focused regression command passed **68 passed, 1 skipped in 1.38s** with `FRANKENSTEIN_RUN_WINDOWS_SUPERVISOR_BOOTSTRAP_TESTS=1`. Coverage included bootstrap request and readiness framing, restricted-handle process launcher, entrypoint, adapter bridge, output handoff, authenticated client, and IPC. One test was skipped; this run does not claim a fresh native `CreateProcessW` smoke pass.

A subsequent fail-closed correction in `integrations/windows_supervisor_adapter.py` now terminates and closes a confirmed detached native launch if adapter startup fails while constructing its persistence callback or output handoff. A regression test covers this cleanup path; that new test has not yet been run by the user. The launch remains intentionally detached only after successful adapter registration. This change does not enable restart recovery or production Hermes/OMP routing.


### Slice 16 — deployment-owned detached launch provider (implementation added; verification pending)

`integrations/windows_supervisor_launch_provider.py` adds `WindowsSupervisorDetachedLaunchProvider`, a callable provider accepted by the existing Hermes/OMP detached adapter constructor boundary. Deployment construction binds a previously verified `WindowsSupervisorDeploymentConfig`, root selector, worker ID, harness ID, absolute supervisor executable and working directory, bounded output quota, and readiness timeout. A launch validates the harness identity and configured root, accepts the harness adapter's already-built native command and verified working directory, and creates the versioned one-shot bootstrap request. The child environment is either the existing minimal inherited environment or an explicit deployment callback result carrying environment values and matching redaction material. The provider then uses the restricted inherited-handle launcher and nonce/PID-verified readiness handshake to return the authenticated detached launch result.

The provider does not infer filesystem trust from request metadata and rejects prepared credential deliveries. Its environment/redaction callback is not a substitute for credential-broker authorization. No registry-wide auto-configuration is enabled: deployments must explicitly construct one provider per harness and pass it with the durable output-persistence factory to `HermesAdapter` or `OmpAdapter`. Worker registry composition, native installed deployment acceptance, and restart recovery remain outstanding. Worker-owned terminal acknowledgement ordering is now described in Slice 18.


### Slice 17 — explicit detached worker registry composition (implementation added; verification pending)

`integrations/windows_supervisor_registry.py` provides `build_windows_supervisor_harness_registry()`. The caller supplies separate deployment-bound launch providers and durable output-persistence factories for Hermes and OMP. The factory builds the normal compatibility specs, retains the process-local Codex adapter, and constructs Hermes/OMP with the detached bridge explicitly enabled. A provider that advertises a conflicting harness binding is rejected, as are missing launch or persistence callbacks. The default registry and normal worker startup remain unchanged unless the application composition root deliberately selects this factory.

The persistence callback contract is the output-batch durability boundary. The application must ensure the callback commits each payload and sequence atomically before returning exactly True. The execution coordinator persists terminal attempt state and the bounded result; the worker then finalizes task state and releases the lease before supervisor acknowledgement. These are existing orchestration operations, not one cross-table transaction. Prepared credential transfer, native installed deployment acceptance, and cross-process pending-ack recovery remain outstanding.


### Slice 18 — worker-owned terminal acknowledgement ordering (implementation added; verification pending)

A detached supervisor's terminal output drain now returns a completed HarnessExecutionResult without acknowledging the supervisor. The existing HarnessExecutionCoordinator.poll() path persists the terminal attempt and bounded redacted execution result. The existing worker-owned finalize_execution() or task-control handoff then atomically finalizes task state using its established lease semantics (normal terminal completion releases the lease; a pause handoff retains it). Only after that operation succeeds does HarnessWorker call HarnessExecutionCoordinator.acknowledge_terminal().

The coordinator verifies the persisted attempt is terminal, the execution identity is present, and the task still references that attempt and has reached a finalized state (COMPLETED, FAILED, CANCELLED, or WAITING after a task-control handoff). It then delegates acknowledgement to the Hermes/OMP detached bridge, which closes the retained native launch handle only after acknowledgement succeeds.

If acknowledgement fails after the task lease has been released, the worker keeps an in-memory pending-ack marker and retries the terminal result/acknowledgement path without trying to renew the released lease. This covers transient failures within the same worker process; durable cross-process pending-ack recovery remains M31.4. Output batch persistence and execution-result persistence must be idempotent. No adapter or registry-level terminal-commit callback bypasses the existing worker lifecycle. Prepared credential transfer and native installed deployment acceptance remain outstanding.


### Slice 19 — durable supervisor terminal-ACK intent outbox (implementation added; verification pending)

Migration 011 adds `frank_supervisor_terminal_ack_outbox`. The worker writes a pending intent before invoking the existing task-finalization or terminal control handoff. The outbox validates the persisted current attempt, terminal attempt status, execution ID, harness, configured supervisor root, endpoint ID, and supervisor PID. It stores no IPC capability, credentials, command, output, or redaction material. Once the worker's authenticated remote ACK succeeds, the row is marked acknowledged. The store also exposes bounded enumeration of pending rows.

This establishes a durable recovery record even if the worker exits after task finalization but before remote acknowledgement. The user-reported focused regression suite passed **179 passed, 2 skipped in 2.64s**. Restart-time recovery is implemented in Slice 20 below; target-Windows worker-kill/restart acceptance remains outstanding.

### Slice 20 — restart-time pending terminal-ACK recovery (implementation added; verification pending)

`integrations/windows_supervisor_ack_recovery.py` adds
`WindowsSupervisorPendingAckRecovery`. It enumerates bounded pending outbox
rows, rechecks that the row still identifies the task's current terminal
attempt and that task finalization has completed, resolves the root only from
the verified deployment configuration, and reopens the parent/root through
the existing handle-anchored identity and protected-DACL checks. It then
loads the execution-scoped DPAPI capability and HMAC-authenticated manifest,
checks task/attempt/harness/endpoint/PID bindings, and compares the live
supervisor process creation time with the manifest before constructing the
authenticated IPC client. It sends only the idempotent terminal ACK; it does
not launch or terminate a harness process. A failed or ambiguous item remains
pending for retry or operator investigation.

`WorkerService` now accepts an optional `startup_recovery` callback and
runs it before setting the service ready. If the callback raises, the service
remains in its created/unready state and startup can be retried. The installed
composition can construct `WindowsSupervisorPendingAckRecovery` from its
verified `WindowsSupervisorDeploymentConfig` and database runtime, then pass
`recovery.recover_pending` as this callback. The normal default worker path
is unchanged unless the application explicitly supplies the recovery hook.

The outbox now exposes a second terminal-state check used by the recovery
consumer; it rejects stale task attempts, incomplete identity, and tasks that
have not reached a finalized state. Tests cover successful reattachment,
PID-reuse rejection, root/handle cleanup, task-finalization revalidation, and
the worker startup readiness barrier. Focused target-Windows verification is
pending. This is a restart-recovery implementation slice, not the M31.4
acceptance gate: the real Windows worker-kill/restart exercise with Hermes and
OMP, including replacement-worker ACK and no-redispatch assertions, remains
required before enabling live-process reattachment by default.


### Durable output cursor and adapter restoration

Migration 012 adds `frank_supervisor_output_batches`. The
`PostgresSupervisorOutputStore` stores each redacted output batch with its
capture sequence and SHA-256 digest in one transaction. A per-execution
transaction advisory lock serializes concurrent writers. Replaying a committed
sequence succeeds only when the bytes match; conflicting replay, backward
sequence movement, payload corruption, and the configured total-byte quota
fail closed. The recoverable cursor is derived from the highest committed
batch, never stored ahead of its payload.

The live reconnect provider also rejects any mismatch between the persisted task/attempt identity and the authenticated manifest before creating an IPC client. Regression cases now cover execution ID, endpoint ID, supervisor PID, task ID, attempt ID, and harness ID mismatches, plus supervisor PID reuse (creation-time mismatch). These are component-level negative identity checks; they do not replace the target-Windows worker-kill/replacement acceptance run with real Hermes and OMP executions.

The store is callable as the detached adapter's output persistence callback and
also exposes the recovered cursor and concatenated redacted bytes. The bridge's
`restore(request, reconnected)` path rebuilds its in-memory execution record
using that durable state, then resumes IPC reads from the persisted cursor.
This is the adapter reconstruction primitive; it does not itself select
running tasks or run during worker startup. The worker recovery coordinator
must still reconstruct a trusted request and invoke the live reconnect provider
followed by the matching adapter's `restore` method before claiming new work.

### Installed worker and executable supervisor entrypoint

`build_installed_windows_supervisor_worker_composition()` now composes
Hermes/OMP launch providers, durable PostgreSQL output stores, live reconnect,
and terminal-ACK recovery against one application database runtime and one
verified deployment. The installed worker CLI supplies the deployment config
path, database config root, selected root ID, and installer-supplied config
directory identity/DACL and file DACL anchors. The same trust tuple is retained
in the Windows Task Scheduler action when the worker is installed.

The launch provider starts the base Python interpreter corresponding
to the worker's environment with
`-m integrations.windows_supervisor_python_bootstrap`, followed by the
absolute virtual-environment `Lib/site-packages` path and the normal entrypoint
arguments. It deliberately avoids the Windows virtual-environment
`python.exe` redirector: that redirector can spawn a second interpreter
process, which would not be the process created with the restricted
inherited-handle list. The bootstrap shim calls `site.addsitedir()` on the
worker environment's site-packages before importing the security-sensitive
entrypoint. This processes the environment's `.pth` files (including
pywin32's bootstrap that exposes `win32con`, `win32file`, `win32security`,
and its native DLL directory); `PYTHONPATH` alone does not process those
files. The repository working directory remains on `PYTHONPATH`, and the
minimal Windows process environment is retained. The entrypoint then
independently reloads the deployment config through
`load_trusted_deployment_config()` using the inherited command-line trust
anchors, and calls `run_installed_supervisor_bootstrap()` with the explicit
database config root. The child therefore does not trust a serialized
`WindowsSupervisorDeploymentConfig` object from the worker or infer its own
filesystem anchors. The one-shot inherited pipe remains the only channel for
the ephemeral bootstrap request and readiness capability.

This closes the application/entrypoint composition gap in code. It does not
prove that native child creation, DPAPI/root reopening, PostgreSQL
reconciliation, live Hermes/OMP execution, and worker-kill/replacement all
work together on the target Windows installation. The native acceptance
exercise remains mandatory before enabling live reattachment by default.

### Cancellation after live reattachment

A restored adapter record retains the authenticated supervisor client and the
durable output cursor. Cancellation after reattachment is sent through that
existing supervisor's authenticated control endpoint; it does not launch or
terminate a replacement process from the worker. The adapter records the
accepted cancellation locally so that a subsequent terminal supervisor status
is translated to a cancelled execution result, after which the ordinary
worker-owned task finalization and terminal-ACK ordering applies. A focused
regression now covers cancellation and output continuity on a restored record;
target-Windows cancellation during an actual worker restart remains part of
the native acceptance exercise.

## Native Windows worker-crash/replacement acceptance

The opt-in process-level acceptance test is
`tests/windows_supervisor_restart_worker.py` plus
`test_windows_worker_process_restart_reattaches_real_detached_supervisor`
in `tests/test_live_postgres_worker_integration.py`. It starts an actual
worker subprocess against the test's isolated PostgreSQL schema, dispatches a
real Hermes or OMP task through the installed detached-supervisor composition,
waits for at least one durable output batch in a temporary isolated harness
workspace, and terminates the worker process without graceful shutdown. Surviving
worker subprocesses receive a stop-file request during test cleanup and drain
attached sessions before the test resorts to terminating the worker. The supervisor must remain alive independently.
After the worker lease expires, a replacement worker starts with mandatory
pre-readiness ACK recovery and live reattachment enabled. The test requires
startup to report one recovered execution, the original attempt and supervisor
identity to remain unchanged, the durable output stream to retain its
pre-crash byte prefix, the real task result to contain its unique marker, and
the terminal-ACK outbox row to be acknowledged. A new attempt or redispatch
fails the test. The local database bootstrap allowlist and all four credential-policy layers
explicitly authorize the output-store operations `supervisor.output_persist`
and `supervisor.output_recover`, plus the live identity lookup operation
`supervisor.live_reconnect`. Focused policy tests cover all three operations.

This is a destructive, opt-in acceptance test: it launches a real harness and
forcibly terminates a worker subprocess. Run it only on the target Windows
machine with the intended PostgreSQL credentials, installed harness, trusted
deployment file, and installer-supplied trust anchors. Run once per harness:

```powershell
$env:FRANKENSTEIN_POSTGRES_INTEGRATION = "1"
$env:FRANKENSTEIN_WINDOWS_SUPERVISOR_RESTART_ACCEPTANCE = "1"
$env:FRANKENSTEIN_REAL_HARNESS = "hermes" # repeat with "omp"
$env:FRANKENSTEIN_REAL_HARNESS_MODEL = "Qwen4"
$env:FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS = "900"
$env:FRANKENSTEIN_SUPERVISOR_FIRST_OUTPUT_TIMEOUT_SECONDS = "720" # Hermes default; first-token latency can be several minutes
$env:FRANKENSTEIN_SUPERVISOR_DEPLOYMENT_CONFIG = "C:\path\to\trusted-supervisors.json"
$env:FRANKENSTEIN_SUPERVISOR_ROOT_ID = "<installed-root-id>"
$env:FRANKENSTEIN_SUPERVISOR_TRUSTED_DIRECTORY_VOLUME_SERIAL = "<volume-serial>"
$env:FRANKENSTEIN_SUPERVISOR_TRUSTED_DIRECTORY_FILE_INDEX = "<directory-file-index>"
$env:FRANKENSTEIN_SUPERVISOR_TRUSTED_DIRECTORY_DACL_SDDL = "<installer-verified-parent-DACL>"
$env:FRANKENSTEIN_SUPERVISOR_TRUSTED_FILE_DACL_SDDL = "<installer-verified-config-file-DACL>"
# Set this only when the database configuration is outside the deployment config directory.
# $env:FRANKENSTEIN_SUPERVISOR_DATABASE_CONFIG_ROOT = "C:\path\to\config"

.\.venv\Scripts\python.exe -m pytest -q tests\test_live_postgres_worker_integration.py -k windows_worker_process_restart_reattaches_real_detached_supervisor
$testExit = $LASTEXITCODE
Write-Host "Native supervisor restart acceptance exit code: $testExit"
```



The first durable-output wait has its own configurable deadline: `FRANKENSTEIN_SUPERVISOR_FIRST_OUTPUT_TIMEOUT_SECONDS`. It defaults to 720 seconds for Hermes and 900 seconds for OMP. This accounts for long local model prefill before the first streamed token; it does not extend the overall `FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS` deadline (900 seconds by default). The first-output value must be between 60 and 1800 seconds and cannot exceed the overall timeout. The acceptance harness applies one absolute overall deadline across dispatch, initial output, worker replacement, and final ACK, so extending the first-output allowance does not silently multiply the total test duration.

The test schema is disposable and isolated from the configured application
schema. Do not run this concurrently with other workers that can claim tasks
from the same test schema. The test leaves the worker process alive only while
the scenario is running; on success it terminates the idle replacement worker
after verifying terminal acknowledgement. This acceptance does not by itself
verify operator-initiated cancellation during reattachment; that remains a
separate native scenario.
## First-time per-user deployment provisioning

The explicit Windows command `frank worker provision-supervisor --root-id <id>` (or the repository-local `\.venv\Scripts\frank.exe` equivalent) creates a fresh, per-user deployment under `%LOCALAPPDATA%\Frankenstein\supervisor`. It is create-once: an existing `supervisor` directory is never adopted, repaired, or overwritten.

Provisioning opens the existing `%LOCALAPPDATA%\Frankenstein` parent through the handle-anchored traversal, creates a dedicated child directory, applies a protected allow-list DACL for SYSTEM, Administrators, and the current interactive account, and verifies the directory identity and DACL through the retained handle. It then creates the `executions` root through `WindowsSupervisionRootProvisioner`, stores the DPAPI-protected root attestation in the trusted parent, writes `deployment.json` with a protected file DACL, and reloads that file through `load_trusted_deployment_config` before returning.

The command prints the deployment path, root path, and exact six `--supervisor-*` arguments required by both `frank worker install` and `frank worker run`. Operators must use those emitted values verbatim; trust identities and SDDL must never be guessed or copied from tests. A failed partial bootstrap leaves its create-once artifacts in place for inspection rather than attempting unsafe path-based cleanup. Provisioning is Windows-only and requires the optional pywin32/DPAPI dependencies.

Example:

```powershell
.\.venv\Scripts\frank.exe worker provision-supervisor --root-id frankenstein-worker-01
```

Copy the printed supervisor arguments into the subsequent `worker install` and `worker run` commands, alongside the required `--worker-id`. This first-time provisioning operation does not itself install or start the worker.


## Diagnosing bootstrap request-pipe closure

If a worker records an ambiguous detached dispatch with a bootstrap-pipe write failure (for example, Windows `WinError 109`), the child closed its inherited request-pipe read end before consuming the one-shot bootstrap frame. The process launcher now checks the retained native process handle at that point and includes the child's exit code when the process has already exited. It waits up to 1.5 seconds on the retained native process handle before classifying the child, avoiding a race between `ERROR_BROKEN_PIPE` and process termination; a still-running child is reported distinctly. This distinguishes an early child startup/import/configuration failure from a pipe transport failure without logging the bootstrap payload, environment values, or credentials. The installed entrypoint now reports a bounded error type and sanitized one-line detail over the existing inherited readiness pipe when it fails before consuming the request (for example, while parsing arguments or loading the trust-anchored deployment config). The launcher reads that diagnostic only after the retained process handle confirms the child exited; the diagnostic is capped and contains no traceback, bootstrap request, environment values, or credentials. Use the worker's bounded `dispatch_error_detail` and `dispatch_error_cause_type` fields together with the launcher exit code for diagnosis. Failures occurring after request consumption continue through the lifecycle's own startup/readiness error path. Do not reprovision the create-once supervisor deployment while investigating this failure.

## Trusted directory enumeration access

The retained trusted directory handles used by the manifest, capability, spool, and authenticated journal stores must include `FILE_LIST_DIRECTORY` (`0x0001`) in addition to their identity, traversal, and DACL rights. This access is required by the handle-relative `NtQueryDirectoryFile` journal scan during terminal acknowledgement. It is granted only on directory handles; file opens continue to use explicit per-file access masks. The target-Windows handle test verifies that an anchored trusted directory can enumerate its children without falling back to path-based access.


## Target-Windows restart acceptance — 2026-12-23

The opt-in native acceptance test `test_windows_worker_process_restart_reattaches_real_detached_supervisor` passed with the installed Hermes/Qwen4 harness (1 passed, 16 deselected; 562.86 seconds). The test exercised a real detached supervisor, durable output capture, forced worker-process termination, replacement-worker startup and reattachment, task/attempt finalization, and durable terminal acknowledgement. The existing supervisor and native harness were not relaunched by the replacement worker; the attempt remained singular and the acceptance test completed successfully.

A defect discovered during acceptance was corrected in the Windows native handle adapter: trusted directory handles now request `FILE_LIST_DIRECTORY` in addition to the existing metadata/DACL rights, allowing handle-relative journal enumeration during terminal acknowledgement. The focused Windows handle regression suite passed (70 tests, 0.68 seconds). No trusted-root reprovisioning was required.

This acceptance is specific to the configured Windows Hermes deployment. OMP restart acceptance remains a separate target-machine check; do not generalize the Hermes result to OMP or enable detached supervision by default for deployments that have not completed their own acceptance.


## Target-Windows restart acceptance — Hermes and OMP — 2026-12-23

The opt-in native acceptance test `test_windows_worker_process_restart_reattaches_real_detached_supervisor` has now passed with both installed harnesses against the provisioned Windows deployment:

- **Hermes/Qwen4:** 1 passed, 16 deselected; 562.86 seconds.
- **OMP/Qwen4:** 1 passed, 18 deselected; 163.16 seconds.

Both runs exercised a real detached supervisor, durable output capture, forced termination of the original worker, replacement-worker startup and reattachment, output continuity, task/attempt finalization, and durable terminal acknowledgement. The replacement reused the existing supervisor and harness execution; it did not create a new attempt or redispatch the task. The acceptance therefore verifies the worker-kill/replacement path for both supported native harness integrations on this Windows deployment.

The trusted supervisor deployment was provisioned once and reused for both runs; no reprovisioning was performed or required. Detached supervision remains an explicit deployment composition and opt-in. These results do not enable it by default for other deployments. Component-level cancellation-after-reattachment and identity-negative/PID-reuse checks remain covered by their focused regression suites; they are distinct from this two-harness process-restart acceptance.


## Optional project-bound credential broker composition

The installed deployment now exposes `create_installed_supervisor_project_github_broker_factory()` for deployments that have separately prepared trusted project-bound GitHub metadata operations. It creates the local PostgreSQL task repository and returns the callback that selects an operation using the persisted task/attempt snapshot. Supply that callback explicitly to `run_installed_supervisor_bootstrap(broker_invocation_service_factory=...)`; omitting it preserves the existing no-broker behavior.

Each operation can be built with `create_project_github_repository_metadata_operation()` using application-controlled credential-reference and authorization-policy files, explicit provider instances, and project-specific lifecycle/audit directories. The project policy must explicitly allow the exact fixed metadata operation. Never source any of these inputs from task metadata, harness arguments, or model output. Protect configuration paths with the same installer/application trust boundary as the deployment; the builder does not independently attest arbitrary caller-supplied paths.

This is composition support only. The default installed entrypoint does not create or pass the callback, and managed credential delivery remains disabled unless an operator deliberately opts in. Native AppContainer MCP acceptance and real credential-operation verification remain separate gates.
