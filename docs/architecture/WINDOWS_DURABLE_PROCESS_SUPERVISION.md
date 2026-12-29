# Windows durable native-process supervision

## Status

**Historical design record; superseded by the implemented provider boundary.**
This document captures the original M31 safety proposal and implementation
sequence. Its early status statements and planned acceptance gates describe
the design stage, not the current runtime state. For current composition,
capability-driven recovery, and verified behavior, see
`EXECUTION_PROVIDER_BOUNDARY.md`, `INDEPENDENT_WORKER_SERVICE.md`, and
`WINDOWS_SUPERVISOR_BOOTSTRAP.md`.

The detached Windows supervisor remains an experimental opt-in provider,
not the default execution path. Native Hermes worker-restart acceptance passed
on the target Windows machine. OMP launch, completion, durable output, and
terminal acknowledgement were verified, but OMP restart acceptance was not
exercised and is not a release gate. No boot-start worker or Linux
implementation is introduced by this optional provider.

## Problem

The current adapter starts a native CLI with stdout connected to a pipe read
by a Python thread owned by the worker process. Its process handle, reader,
redactor state, and cancellation path are all in memory. If the worker exits,
the replacement worker cannot safely reconstruct those objects. A PID alone
is not a process identity, and reopening a process by PID can target an
unrelated process after PID reuse.

Redirecting native output straight to a durable file is not an acceptable
shortcut. It would bypass the existing streaming redaction boundary and could
persist credential-bearing output before the coordinator can redact it.
Persisting command lines or environment snapshots can also disclose prompts,
credentials, or other sensitive execution context.

## Proposed boundary

Introduce a small, same-user Windows supervisor host as a separate process.
It is launched on demand by the worker for an execution and is not a general
purpose worker. The supervisor owns the native child process, its OS process
handle, stdout/stderr pipe, bounded output capture, redaction state, and
cancellation operation. The worker communicates with it over a local named
pipe using a versioned, length-bounded message protocol.

The supervisor must not be placed in a Job Object whose close semantics kill
it when the worker exits. The child and supervisor lifetime relationship must
be explicit and tested. The supervisor owns the child for the duration of the
native execution; the worker is a reconnecting client, not the process parent
that owns the only usable process handle.

The supervisor is started only when dispatch requires it. It exits after
terminal state has been durably acknowledged and a short bounded disconnect
grace period expires. A crashed worker therefore does not require a permanent
background service, while a crashed supervisor results in fail-closed
reconciliation rather than guessed process ownership.

## Identity and durable record

Every supervised execution receives a cryptographically random supervisor
instance ID and a separate reconnect capability. The durable record contains
only the minimum non-secret fields required to find and verify the supervisor:

- protocol version and execution ID;
- supervisor instance ID and endpoint identifier;
- supervisor PID plus process creation time;
- native child PID plus process creation time;
- normalized executable path and executable file identity where available;
- a digest of the exact argument vector, working directory identity, and
  non-secret launch policy (never the raw prompt or environment);
- output spool relative path, byte limit, and monotonically increasing
  capture sequence;
- task, attempt, harness, worker owner, and lifecycle timestamps;
- terminal exit status and capture-complete marker when known.

The record must not contain raw command arguments, prompts, environment
values, credential values, reconnect capabilities, or unredacted output.
Reconnect capabilities are protected separately using current-user Windows
DPAPI protection and restrictive directory/file DACLs. The record is
integrity-protected and atomically replaced; incomplete writes are rejected.
All paths remain under the configured supervision root and symlinks/reparse
points are rejected.

PID verification is never sufficient. Before any attach, poll, or terminate
operation, the supervisor verifies process creation time and executable
identity against the record using OS process handles. If any value cannot be
read or differs, the operation is refused. The supervisor itself also
verifies its own instance ID and creation time before serving a reconnect.

## IPC and authorization

The named pipe is local-only and has an explicit protected DACL for the
current user SID and supervisor identity. It rejects remote clients,
unexpected message sizes, unknown protocol versions, duplicate JSON keys,
invalid execution IDs, and unknown message types. The server obtains the
client PID from the pipe and verifies the client's process identity and user
token before accepting state-changing operations.

The reconnect capability is bound to one execution and one supervisor
instance. It is never logged or placed in ordinary task/attempt metadata.
A reconnect request must prove both authenticated same-user client identity
and possession of that capability. The capability is one-use per connection
establishment but can be reissued only through the protected durable record
after validating the supervisor identity. No request may change the
executable, arguments, working directory, or execution identity after launch.

The protocol exposes only status, bounded output reads, graceful cancel,
force-cancel after a policy-defined grace period, and terminal acknowledgement.
It is not a general shell, process launcher, or arbitrary PID-control API.

## Output and secret handling

The supervisor owns the child stdout/stderr pipe and streams output through
the bounded redaction contract before writing any durable spool. It never
writes raw child output to disk, a crash dump, diagnostic log, or IPC error
response. If redaction cannot be initialized, overflows, or fails, the
supervisor discards the spool, marks capture failed, and terminates the child
according to the cancellation policy.

The supervisor must not receive credential values through command arguments,
environment variables, the manifest, or IPC. If a future harness credential
channel is enabled, the credential broker must explicitly provision a
short-lived redaction context to the supervisor through a protected
same-user channel; until that is implemented and tested, managed credential
delivery remains disabled for Hermes and OMP. The coordinator retains its
second redaction pass before result persistence.

Output reads are sequence-numbered and bounded. The worker may resume reading
from its last acknowledged sequence without duplicating or skipping data.
The spool has a strict byte cap and retention policy. Terminal output is
acknowledged only after the execution result and task/attempt terminal state
are durably persisted. The supervisor must not delete the spool before that
acknowledgement.

A task in `waiting` is terminal for its current execution attempt: the
attempt result and captured output are durable and the detached supervisor may
be acknowledged. The task itself is not terminal and may later transition back
to `executing` for another attempt. Supervisor reconciliation therefore treats
`waiting` as a valid finalized task/attempt pair for per-execution ACK evidence.

## Lifecycle and failure rules

1. Prepare: persist dispatch intent and a pending supervisor identity before
   launching the supervisor. A pending record is not evidence that a child
   exists.
2. Launch: supervisor creates the native process with a fixed, validated
   launch request and records process creation identity before reporting
   started. Ambiguous launch outcomes are quarantined; never redispatched.
3. Attach: replacement worker verifies record integrity, current-user
   ownership, supervisor PID creation time, supervisor instance ID, pipe
   endpoint, reconnect capability, and child process identity before polling.
4. Poll: status and output sequence are read from the supervisor. A stale
   heartbeat is not proof of process exit.
5. Cancel: cancellation is sent to the verified supervisor, which acts
   through its retained process handle. A worker must never use PID-only
   taskkill as restart recovery.
6. Finalize: coordinator persists terminal result and task/attempt state;
   only then does it send terminal acknowledgement and allow spool cleanup.
7. Uncertain: missing supervisor, identity mismatch, corrupt record,
   redaction failure, sequence gap, or ambiguous child state leaves the
   execution and native-session affinity quarantined for explicit
   reconciliation. No new task may reuse that session.

A supervisor restart is not initially supported. If the supervisor exits
unexpectedly, the system may inspect process evidence read-only, but it must
not claim it can resume output capture or safely cancel a child unless a
separately verified OS handle/containment design proves that operation.
The first production implementation prefers an uncertain execution over an
unsafe recovery attempt.

## Implementation slices and acceptance gates

### M31.1 — Protocol and identity primitives

- Define strict versioned manifest and IPC message contracts.
- Implement DPAPI-protected reconnect capability storage and protected
  supervision-root validation.
- Implement Windows process identity inspection using process handles,
  creation time, image path, and executable file identity.
- Unit-test malformed records, PID reuse, changed image, path traversal,
  reparse points, duplicate JSON keys, capability mismatch, and message limits.
- No Hermes/OMP adapter capability change in this slice.

### M31.2 — On-demand supervisor host

- Add a minimal supervisor executable/module launched detached from the
  worker, with explicit same-user identity and no boot trigger.
- Add named-pipe DACL, client-token/PID verification, protocol versioning,
  bounded requests, and reconnect tests.
- Prove worker exit does not terminate the supervisor or its child; prove
  supervisor exit is reported as uncertain.
- Prove there is no raw-output spool and redaction failure discards output
  and terminates the child.

### M31.3 — Adapter integration

- Move process ownership and output capture behind the supervisor protocol.
- Keep Hermes and OMP command construction native and unchanged in semantics.
- Implement status, incremental output, cancellation, and terminal
  acknowledgement through the supervisor.
- Advertise LIVE_PROCESS_REATTACHMENT only after all identity, IPC,
  output-security, and lifecycle gates pass.

### M31.4 — Target-Windows crash/restart acceptance

- Start a real Hermes execution and terminate only the worker process.
- Start a replacement worker with the same configured worker identity.
- Verify it reattaches to the exact supervisor and native child, reads
  non-duplicated output, and finalizes the original attempt.
- Repeat for OMP.
- Exercise cancellation after worker replacement.
- Negative tests prove PID reuse, wrong user, altered manifest, wrong
  executable, missing supervisor, and supervisor crash all fail closed.
- Verify normal frank commands do not start the supervisor and no
  supervisor remains after all executions are acknowledged.

Until M31.4 passes on the target Windows machine, Hermes and OMP continue to
declare no live-process-reattachment capability. Durable native-session
affinity remains separate from process supervision and is never itself
evidence that a process can be reattached.


## M31.1 implementation status

The first code slice adds
`integrations/windows_process_supervision.py` with a strict version-1
`SupervisorManifest` contract. It enforces an exact field allowlist,
duplicate-key rejection, a 64 KiB encoded-size bound, positive process
identifiers/timestamps, lowercase SHA-256 identity digests, an absolute
Windows executable path, a relative output path that cannot escape the
supervision root, and a small explicit lifecycle-state set. The record has
no fields for prompts, raw arguments, environment values, credentials,
reconnect capabilities, or output contents.

`tests/test_windows_process_supervision.py` covers canonical round-trip,
path traversal, invalid executable paths, duplicate/unknown/missing fields,
invalid process identity values, invalid states, and size limits.

A second M31.1 slice now defines SupervisorRequest, a strict worker-to-
supervisor IPC request envelope. It accepts only status, bounded incremental
output reads, cancellation, and terminal acknowledgement; arbitrary process
launch or PID-control operations are not part of the protocol. Requests carry
a 256-bit URL-safe execution capability, a lowercase UUID request identifier,
the execution identifier, and an explicit protocol version. Output reads
require a non-negative sequence cursor and a byte limit capped at 256 KiB.
The complete JSON message is capped at 1 MiB, rejects duplicate/unknown/
missing fields, and rejects output-read fields on other operations. The
capability is carried only in the IPC request and remains excluded from the
durable manifest.

The focused suite now covers valid operation round-trips, capability
separation, invalid request fields, duplicate/unknown fields, output bounds,
and message-size limits. This remains a serialization contract: it does not
authenticate the capability, open a named pipe, or implement response
messages or DPAPI storage.

The M31.1 implementation now also exposes current-user DPAPI protection
and unprotection helpers for exactly 32-byte reconnect capabilities. The
execution ID is supplied as DPAPI optional entropy, binding decryption to the
same execution identifier. The helpers fail closed on malformed inputs and
DPAPI errors, and have focused tests for round-trip, wrong-execution binding,
invalid plaintext/blob sizes, and invalid execution identifiers. They load
pywin32 lazily and remain Windows-only unless a test backend is injected.
DPAPI protects the capability bytes; it does not replace restrictive DACLs
on the file/directory that will hold the protected blob. Atomic protected
storage and supervision-root validation remain outstanding.

This is only the serialization/validation contract. It does not yet provide
atomic protected storage, manifest integrity authentication, native process
identity inspection, named-pipe IPC, a supervisor host, output redaction, or
process reattachment. No adapter recovery capability is enabled by this slice.


The next storage foundation extends the existing handle-anchored Windows
file adapter with parent-relative, create-new file creation. It uses native
`NtCreateFile` with `FILE_CREATE` (so an existing name is never overwritten),
`FILE_OPEN_REPARSE_POINT`, and zero share access while the creator owns the
handle. The new file inherits the already-verified parent directory DACL.
This is only a safe file-creation primitive: the DPAPI capability store,
write/flush/read-back lifecycle, inherited file-DACL verification, and
crash-incomplete-file handling are not implemented yet. It does not use
path-based file creation or replacement.


## Protected reconnect-capability storage slice

`WindowsReconnectCapabilityStore` now builds on the native parent-relative
create-new file primitive. The caller must supply an already-open directory
handle plus its expected file identity and exact protected DACL, and the
expected inherited file DACL. The store revalidates the directory before each
operation, creates a deterministic execution-scoped filename with
`FILE_CREATE` (never overwriting an existing or incomplete file), writes only
the DPAPI-protected blob, flushes it, closes and reopens it relative to the
same trusted directory handle, and verifies regular-file type, non-reparse
status, file identity, exact file DACL, and byte-for-byte read-back. Loading
repeats the handle/type/DACL checks before DPAPI unprotection.

This slice does not provision the supervision root or compile its DACL; it
requires the provisioning transaction to supply verified handles, identities,
and exact DACL policy values. An interrupted write intentionally leaves an
unusable file that blocks retry for that execution; automatic cleanup or
replacement is not attempted. The portable tests use a filesystem-backed
adapter and fake DPAPI, so target-Windows DPAPI and native ACL inheritance
still require opt-in verification. No process reattachment capability is
enabled.


The pywin32 integration review corrected the `CryptProtectData` call to its
actual argument contract: description, execution-bound optional entropy,
reserved value, prompt structure, and flags. The injected test backend now
requires that exact signature. This correction is necessary but is not a
substitute for running the DPAPI round-trip against native Windows pywin32.


A native Windows integration test now exercises the capability store through
the concrete pywin32 handle adapter. It observes the actual temporary storage
directory identity and DACL, creates a probe file relative to that open
directory handle to observe the inherited file DACL, and then verifies a real
DPAPI store/load round-trip plus rejection under a different execution ID.
This validates the handle-backed storage path and observed inheritance on the
test directory; it does not itself provision or certify the production root's
restrictive DACL.

The native capability-store verification now passes on the target Windows
machine: real current-user DPAPI protection/unprotection, handle-relative
create/open, and equality of the created file DACL with the DACL observed on a
probe file inherited from the same verified directory. The focused suite
reported 124 passed and 4 skipped (user-reported, 2026-12-22). This does not
close M31.1: native process identity inspection and protected supervision-root
provisioning remain outstanding.

## Native process identity primitive

`integrations/windows_process_identity.py` now provides a read-only,
handle-bound Windows process identity inspector. It opens the requested PID
with `PROCESS_QUERY_LIMITED_INFORMATION`, reads the process creation
FILETIME and image path from that same process handle, then opens the reported
image with `FILE_FLAG_OPEN_REPARSE_POINT` and derives volume serial/file index
from the file handle. Reparse-point image targets are rejected. The process
handle is closed on every success and failure path.

The immutable identity record contains PID, creation time, normalized image
path, image volume serial, and image file index. Verification compares every
field, so a recycled PID or changed executable object is rejected. The
inspector does not terminate, attach to, or otherwise control processes.
Portable fake-backend tests cover creation-time/PID-reuse changes, image path
and file identity changes, reparse points, invalid PIDs, and handle closure.
A target-Windows integration test inspects and re-verifies the current process.

This is an identity primitive only. It does not yet prove that the path opened
for file identity is the exact image section mapped by the process under all
filesystem redirection/reparse scenarios, nor does it authenticate the
supervisor record or named-pipe client. No process reattachment capability is
enabled by this change.


## Native process identity verification update

The combined target-Windows focused suite now reports **137 passed and 4 skipped** (user-reported, 2026-12-22) across `test_windows_process_identity.py`, `test_windows_process_supervision.py`, `test_windows_nt_relative_open.py`, `test_windows_acl_pywin32_handles.py`, and `test_process_harness_adapters.py`. The native process identity inspector and its current-process verification passed together with the DPAPI capability-store and handle-relative file/ACL coverage. The four opt-in/environment-dependent skips remain skips; this result does not establish root provisioning, authenticated named-pipe IPC, supervisor hosting, or process reattachment.


## Handle-anchored supervision-root provisioning

integrations/windows_process_supervision_root.py adds WindowsSupervisionRootProvisioner. The caller must hold an already-open trusted parent directory handle and provide its expected file identity, the exact child name/path, and a reviewed ProvisioningAclPolicy. The provisioner compiles and validates the allow-list before mutation, creates exactly one new child relative to the parent handle with create-new semantics, rejects non-directory/reparse results, applies the protected DACL through the created handle, verifies identity stability and exact DACL read-back, then returns a lease retaining that same directory handle. The attestation includes the directory identity and the corresponding inherited file-DACL SDDL expected by the reconnect-capability store.

It does not create or validate parent directories, choose the production supervision-root location or principal set, or provide a durable transaction journal. A failed DACL application/read-back closes the handle and leaves the new directory untrusted; the implementation deliberately does not delete, reuse, or repair it. This prevents a later run from treating an ambiguous partial root as secure. Fake-adapter tests cover parent identity changes, wrong policy paths, reparse/non-directory results, and DACL mismatch. An opt-in native Windows test exercises actual parent-relative directory creation and handle-based DACL application/read-back under a temporary test directory. No process reattachment capability is enabled.

The combined focused target-Windows suite subsequently passed with 147 passed, 4 skipped (user-reported, 2026-12-22) after adding the parent-relative create-new directory primitive. This count predates the supervision-root provisioner tests added in the same development slice; those new tests still require local execution.


## Protected-DACL semantic read-back verification

Windows may format the same security descriptor with well-known SID aliases
(for example, SYSTEM as `SY`) and may report the auto-inherited descriptor
control marker `AI`. Raw SDDL string equality therefore rejects valid
read-back despite an unchanged allow-list. The shared
`protected_dacl_sddl_matches` comparison canonicalizes only these formatting
differences. It requires the DACL to remain protected (`P`) and compares
every ordered ACE's type, inheritance flags, rights, object/inherited-object
GUID fields, and resolved SID. It rejects unprotected descriptors, extra or
missing ACEs, changed principals, rights, inheritance, and unsupported DACL
control flags. The comparison is used by both the handle-based ACL backend
and supervision-root provisioner.

The focused ACL, supervision-root, and pywin32 handle tests passed with
**42 passed, 5 skipped** (user-reported, 2026-12-22). The opt-in native
supervision-root integration test was skipped in this run; its actual
Windows create-and-protect verification remains outstanding. This result
does not enable process reattachment.


## Native supervision-root verification

The opt-in target-Windows integration test passed with **7 passed**
(user-reported, 2026-12-22). The test exercised the real pywin32 handle adapter:
create-new beneath an already-open parent directory, apply the protected
allow-list DACL through the created handle, verify directory identity/type,
and compare the read-back descriptor semantically. The comparison accepts
Windows SID aliases and the auto-inherited control marker while preserving
the exact protected ACE policy.

This closes the native verification gap for the root-provisioning primitive.
It does not select or provision the production root path/principal policy,
provide crash-safe provisioning recovery, or implement authenticated IPC or
the supervisor host. No live-process reattachment capability is enabled.


## M31.2 — Authenticated named-pipe transport (initial slice)

`integrations/windows_supervisor_ipc.py` provides a one-connection server
and synchronous client. The endpoint name is execution-scoped and restricted
to the private `\\\\.\\pipe\\frankenstein-supervisor-<uuid>` namespace.
The server requests the first pipe instance, rejects remote clients, uses
message mode, caps each framed message at 1 MiB, and applies a protected DACL
for the expected current-user SID plus an explicit medium-integrity mandatory
label. A client cannot dispatch merely by being the same user: the server
obtains the kernel-reported pipe client PID and impersonates the connected
client to read its actual thread token SID. This avoids reopening a PID to
infer the connecting client's identity. The SID is compared to the expected
user SID before parsing the request.

The request is then decoded through the strict `SupervisorRequest` parser.
The server verifies the execution ID and constant-time compares the
execution-scoped reconnect capability before invoking the caller's handler.
The request contract still limits operations to status, bounded output read,
cancel, and terminal acknowledgement; no launch or arbitrary PID-control
operation is exposed. The capability is supplied to the server as an
in-memory value and is not serialized by this module.

Portable fake-API tests cover accepted dispatch, wrong user, wrong execution,
wrong capability, malformed duplicate-key requests, endpoint namespace
validation, client framing handoff, and handle cleanup. An opt-in native
Windows round-trip test obtains the current user SID, creates the real pipe,
authenticates the client via impersonation, and exchanges one bounded
request/response. Its opt-in native Windows round-trip test passed with **15 passed** (user-reported, 2026-12-22). The native run exposed and resolved an important Win32 ordering requirement: the server must read the client's first message before calling `ImpersonateNamedPipeClient`, otherwise Windows returns `ERROR_CANNOT_IMPERSONATE` (1368). After authenticating the token SID and validating the request, the server flushes the response before disconnecting so the client consumes the queued message. The test now surfaces server-thread exceptions directly. The focused test commands are:

```powershell
.\\.venv\\Scripts\\python.exe -m pytest -q tests\\test_windows_supervisor_ipc.py tests\\test_windows_process_supervision.py
$env:FRANKENSTEIN_RUN_WINDOWS_SUPERVISOR_IPC_TESTS = "1"
.\\.venv\\Scripts\\python.exe -m pytest -q tests\\test_windows_supervisor_ipc.py
Remove-Item Env:FRANKENSTEIN_RUN_WINDOWS_SUPERVISOR_IPC_TESTS
```

The native integration test is verified on the target Windows machine. This transport
slice is not yet the supervisor host: it does not launch or detach a process,
load the capability from the DPAPI store, own a native child, maintain a
redacted output spool, implement cancellation, or demonstrate survival across
worker exit. A future host must also define bounded connection/read deadlines
and integrate the authenticated handler with durable lifecycle state. M31.2
remains in progress, and Hermes/OMP continue to advertise no live-process
reattachment capability.


## M31.2 — Redaction-first durable output spool

`integrations/windows_supervisor_capture.py` adds a platform-neutral bounded
output-spool primitive for the future Windows supervisor host. The caller
must create a new spool file through the verified supervision-root directory
handle and provide a preconfigured streaming `SecretRedactor`. Raw process
bytes are passed to the redactor first; only emitted redacted UTF-8 bytes are
framed and appended. Each record carries a monotonically increasing sequence
and bounded payload length. Every record is flushed and fsynced before its
sequence is exposed. Reads return complete records after a caller-supplied
sequence and enforce a per-response byte ceiling, allowing the worker to
resume reads without mutating the spool.

The total redacted payload is bounded. Invalid UTF-8, redactor errors, partial
writes, read inconsistencies, or quota exhaustion permanently invalidate the
capture object; callers must discard the spool through the trusted file handle
and cancel the child. The object never returns data after capture failure.
The stream remains caller-owned.

This first slice intentionally accepts only a newly created empty file. It
does not reconstruct its sequence index after supervisor-process restart,
persist acknowledgements, or prove that the caller's redaction context
contains every secret. The host must provision all secrets into the redactor
before reading child output, and managed credential delivery remains disabled
until that provisioning boundary is implemented. No raw prompts, argv, or
environment are serialized in spool records. The spool primitive does not
launch or own a child process and does not enable reattachment.


## M31.2 — IPC control-plane composition (implementation slice)

Added `integrations/windows_supervisor_control.py` as the execution control
plane hosted inside the future on-demand supervisor process. It composes the
authenticated reconnect pipe service with the redacted output spool and a
narrow child-process backend. The only request operations are the protocol's
existing status, bounded output read, cancellation, and terminal acknowledgement.

Status distinguishes a running child, a child whose output is still draining,
a fully terminal child with finalized redacted capture, and uncertain capture
failure. Output responses carry bounded base64-encoded spool batches and
sequence cursors. Cancellation is idempotent after child exit. Terminal
acknowledgement is rejected until both child exit and redactor/spool finalization
are established; after acknowledgement, further requests are rejected and the
pipe service can exit.

This module is deliberately not a supervisor launcher. It accepts an already
started child backend and an already secured spool. The separate-process
bootstrap, protected launch descriptor, supervisor/child manifest persistence,
native process ownership, pipe-reader thread, secure root policy, and worker
kill/reconnect acceptance are still outstanding. The child backend must not
be supplied by the worker process. No Hermes/OMP adapter capability is enabled.

Focused tests are in `tests/test_windows_supervisor_control.py`. Run them with
the existing M31.2 transport and capture suites after pulling the branch:

```powershell
.\\.venv\\Scripts\\python.exe -m pytest -q tests\\test_windows_supervisor_control.py tests\\test_windows_supervisor_capture.py tests\\test_windows_supervisor_ipc.py tests\\test_windows_process_supervision.py
```

The implementation is committed but awaits target-repository test verification.


## M31.2 — Bounded child-output pump (implementation slice)

Added `integrations/windows_supervisor_output.py` to drain stdout and stderr
concurrently while serializing all chunks through one redaction-first spool
writer. Each pipe has a dedicated reader thread; a bounded queue transfers
chunks to the single coordinator, which is the only caller of the streaming
redactor. Queue capacity and chunk size provide an explicit upper bound on
transient raw output held in memory. When the durable spool is slower than the
child, readers block on the bounded queue and pipe backpressure propagates
instead of accumulating unbounded buffers.

A pipe read error, spool write/redaction failure, or finalization error aborts
capture and invokes the caller-supplied child-cancellation callback. The pump
does not log raw output or exception details. The caller retains ownership of
the pipe streams and spool file; the cancellation callback must terminate the
owned child so blocked pipe reads can complete. This primitive does not launch
or own a process, persist a pump cursor, or recover a spool after supervisor
restart.

Focused tests are in `tests/test_windows_supervisor_output.py`. They cover
concurrent stream draining, configured memory bounds, single-start lifecycle,
pipe-read failure, and fail-closed cancellation on capture failure. Run with
the other M31.2 suites after pulling the branch:

```powershell
.\\.venv\\Scripts\\python.exe -m pytest -q tests\\test_windows_supervisor_output.py tests\\test_windows_supervisor_control.py tests\\test_windows_supervisor_capture.py tests\\test_windows_supervisor_ipc.py tests\\test_windows_process_supervision.py
```

The new pump tests are committed and await target-Windows verification.

## M31.2 — Native child-process ownership primitive

Added `integrations/windows_supervisor_child.py` as the narrow process backend
for the future on-demand supervisor. It launches an explicit argument vector
with `shell=False`, a copied environment, stdin disconnected, and distinct
stdout/stderr pipes. The returned object retains the `subprocess.Popen`
instance (and therefore its native process handle) inside the supervisor
process. Polling and cancellation use that retained object; cancellation
terminates, waits, and escalates to kill only if the grace period expires.
No PID is reopened for control and no command, environment, or prompt is
written to a durable record.

This primitive owns the launched process only; it does not claim descendant
tree containment. It does not launch the supervisor itself, persist the
manifest, open the reconnect pipe, provision redaction secrets, or recover
after supervisor exit. The host must start the output pump immediately and
must not acknowledge terminal completion until both pipes reach EOF and the
redacted spool is finalized. Managed credentials remain disabled.

Focused tests are in `tests/test_windows_supervisor_child.py`. The native
launch path is Windows-only; portable tests exercise ownership, cancellation,
timeouts, and pipe lifecycle through a fake process object.

## M31.2 — Supervisor execution runtime composition

Added `WindowsSupervisorExecutionRuntime`, the in-process lifecycle coordinator
intended to run inside the eventual on-demand supervisor executable. It starts
the concurrent output pump before exposing the IPC service, monitors the child
through its retained process handle, waits for both output streams and redactor
finalization, then keeps the authenticated service alive until the worker sends
terminal acknowledgement. It has no worker-disconnect idle timeout. IPC failure
cancels the child; capture failure prevents acknowledgement.

This is composition, not the detached host/bootstrap. It assumes the caller has
already securely provisioned the child, spool, complete redaction context,
execution-scoped capability, and pipe service. It does not persist or recover
the manifest, spawn/detach a supervisor process, or prove that the worker's
acknowledgement follows a database commit. Those are explicit remaining gates.

## M31.2 — Live process manifest construction

Added `build_supervisor_manifest()` to derive the strict versioned manifest
from inspected supervisor and child process identities plus the already
verified working-directory file identity. It records process creation times,
executable file identity, and SHA-256 digests for argv and working-directory
identity. Raw arguments—including prompts—are never serialized. The factory
rejects PID mismatches and invalid process identity data.

This only constructs validated manifest bytes in memory. Durable, atomic
manifest persistence and state transitions are still unimplemented; the
factory does not prove the process image section identity beyond the existing
inspector's documented file-identity limitations.


### IPC reconnect boundary hardening

The execution-scoped pipe service now distinguishes a client disconnect while
waiting for the initial bounded request frame from failures after request
receipt. A pre-dispatch disconnect closes that pipe instance and recreates the
same endpoint so the worker can reconnect without cancelling the live child.
Authentication failures, malformed requests, handler failures, and response
delivery failures remain fatal and require quarantine because their state may
be ambiguous. This does not claim recovery after a request was dispatched or
after the supervisor process itself exits.


### Immutable durable manifest storage

Added `WindowsSupervisorManifestStore`. It creates one execution-keyed
manifest file relative to the already-open supervision-root handle using
create-new semantics, checks regular-file and exact inherited-DACL properties,
flushes the bytes, reopens through the same parent handle, verifies file
identity, and parses/compares the complete read-back. Loads repeat root, file,
DACL, size, schema, and execution-key validation. Existing files are never
overwritten; incomplete or malformed records fail closed.

The manifest is intentionally immutable in this slice. Lifecycle changes
must be represented by separately versioned durable records rather than
in-place JSON mutation. This store does not yet provide an authenticated
transition journal, directory enumeration/recovery scan, spool index recovery,
or a detached supervisor bootstrap. The file's DACL protects it from other
principals; this is not a claim of tamper resistance against a malicious
process running as the same Windows user.


Manifest persistence now uses a versioned HMAC-SHA256 envelope keyed by the
32-byte execution-scoped reconnect capability. The execution ID is included
in the domain-separated MAC input; load verifies the MAC in constant time
before parsing and checking the embedded execution identity. The capability
is supplied by the caller from the separate DPAPI-backed capability store and
is never embedded in the manifest envelope. This detects modification when
the capability remains confidential, but does not defend against a malicious
process running as the same Windows user that can retrieve the DPAPI secret.


**M31.2 authenticated-manifest verification (2026-12-22):** The target-Windows focused supervision suite passed with **114 passed, 1 skipped** (user-reported). This includes create-once manifest persistence, HMAC-authenticated read-back, rejection with an incorrect execution capability, and the surrounding manifest-factory, IPC, runtime, child ownership, output capture, control-plane, and process-identity tests. Authentication is verified before parsing the embedded manifest. This detects modification when the execution capability remains confidential; it does not protect against a malicious same-user process that can retrieve the DPAPI-protected capability. The manifest remains immutable and does not provide lifecycle journaling, directory recovery scanning, spool-index recovery, detached bootstrap, or worker-restart reattachment. Hermes and OMP remain fail-closed without live-process reattachment.


## M31.2 — Authenticated append-only lifecycle journal (verification pending)

Added `WindowsSupervisorJournalStore` and `SupervisorJournalRecord`. Each lifecycle transition is a separate create-new file beneath the already-open, identity- and DACL-verified supervision root. Records are authenticated with HMAC-SHA256 using the execution capability, include a monotonically increasing sequence and predecessor-envelope digest, and are flushed before read-back verification. The transition graph is constrained to `starting -> running -> terminal|uncertain` and `uncertain -> terminal`; terminal is final. `verify_through()` verifies every record up to a caller-supplied durable high-water mark, including authentication, sequence, predecessor hash, and transition order. Missing records, gaps, tampering, invalid transitions, and wrong capabilities fail closed. This slice intentionally does not enumerate the directory or discover records beyond the supplied high-water mark, so it does not yet establish autonomous crash recovery or detection of an uncommitted trailing record. Target-Windows verification is pending.


**M31.2 authenticated lifecycle journal verification (2026-12-22):** User-reported focused target-Windows suite result: **118 passed, 1 skipped**. The authenticated append-only journal tests pass alongside the manifest store, manifest factory, IPC reconnect service, runtime, child ownership, redacted output capture, control plane, and process identity tests. Verified coverage includes sequential lifecycle append/read-back, hash-chain validation, permitted transitions, missing sequence rejection, tamper detection, and wrong-capability rejection. The journal verifier remains bounded by a caller-supplied durable high-water mark; autonomous directory discovery and crash recovery are not yet established.


## M31.2 — Handle-anchored journal discovery (verification pending)

Added native directory enumeration using NtQueryDirectoryFile against the already-open supervision-root handle. The ACL adapter exposes only the names returned by that handle-based operation; it does not construct a directory pathname or reopen the directory. The supervision-root handle access mask now includes FILE_LIST_DIRECTORY. WindowsSupervisorJournalStore.discover() filters the hashed execution-specific prefix, validates the fixed-width sequence filenames, requires a contiguous sequence beginning at one, and authenticates and verifies the entire discovered hash chain. A missing sequence, malformed matching filename, partial/tampered record, wrong capability, or invalid transition fails closed. Other executions' records are ignored. A discovered valid tail is not by itself proof that the corresponding task/attempt transition committed; caller reconciliation against durable orchestration state remains mandatory. Native Windows enumeration test is opt-in. Target-Windows verification is pending.
