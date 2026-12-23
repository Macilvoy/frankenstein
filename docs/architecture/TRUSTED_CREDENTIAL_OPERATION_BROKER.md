# Trusted Credential-Operation Broker

**Status:** Architecture, internal GitHub metadata handler, transport-independent protocol framing, immutable dispatch, persisted execution binding, and in-process invocation composition are implemented. M28.40–M28.42 establish and verify the Windows isolation primitives. M28.44 adds an execution-scoped Windows broker named-pipe transport that authenticates the actual AppContainer process token and Job Object membership before reading request bytes. M28.45 adds opt-in AppContainer profile ownership, suspended AppContainer process creation, and supervisor-lifecycle broker endpoint composition with cancellation of blocked synchronous I/O. M28.46 adds the stdio MCP bridge for the fixed GitHub metadata operation. Default detached execution is unchanged; native Hermes/OMP MCP acceptance, target-machine compatibility acceptance, and managed credential delivery remain outstanding; delivery stays disabled.  
**Scope:** Phase 3 credential foundations integrated with Phase 5 authorization and Phase 6 harness execution  
**Platform sequence:** Windows first; preserve portable contracts for later platforms

## 1. Purpose

Allow model-driven work to perform narrowly defined authenticated operations without giving a model-controlled harness access to the underlying credential.

The broker is a trusted application service. It receives a typed operation request from Frankenstein's orchestration boundary, resolves and uses the credential inside trusted code, and returns only a bounded, schema-validated result. The model never receives a credential value, authentication header, provider object, or reusable authenticated client.

This is not a general-purpose credential proxy.

## 2. Threat model and trust boundary

Assume the model-controlled harness can:
- Read its own process arguments, environment, files, stdin, and tool results.
- Invoke tools repeatedly and submit malicious or oversized arguments.
- Attempt prompt injection, confused-deputy behavior, replay, and privilege escalation.
- Cause malformed requests, cancellation, crashes, and partial output.

The broker and its registered handlers are trusted application code, outside the harness process and outside model control. The orchestrator, policy composition, credential providers, and broker IPC endpoint are trusted only to the extent that their process identity and access controls are verified.

The broker must not:
- Send secret values through harness stdin, environment, command-line arguments, files, or model-visible IPC.
- Return credentials, authorization headers, raw provider/client objects, unrestricted environment state, or unfiltered provider responses.
- Accept arbitrary shell commands, scripts, executable paths, dynamic handler names, arbitrary URLs, or caller-supplied code.
- Expose a generic authenticated HTTP client or a reusable session.

## 3. Request path

1. The model requests a registered operation using its stable operation ID and structured arguments.
2. The orchestrator binds the request to the current execution, project, task, role, harness, requester, and authorization snapshot. The model cannot supply or override these identities.
3. The broker resolves the operation registration from trusted application configuration.
4. The broker validates the request against the operation's strict input schema and limits.
5. The broker revalidates user, project, task, and operation/recipient authorization. Missing policy layers deny access.
6. Only after authorization, the broker resolves the exact credential reference required by the registered operation.
7. The trusted handler performs one bounded operation and checks cancellation, timeout, and credential lifecycle state as applicable.
8. The broker validates and bounds the result against the operation's output schema, applies secret filtering, records a safe audit outcome, and returns the result.
9. The caller receives only the validated result or a stable, non-sensitive error code.

No credential lease is created for, or exposed to, the general-purpose harness. Credential material remains within the broker's trusted handler lifetime and is released promptly.

## 4. Operation registry

Each operation is registered by trusted application code/configuration. The registry is immutable for the lifetime of a broker instance; dynamic registration from models, harnesses, projects, or task data is prohibited.

A registration must define:
- Stable, namespaced operation ID and version.
- Trusted handler implementation.
- Exact credential reference or resolver selector; no model-controlled credential ID.
- Strict input schema with unknown fields rejected.
- Strict output schema with unknown fields rejected.
- Maximum request and response sizes.
- Execution timeout and cancellation behavior.
- Required authorization action, project/task scope, and permitted requester/recipient kinds.
- Rate/concurrency limits where relevant.
- Safe error mapping and audit metadata policy.
- Idempotency/replay policy for operations with side effects.

Input schemas must reject duplicate or ambiguous fields, invalid types, non-finite numbers, unbounded strings/collections, and unsupported encodings. Schemas must not allow arbitrary URLs, headers, filesystem paths, SQL, shell fragments, or code unless a reviewed operation has a narrowly constrained field with an explicit allowlist and validation contract.

## 5. Authorization and identity

Authorization is evaluated for the concrete operation, not merely for the credential in general. The decision is bound to:
- Authenticated local requester/process identity.
- Execution ID and attempt.
- Project and task IDs.
- Role and harness identity.
- Operation ID and version.
- Credential reference identity and scope.
- Validity interval and, where applicable, a one-time request identifier.

The broker obtains execution and requester identity from trusted orchestration state and the authenticated IPC peer, never from untrusted operation arguments. A model cannot widen a grant by changing request fields.

Every applicable policy layer must explicitly return literal `True`; missing, throwing, stale, or ambiguous policy results deny the operation. Revalidate immediately before credential resolution and handler invocation. Revocation and expiration must block subsequent calls. Active calls need an explicit cancellation/termination strategy and must not claim to erase bytes already read into process memory.

## 6. Windows-first transport

The initial implementation must use local IPC with an authenticated **process security boundary**, not merely a same-user boundary. A Windows named pipe remains the preferred transport, but its DACL must authorize a security identity unique to the intended harness execution (or a separate trusted service identity). A user-SID-only ACL is explicitly insufficient.

The current worker topology does not yet provide that distinction:
- The Windows Task Scheduler worker runs with the current user's interactive token and least privilege; it is not a separately identified Windows service.
- `ProcessHarnessAdapter` launches native harnesses with ordinary `subprocess.Popen`, so they inherit the worker's user token. `close_fds=True` prevents ordinary handle inheritance but does not create a process-security boundary.
- Worker status and graceful-stop files are same-user operational channels. Their protections and worker-ID values are not authentication against another process running as that user.
- A named pipe ACL granting the current user's SID therefore grants access to both the worker and its model-controlled harness processes. Pipe-name secrecy, process names, command lines, parent-PID claims, and a PID supplied in a request do not repair that gap.

The broker must not create a listener until a harness process can be given and retain a distinct Windows security identity that unrelated same-user processes do not possess. The current preferred design candidate is a per-execution Windows AppContainer identity, subject to a compatibility spike:
1. Create a unique AppContainer profile/package SID for the execution. Do not reuse a shared package SID across unrelated executions.
2. Launch the harness under that AppContainer token. Create it suspended, place it in a worker-owned Job Object before resuming it, and configure the job to prevent breakaway and terminate contained processes when the execution is torn down. Do not grant the harness access to the Job Object handle.
3. Create a per-execution named pipe whose DACL grants the interactive user SID and the unique AppContainer package SID. Both are required by the AppContainer dual-principal access check. The worker hosts the server; the harness and its intended helper processes may connect as the narrowly scoped broker client. The user-SID ACE means a same-user non-AppContainer process may also open the pipe, so the DACL is only an initial access gate—not peer authentication.
4. Before reading or parsing any request bytes, obtain the client PID with `GetNamedPipeClientProcessId`, inspect the actual client token (including its AppContainer/package SID), and verify that the process belongs to the execution's Job Object. Never trust a PID, package name, task ID, or execution ID supplied in the message. Disconnect clients with a missing/mismatched token identity, stale process, or wrong job membership.
5. Use `PIPE_REJECT_REMOTE_CLIENTS`, non-inheritable handles, strict protocol-v1 framing, bounded I/O/deadlines, and per-connection execution binding. The pipe name is an address, not a credential.
6. Bind the pipe instance to the task/attempt selected by trusted worker state at creation. The wire request continues to carry only request ID, operation ID, and operation arguments. It cannot select another task, project, attempt, credential, or execution.
7. Expose only explicitly registered operation IDs and operation-specific schemas through this bridge. The harness may request an allowed operation, but it never receives the internal dispatcher, credential resolver, provider, reusable authenticated client, or a general-purpose authenticated endpoint.

The AppContainer candidate is not approved for implementation until compatibility testing confirms that each supported harness can perform its required filesystem, checkout, network, configuration, and helper-process work without weakening the boundary. A dedicated low-privilege Windows account/service identity is the fallback isolation profile if AppContainer restrictions are incompatible. If neither profile can be enforced, broker IPC and managed credentials remain disabled for that harness.

The transport contract must:
- Authenticate the actual client process token and its execution-scoped security identity before accepting requests.
- Bind each connection to exactly one execution identity established by trusted worker state.
- Use framed, versioned messages with strict maximum frame sizes.
- Reject unknown protocol versions, fields, operation IDs, and malformed frames.
- Enforce request deadlines, cancellation, and connection teardown.
- Reject remote clients and avoid inheritable handles or permissive default ACLs.
- Keep secrets entirely on the broker side of the IPC boundary.


### 6.1 Versioned message contract

core/credentials/broker_protocol.py defines a transport-independent protocol (version 1). Requests contain exactly version, request_id, operation_id, and arguments. Responses contain exactly the common version/request ID/outcome fields plus either a bounded result object or a stable error code. Request frames are capped at 16 KiB and response frames at 64 KiB. Decoding requires strict UTF-8, rejects duplicate JSON keys, non-finite numbers, unknown envelope fields, unsupported versions, malformed identifiers, and invalid message shapes.

The wire request intentionally contains no execution, task, project, role, harness, requester, credential, or authorization identity. The future trusted bridge must obtain those values from authenticated process/connection state and persisted orchestration state; it must never accept them from message arguments as identity claims. Operation-specific argument validation remains the registered handler's responsibility.

This protocol is framing and validation only. It does not authenticate a peer, establish a trusted caller, prevent same-user harness processes from connecting, enforce deadlines/cancellation, or authorize an operation. No listener or harness-facing tool is created by the protocol module.


### 6.2 Immutable registry and trusted dispatcher

`core/credentials/broker_dispatch.py` adds an application-composed immutable operation map and a transport-independent dispatcher. The registry accepts only explicit trusted registrations, rejects duplicate/invalid operation IDs and handlers without an `execute` method, snapshots registrations at construction, and exposes no mutation API. The dispatcher resolves only exact registered IDs, passes the validated argument object to the registered handler, and receives `BrokerExecutionContext` as a separate trusted call parameter. It never constructs that context from request arguments. Unknown operations and handler failures map to stable non-sensitive errors; invalid/non-JSON result objects fail closed.

This is not yet a process boundary. The dispatcher is an in-process trusted component and must only be called by the future authenticated orchestrator bridge. Its constructor is not a plugin or model-facing registration surface. The current GitHub handler remains unregistered by default; deployment composition must explicitly construct a registration from trusted project configuration.

### 6.3 Persisted execution-context binding

`PersistedBrokerExecutionContextFactory` resolves broker identity from the authoritative task repository. Its caller supplies only task and attempt selectors plus a service identity fixed during trusted composition. The factory requires the task to be EXECUTING and the selected attempt to remain the task's current attempt; it requires the attempt to be RUNNING with persisted `dispatch_state=started` and a non-empty `harness_execution_id`. Project, role, and harness are copied from the persisted task request and attempt assignment. Caller-supplied identity overrides are not accepted. The factory requires `get_broker_execution_snapshot`, which reads the task and selected attempt through one joined repository query. It does not combine separate task and attempt reads that could straddle a retry or lifecycle transition.

The factory fails closed for missing, stale, ambiguous, or inconsistent state. In particular, a dispatch intent in `starting` or `ambiguous` state is insufficient to establish a native execution identity. This binding prevents a future bridge from trusting model-supplied execution/project/task/role/harness claims, but it does not authenticate the IPC peer, authorize the operation, or prove that the requesting process belongs to the intended harness. The authenticated bridge must still establish requester/process identity and call the factory only after its own peer checks.

A same-user ACL alone is not sufficient proof of model isolation: any process controlled by the harness under the same user may be able to connect if it can discover or access the endpoint. The design must therefore ensure the model-facing harness cannot invoke the privileged broker endpoint directly. Requests must be mediated by a trusted orchestrator-side tool/IPC bridge that authenticates the caller and constrains operation selection. If this mediation cannot be enforced, the broker must remain unavailable to that harness.

The portable broker API must not depend on Windows-specific pipe types. Future Linux/macOS transports require their own peer-identity and permission verification before being enabled.


### 6.4 Trusted invocation composition

`core/credentials/broker_service.py` composes the persisted execution-context
factory with the immutable dispatcher. Each invocation accepts a validated
protocol request and task/attempt selectors, obtains one atomic persisted
execution snapshot, and dispatches with the resulting trusted context. A
missing, stale, inactive, or ambiguous execution is mapped to the stable
`execution_context_unavailable` response and the operation handler is not
called. The service and its dependencies are fixed at construction.

This is an in-process composition boundary, not process authentication. The
task and attempt selectors are routing selectors only; they do not assert
requester, project, execution, role, or harness identity. The service does not
accept those identity fields from the request. Only a future authenticated
orchestrator-side bridge may call this service. It must authenticate the IPC
peer first and must prevent model-controlled harness processes from reaching
the privileged endpoint directly. No listener, Windows pipe, harness tool, or
managed credential delivery is created by this milestone.


### 6.5 M28.40 Windows process-isolation decision

M28.40 inspected the actual worker and harness launch topology in
`integrations/windows_task_scheduler.py`, `integrations/worker_host.py`,
`integrations/process_adapter.py`, and the independent-worker architecture.
The worker is launched under the current user's interactive token. Native
harnesses are ordinary child processes launched with the same user token.
Consequently, a pipe DACL granting that user's SID cannot distinguish the
trusted worker from the model-controlled harness. The existing status and
control stores are explicitly same-user operational mechanisms and are not
security credentials.

**Decision:** do not implement a same-user-only named pipe, and do not treat
`GetNamedPipeClientProcessId` alone as authentication. A PID identifies the
connected process but does not establish its execution authorization or
prevent an unrelated same-user process from reaching a user-accessible pipe.
Likewise, pipe names, process names, command lines, parent PID, and caller-
supplied identity fields are not authenticators.

The preferred candidate for a compatibility spike is a unique AppContainer
identity per harness execution, coupled with a worker-owned Job Object and a
per-execution pipe ACL scoped to that AppContainer package SID. The bridge
must verify the connected process's actual token identity and Job Object
membership, then bind the pipe instance to one trusted task/attempt snapshot.
The harness and its helper processes can request only explicitly registered
operations through this narrow bridge; they cannot invoke the internal
dispatcher with caller-selected identity. The worker must create the harness
suspended, assign it to the Job Object before resuming it, prohibit breakaway,
and keep all privileged handles non-inheritable.

This is a design candidate, not a claim that AppContainer launch compatibility
or the complete Windows security sequence has been proven. The next
implementation gate is a Windows-only compatibility/security spike covering
the supported harnesses, helper processes, token inspection, Job Object
membership, pipe DACL behavior, teardown, and negative same-user connection
tests. A dedicated low-privilege Windows account/service identity is the
fallback if AppContainer cannot support a harness without weakening isolation.
No broker listener, tool registration, or managed-credential delivery is
enabled by this decision.


### 6.6 M28.41 AppContainer and Job Object primitive probe

`scripts/windows_appcontainer_probe.py` is an opt-in, standard-library-only
Windows diagnostic. Run it from the repository root with:

```powershell
.\.venv\Scripts\python.exe scripts\windows_appcontainer_probe.py
```

The probe creates a uniquely named temporary AppContainer profile with no
capabilities, creates a Job Object configured with
`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` and no breakaway flags, then launches
Windows `whoami.exe` suspended using
`PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES`. Before resuming the process,
it assigns the process to the job, verifies membership with
`IsProcessInJob`, and inspects the actual process token's
`TokenIsAppContainer` and `TokenAppContainerSid` values. It then resumes and
waits for the harmless probe process, closes the job/process handles, and
deletes the temporary profile. Output is machine-readable JSON; a failed
primitive or cleanup step produces a nonzero exit.

This probe deliberately does **not** launch a real harness, grant filesystem
or network capabilities, create a named pipe, test a pipe DACL, test helper
process behavior, or enable the broker. A successful result establishes only
that the target Windows installation supports this minimal AppContainer
launch/token-inspection/Job Object sequence for the system probe executable.
It does not establish that Codex, Hermes, Oh My Pi, or their helpers can work
inside the container. It also does not prove that an unrelated same-user
process cannot connect to a future pipe; that requires a separate negative
pipe-ACL test using a real AppContainer client and a same-user non-container
client.

The profile is temporary and uniquely named for each run. The script reports
profile deletion as a required check; inspect the JSON and confirm
`profile_deleted: true`. The token SID query uses the documented
two-call `GetTokenInformation` buffer-sizing pattern: first obtain the
required size, then read the complete `TOKEN_APPCONTAINER_INFORMATION`
payload and its referenced SID. This matters because passing only the
pointer-sized structure can fail with `ERROR_INSUFFICIENT_BUFFER` even when
AppContainer process creation and Job Object assignment succeeded.

The target-machine probe completed successfully on 2026-12-22.
The initial run exposed an undersized `TokenAppContainerSid` query buffer
(`WinError 122`); the two-call sizing correction resolved it. A subsequent
run verified the token SID but `whoami.exe /all` exited with code 1, so the
diagnostic was narrowed to the basic `whoami.exe` identity query. The final
run passed every check: AppContainer process creation, assignment to the
expected Job Object before resume, Job Object membership, kill-on-close
configuration, actual AppContainer token state, exact token/profile SID
equality, successful process exit, and temporary profile deletion. The
reported result was `passed: true` with no errors.

This establishes that the primitive launch/token/job sequence works on the
target Windows installation. It does not approve AppContainer for real
harness execution and does not prove pipe ACL isolation. The next gate is a
separate named-pipe DACL test with both an AppContainer client bearing the
execution package SID and an unrelated same-user non-container client; the
former must connect and the latter must be denied.

## 6.7 M28.42 named-pipe AppContainer ACL isolation probe

`scripts/windows_named_pipe_acl_probe.py` is an opt-in Windows diagnostic.
Run it from the repository root in a normal, non-elevated PowerShell session:

```powershell
.\.venv\Scripts\python.exe scripts\windows_named_pipe_acl_probe.py
```

The diagnostic creates a unique temporary AppContainer profile and a local
named pipe with a protected DACL containing exactly two allow ACEs: the
interactive user's SID and the execution-specific AppContainer package SID.
Both are required by the AppContainer dual-principal access check. This means
the pipe ACL is not, by itself, a same-user process-isolation boundary: an
ordinary process under the same user can pass the user-SID part of the access
check. The server must therefore treat a successful pipe open as provisional.
It obtains the client PID with `GetNamedPipeClientProcessId`, inspects the
actual process token and package SID, and verifies membership in the
execution's worker-owned Job Object. A non-AppContainer peer, mismatched
package SID, or process outside that Job Object must be disconnected before
any request bytes are parsed or dispatched. The pipe object also receives a
low-integrity mandatory label with no-write-up
(`S:(ML;;NW;;;LW)`) so the low-integrity client can access the object.

The server is the ordinary full-trust worker process; only the client is
launched in the AppContainer. The pipe uses the ordinary local named-pipe path
(`\\\\.\\pipe\\FrankAcl-...`). The earlier experiment using `LOCAL\\`
returned `ERROR_FILE_NOT_FOUND` from the AppContainer client, whereas the
ordinary path resolved to the server pipe and returned `ERROR_ACCESS_DENIED`
with the original package-SID-only DACL. The diagnostic retains the ordinary
path for this full-trust-server-to-AppContainer-client topology. Namespace
secrecy is not an authenticator.

The probe compiles a tiny temporary pipe client using Windows PowerShell 5.1,
grants that package SID read/execute access only to the temporary client
directory, and launches the client suspended in the AppContainer. The process
is assigned to a kill-on-job-close Job Object before resume. It verifies the
AppContainer connection using the kernel-reported PID, actual token, exact
package SID, and expected Job Object membership. It then connects a separate
same-user non-AppContainer process and verifies that the server-side identity
checks reject and disconnect it before any request is dispatched. The
negative test intentionally does not claim that Windows denies the initial
same-user pipe open.

The probe reports the low-integrity pipe label as a separate check. It
then re-arms the pipe and starts a separate client process normally under the
invoking interactive user. Because the DACL includes that user's SID, this
second process is expected to connect at the pipe layer. The server obtains
its PID from the pipe, verifies that its token is not an AppContainer token,
confirms it has no package SID and is outside the expected Job Object, then
disconnects it before reading or dispatching any request. The negative test
therefore verifies server-side peer rejection—not an OS-level denial of the
initial pipe open. Output is JSON; inspect the individual checks as well as
`passed: true`.

The script requires Windows PowerShell 5.1 and `icacls.exe`, both normally
included with supported Windows installations. The only file ACL change is
inside the unique temporary client directory; the directory, compiled client,
pipe, process handles, Job Object, security descriptor, and AppContainer
profile are cleaned up on exit. Run from a normal, non-elevated session to
match the intended worker execution context.

A successful run demonstrates that this Windows installation permits
the intended AppContainer client to connect and that the diagnostic server
can distinguish it from and reject a separate same-user non-AppContainer
process using kernel-reported process identity and Job Object membership.
The target-machine run passed these checks and cleaned up the temporary
profile and client files. It does not establish that any actual harness or its helper processes can run in an
AppContainer, nor does it validate a production pipe protocol, task binding,
broker operation authorization, or managed credential delivery. The pipe
server here is only a diagnostic in the invoking process. Do not enable
production broker IPC or credential delivery based on this probe alone.


## 6.8 M28.43 real-harness compatibility gate

M28.42 verifies the Windows primitives using a purpose-built client. It does
not prove that Hermes Agent or Oh My Pi can run inside an AppContainer. The
existing `HermesAdapter`, `OmpAdapter`, and shared
`ProcessHarnessAdapter` currently use ordinary `subprocess.Popen` with the
worker's inherited user token and environment. They also rely on the selected
working directory, the harness installation/runtime, and user-level
configuration. Those dependencies must be measured rather than assumed.

The first target machine's command inventory is known:
- Hermes resolves as a native application at
  `%LOCALAPPDATA%\\hermes\\bin\\hermes.exe`. It reports Hermes Agent
  `1.0.2`, install method `git`, install directory
  `%LOCALAPPDATA%\\hermes\\hermes-agent`, and Python `3.14.9`.
- Oh My Pi resolves as a native application at
  `%LOCALAPPDATA%\\omp\\omp.exe` and reports `omp/19.8.6`.

The target-machine binary and ACL inspection produced these results:
- Hermes `hermes.exe` is 115,311 bytes and has no Authenticode signature.
  Its DACL is protected and grants full access only to the file owner,
  SYSTEM, and Administrators. The parent `hermes\\bin` directory grants
  inherited read/execute to `BERSERK\\CodexSandboxUsers`, but that inherited
  ACE does not apply to the protected executable DACL.
- The Hermes installation directory and its top-level runtime tree grant
  inherited read/execute to `BERSERK\\CodexSandboxUsers`, alongside full
  access for the user, SYSTEM, and Administrators. The installation is a
  Git-based source tree containing Python and Node-related components,
  including `node_modules`; the exact runtime files required by the launcher
  have not yet been established.
- OMP `omp.exe` is 336,769,792 bytes, reports file/product version
  `19.8.6.0`, and has a valid Authenticode signature from
  Stencil Labs, Inc. Its DACL grants inherited read/execute to
  `BERSERK\\CodexSandboxUsers`, with full access for the user, SYSTEM, and
  Administrators. Its parent directory has the same inherited RX principal.
- The `CodexSandboxUsers` SID is not the disposable AppContainer package SID.
  These ACLs therefore do not establish that an AppContainer process can
  execute either harness. In particular, Hermes' protected executable DACL
  is an explicit access barrier for a package SID not otherwise granted.
- Both files are owned by the interactive user. No ACL was changed during
  this inspection.

These observations are not proof that either executable is self-contained or
that AppContainer can read its runtime/configuration. The Hermes launcher,
Python runtime, Node components, configuration, project working directory,
and helper-process behavior remain to be traced. OMP's large signed binary
may reduce the visible runtime tree, but its actual file, configuration,
network, and child-process dependencies also remain to be measured.

The opt-in target-machine diagnostic is
`scripts/windows_harness_appcontainer_probe.py`. It invokes only
`hermes.exe --version` and `omp.exe --version`, each in its own disposable
zero-capability AppContainer. It supplies only `SYSTEMROOT`, `WINDIR`, and
`PATH` for Windows runtime discovery; it does not copy the worker's
environment, user profile variables, provider settings, or credentials. Each
process is created suspended, assigned to a kill-on-close Job Object before
resume, and checked for the expected AppContainer package SID. The diagnostic
records launch errors, exit codes, and sampled Job Object process IDs and image
paths, then closes the job and deletes the temporary profile. It does not
capture stdout/stderr, change ACLs, grant capabilities, or test normal task
execution. A successful version command is only a narrow launch check; sampled
process information is not a complete long-running process-tree monitor.

The first target-machine run failed for both harnesses at
`CreateProcessW` with WinError 203 before either process was created. This
was a shared diagnostic defect, not an access-denied result or evidence of a
harness-specific filesystem/network requirement. The environment block was
constructed with `ctypes.create_unicode_buffer(initial_string)`; because the
string contains embedded NUL separators, that initializer truncated the block
at the first variable. The diagnostic now builds the sorted UTF-16 environment
block as explicit 16-bit code units and preserves the required double-NUL
terminator. A regression test checks all three entries and the terminator.
The corrected diagnostic still requires a fresh target-machine run; no
AppContainer harness compatibility result has yet been established.

A subsequent target-machine run at commit `7246958` still returned WinError
203 for both harnesses. Because the corrected buffer is present in that
checkout, the cause remains unresolved. The diagnostic now uses Windows-owned `System32\\whoami.exe` controls
to isolate the `CreateProcessW` inputs. `control_baseline` reproduces the
already-passing primitive probe's launch inputs (inherited environment, null
working directory, and `CREATE_NO_WINDOW`). `control_environment` adds only
the explicit minimal environment block. `control` then adds the explicit
System32 working directory. The target-machine run showed that
`control_baseline` passes, while `control_environment` fails with WinError
203; the full control consequently fails too. This isolates the error to the
explicit environment block, not the AppContainer token, Job Object, executable,
or working directory. The environment builder now allocates a native
`ctypes.c_wchar` array and assigns each character individually, preserving
embedded NUL separators and the final double-NUL without relying on a raw
`c_uint16` buffer. Its regression test now asserts Windows' two-byte
`wchar_t` storage as well as the complete block contents. The native-wchar candidate did not change the target-machine result.
The next decomposition showed that even an explicit empty environment block
fails with WinError 203; a one-entry `SYSTEMROOT` block and the original
three-variable block fail identically. The inherited-environment baseline
continues to pass.

This points to a missing AppContainer-specific environment contract rather
than a malformed entry or block encoding. Microsoft documents that an
AppContainer's `LOCALAPPDATA` points to its profile's `AC` folder and that
`TEMP`/`TMP` are redirected beneath that folder. The explicit
`lpEnvironment` passed to `CreateProcessW` replaces the inherited
environment, so an empty or generic block omits those AppContainer values.
The diagnostic now obtains the authoritative profile folder using
`GetAppContainerFolderPath` and supplies `LOCALAPPDATA`, `TEMP`, and
`TMP` alongside the minimal Windows runtime variables. It still excludes
the worker's `USERPROFILE`, `APPDATA`, provider variables, tokens, and API
keys. The target-machine run has now verified this contract. The inherited-environment baseline,
profile-aware environment control, and full control with an explicit working directory all
passed; each verified the actual AppContainer package SID and Job Object membership,
exited successfully, and deleted its temporary profile. The earlier empty and single-entry
environment failures remain covered by unit tests and are no longer repeated as noisy
runtime controls.

With the full control passing, the diagnostic proceeded to both installed harnesses.
OMP `19.8.6` launched in its zero-capability AppContainer, verified its package SID and
Job membership, produced the version string, and exited 0. Hermes also launched with the
expected AppContainer token and Job membership, but exited 1. The console emitted
`Fatal error in launcher: Failed to open executable` during the Hermes attempt; the
diagnostic does not capture or attribute stdout/stderr per child, so the precise failing
path and launcher stage are not yet established. The observed Job sample contained only
the Hermes parent process; this short version-command sample is not proof that longer
Hermes executions have no helpers. Both harness profiles were deleted. No ACLs or
capabilities were changed.

This establishes that the AppContainer process-creation and containment primitives work
for OMP and can start Hermes, but it does not establish Hermes runtime compatibility.
The next diagnostic step is to compare Hermes `--version` outside the AppContainer and
identify the launcher's referenced executable/runtime path before considering any
package-SID access change. Do not broaden ACLs or grant capabilities based on the generic
launcher error.

Microsoft references:
- [Launch an AppContainer](https://learn.microsoft.com/windows/win32/secauthz/implementing-an-appcontainer)
- [GetAppContainerFolderPath](https://learn.microsoft.com/windows/win32/api/userenv/nf-userenv-getappcontainerfolderpath)
- [CreateProcessW](https://learn.microsoft.com/windows/win32/api/processthreadsapi/nf-processthreadsapi-createprocessw)

Run on the target Windows machine:
`.\\.venv\\Scripts\\python.exe scripts\\windows_harness_appcontainer_probe.py`

An access-denied launch or runtime failure is recorded as a failed compatibility
attempt. Do not respond by granting broad access. Determine the exact file or
directory access required and review a minimal package-SID ACE separately.

### M28.43 target-machine result and decision

The profile-aware environment controls passed on the target Windows machine.
OMP Agent 19.8.6 launched in a disposable zero-capability AppContainer,
reported its version, verified its actual package SID and Job Object
membership, and exited successfully. This is a narrow version-command
compatibility result only; it does not establish normal task execution,
project/filesystem access, provider networking, MCP/tool use, or complete
helper-process containment.

Hermes Agent 1.0.2 launched with the expected AppContainer token and Job
Object membership but exited 1 with
`Fatal error in launcher: Failed to open executable`. The same installation
reports its version successfully outside AppContainer. Read-only static
inspection confirmed that the x64 native launcher, its referenced x64 Python
3.14.9 interpreter, and the 273-byte Python entry-point script all exist.
The entry-point script uses a Unix-style `#!/usr/bin/env python3` shebang
and imports `hermes_cli.main`. These facts do not identify the exact runtime
failure.

A bounded experiment granting the disposable package SID read/execute access
to the bundled Python runtime allowed Python itself and a child Python process
to run, but did not make the Hermes native launcher succeed. A subsequent
ancestor-directory ACL operation timed out. The experiment was stopped; no
further ACL changes are authorized by this diagnostic. The user inspected
`%LOCALAPPDATA%\\hermes` and found no explicit ACE for the temporary package
SID. Do not repeat package-SID grants, ancestor traversal changes, broad ACL
experiments, Process Monitor requests, or further Hermes AppContainer
troubleshooting.

**Compatibility decision:**
- **OMP:** Conditionally compatible for the verified `--version` command
  only. All other runtime and security requirements remain unverified.
- **Hermes:** Not compatible with the tested AppContainer launch boundary on
  current evidence. Do not launch Hermes inside this boundary.
- **Fallback:** Evaluate a dedicated low-privilege Windows account/service
  identity for Hermes. Keep its design and validation separate from the
  AppContainer implementation; do not weaken AppContainer to accommodate
  the current Hermes installation.

No production broker listener, authenticated bridge, harness operation
registration, or managed credential delivery is enabled. The next
implementation work should progress the broker security architecture using
only a boundary whose identity and containment properties are verified.
Unsupported harnesses remain blocked until an independently validated
boundary and all applicable end-to-end gates pass.



## 6.9 M28.44 restricted-token fallback candidate

The dedicated Hermes AppContainer investigation is closed. AppContainer
remains preferred for harnesses that pass their complete compatibility gate;
Hermes is blocked from that boundary on current evidence.

The next Windows fallback under evaluation is a restricted primary token
derived from the trusted worker token. The candidate disables the worker
service SID in the harness token and adds a unique per-execution restricting
SID. A broker pipe would grant access only to the worker service SID, never
the interactive user SID. Project access would be granted narrowly to the
per-execution restricting SID. The worker would create the harness suspended,
assign it to a kill-on-close Job Object before resume, and verify the actual
process token and Job membership.

This is not yet a validated identity boundary. In particular, the current
Task Scheduler worker does not automatically have a Windows service SID;
the installed-service deployment and token composition must be designed and
verified before this candidate can be implemented. A restricted token is not
a separate logon identity, so all resource access must be validated using
actual Windows access checks, not inferred from account names or token labels.

The trusted worker identity prerequisite and SCM hosting decision are
specified in `docs/architecture/WINDOWS_WORKER_SERVICE_IDENTITY.md`.
The current Task Scheduler deployment runs under the interactive user token
and does not supply a service SID; it remains a lower-trust mode and cannot
host the trusted broker.

The feasibility design and fail-closed test sequence are in
`docs/architecture/WINDOWS_RESTRICTED_TOKEN_HARNESS_BOUNDARY.md`. No
production listener, harness operation registration, or managed credential
delivery is enabled. If restricted-token access checks or process creation
do not provide the specified separation, reject this candidate and evaluate
a separately provisioned low-privilege account/service design.

## 7. Result safety and observability

- Return only operation-specific, schema-validated data.
- Bound response bytes, collection lengths, string lengths, and execution time.
- Do not return raw HTTP/provider responses by default.
- Reject or redact credential values and known secret-bearing fields before returning results.
- Map provider exceptions to stable error categories; never serialize exception text or tracebacks directly.
- Do not persist raw request bodies where they may contain personal or secret data.
- Audit operation ID/version, safe credential reference identity, execution/task/project IDs, requester, outcome, duration, and safe reason code. Do not audit credential values, headers, raw bodies, or unrestricted arguments.
- Ensure broker logs and metrics use the same secret-protection boundary as other output sinks.

## 8. Failure and lifecycle behavior

Fail closed on authorization, schema, identity, provider, timeout, cancellation, audit, or redaction failures. A failure after a side effect has begun must return an explicit indeterminate outcome where completion cannot be established; do not retry non-idempotent operations automatically.

The broker must not report success until the handler's completion and required result validation/audit steps have succeeded. Process shutdown must cancel or safely finish active operations within a bounded grace period. Broker crash recovery must not replay side-effecting operations without an explicit idempotency contract.

## 9. First-operation selection gate

No generic operation implementation should be started before a concrete first operation is selected and threat-modeled. The candidate must have:
- A real project workflow need and a clearly bounded purpose.
- A small, deterministic input and output schema.
- A single known credential reference/provider.
- No arbitrary destination or code execution.
- A clear authorization policy and safe result contract.
- A testable side-effect/idempotency model.
- An end-to-end test plan proving the credential never crosses into harness/model context.

The first operation should be read-only if it provides meaningful value. If no operation can satisfy these constraints, do not build the broker merely to move credentials around.

## 10. Enablement gates

Managed credentials remain disabled in Codex, Hermes, and Oh My Pi until all applicable gates pass:

1. Trusted orchestrator-to-broker mediation is demonstrated through a per-execution authenticated bridge; the harness cannot bypass the bridge or choose identity/credential scope.
2. IPC peer identity, ACLs, message framing, and process boundaries are tested on Windows.
3. Operation registration and schemas are immutable and reject malformed/unknown input.
4. Authorization is operation-specific, execution-bound, and revalidated before use.
5. Credentials are resolved only inside trusted handlers and never enter harness process state.
6. Results, errors, logs, audit events, and persisted output are checked for secret leakage.
7. Timeout, cancellation, revocation, crash, replay, and indeterminate side-effect behavior are tested.
8. A real representative harness workflow is exercised end to end with evidence.
9. The full relevant test suite and security review pass.

Passing unit tests or declaring adapter capabilities is not sufficient evidence to enable delivery.

## 11. Implementation sequence

1. Select and review one concrete operation and its threat model.
2. Define the broker request/response protocol and operation registration types. Protocol v1 framing and immutable in-process registration/dispatch are implemented.
3. Validate a distinct per-execution Windows process identity and launch boundary; only then implement authenticated Windows IPC and trusted orchestration mediation. M28.40 documents the current same-user limitation and AppContainer candidate.
4. Integrate the internal GitHub metadata handler through the trusted broker runtime.
5. Add negative, abuse, crash, timeout, replay, and output-leakage tests.
6. Exercise the operation through a representative harness without exposing the credential.
7. Consider additional operations only after the first has passed all enablement gates.

**Current decision:** internal GitHub metadata handler, strict protocol framing, and immutable in-process registry/dispatcher are implemented, but there is still no broker runtime, IPC listener, trusted bridge, or harness tool registration. Raw managed-credential delivery remains rejected by active harness adapters.


## 12. Selected first operation

The first concrete operation is specified in
`docs/architecture/broker-operations/GITHUB_REPOSITORY_METADATA.md`:
`github.repository.read_metadata.v1`. It reads metadata for one repository
bound by trusted project configuration, using one configured credential
reference and a fixed GitHub REST API endpoint. The model supplies no
repository, credential, URL, HTTP method, headers, or body. The response is
restricted to an allowlisted metadata object.

This selection is not an implementation or enablement decision. The handler
must first pass its operation-specific tests, and it must remain unavailable
to model-controlled harnesses until trusted orchestrator mediation and the
Windows IPC/process-identity boundary are independently verified.


### 6.7 M28.44 execution-isolated Windows broker transport

`integrations/windows_broker_ipc.py` adds the first Windows transport implementation
for the trusted broker. The server creates a one-connection, execution-scoped
named pipe with a protected DACL granting the interactive user SID and the
unique AppContainer package SID. Remote clients are rejected and the pipe
handle is non-inheritable.

After connection, and **before reading or parsing request bytes**, the server
obtains the actual client PID from the pipe, opens that process and its token,
and requires all of the following: the expected user SID, AppContainer token
status, the exact execution-specific package SID, and membership in the
worker-owned execution Job Object. A same-user non-AppContainer process is
therefore rejected even though the user SID is present in the DACL. The Job
Object handle is supplied only by trusted worker composition and must never
be inherited by or exposed to the harness.

Only after peer authentication does the server decode the strict protocol-v1
request and call `BrokerInvocationService` with task and attempt selectors
fixed when the endpoint was composed. The wire request cannot select a task,
attempt, project, execution, requester, harness, role, or credential. The
response is encoded using the existing bounded broker protocol. The client
wrapper uses the same strict request/response framing.

The portable contract tests in `tests/test_windows_broker_ipc.py` verify
authentication-before-read ordering, rejection before dispatch, fixed
task/attempt binding, strict protocol handling, single-use endpoints, and
handle cleanup with an injected API.

**Important implementation boundary:** this milestone supplies the transport
primitive; it does not yet wire AppContainer process creation, Job Object
ownership, broker endpoint creation, and teardown into the worker/harness
launch lifecycle. Native pipe I/O is currently synchronous and does not yet
provide explicit request deadlines or cancellation. Real Hermes/OMP broker
tool mediation and target-machine negative peer tests remain required.
Managed credential delivery remains disabled. This milestone must not be
described as production-ready broker delivery.


### 6.8 M28.45 AppContainer process and broker lifecycle composition

The Windows suspended-child backend now supports the
`PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES` startup attribute. When an
execution-scoped package SID is supplied, the process is created suspended
with an AppContainer token while retaining the existing explicit inherited
standard-handle list and kill-on-close Job Object assignment. The Job Object
handle is exposed only as a borrowed supervisor-side property; it is not in
the child handle inheritance list.

`WindowsAppContainerProfile` creates a uniquely named profile derived from
the 128-bit execution ID and refuses to adopt an existing profile. The
returned package SID is converted to its string form and the native SID
allocation is released with `FreeSid`. Profile deletion is ordered after
successful child/Job teardown. If child teardown is uncertain, the profile is
retained rather than deleted underneath a potentially live process.

`WindowsAppContainerChildProcess` composes profile and suspended-child
ownership. `WindowsSupervisorExecutionLifecycle.from_trusted_root()` now
supports explicit `appcontainer_isolation=True`; it remains opt-in and does
not change the default detached Hermes/OMP execution path.

The lifecycle also accepts a trusted
`broker_invocation_service_factory(task_id, attempt_id)`. When supplied
together with AppContainer isolation, it injects only the execution-specific
pipe name into the child environment, creates the broker server using the
child's package SID and worker-owned Job Object handle, and starts the
single-request endpoint before resuming the child. The broker invocation
service receives task and attempt selectors from trusted lifecycle
composition, never from the wire request. When the harness exits without
using the broker, the supervisor cancels the server thread's blocked
synchronous I/O and joins it before closing the child. Unexpected broker
server failures fail the execution rather than silently disappearing.

The Windows broker API uses `CancelSynchronousIo` on the server thread to
release blocked connect/read/write calls during teardown. Cancellation is
treated as normal only when initiated by the supervisor. Native operation
remains opt-in pending target-machine verification.

Portable tests now cover AppContainer profile identity and cleanup, child
profile/Job lifetime ordering, broker listener cancellation, and supervisor
composition of the execution-scoped broker endpoint.

### 6.13 M28.53 explicit project operation and installed-worker composition

Added `create_project_github_repository_metadata_operation()` as the
trusted application-side builder for one project binding. It loads the
project's credential-reference registry and four-layer authorization policy
from caller-selected configuration files, narrows the reference registry to
the single configured project credential, and requires an explicit provider
instance. It constructs project-owned lifecycle and append-only audit
storage, an execution lease registry, the resolver, and the fixed GitHub
metadata operation. The project authorization layer must contain an exact
allow rule for the registered project, credential, and fixed operation.

The builder never reads credential values from configuration. The provider
resolves the named value only at invocation time. Configuration paths and
provider instances remain trusted deployment inputs; callers must source
configuration from application-controlled locations and must not accept paths,
provider identifiers, or project bindings from a harness request.

The installed Windows deployment now exposes
`create_installed_supervisor_project_github_broker_factory()`. It creates
the local database runtime and `PostgresTaskRepository`, then binds the
already-composed project operation allowlist to persisted task/attempt
selection. Pass its returned callback explicitly to
`run_installed_supervisor_bootstrap(broker_invocation_service_factory=...)`
to opt in. The normal installed entrypoint still supplies no broker callback,
so this work does not enable managed credential delivery by default or
change Hermes/OMP launch configuration.

Component regressions cover the deployment builder's exact project
credential, policy and provider requirements, and the installed-worker
callback composition seam. Tests remain unrun pending the consolidated
regression pass. No native AppContainer MCP acceptance is claimed.

### 6.12 M28.52 project credential graph validation

The project-bound GitHub operation composition gate now validates the full
credential dependency graph before a handler can enter the supervisor's
immutable project allowlist. In addition to a real project registration,
execution lease registry, and project-owned audit storage, composition
requires all four independent authorization policies (user, project, task,
and harness), the exact logical credential reference in that project's
reference registry, an explicitly registered provider for that reference,
and project lifecycle storage owned by the same project.

This is an early deployment-composition check, not a replacement for runtime
authorization or lifecycle checks. The resolver continues to authorize each
request before reference lookup, resolve only the explicitly permitted
project scope, validate lifecycle state, and register values in an
execution-bound lease. Missing or mismatched dependencies fail closed before
the broker service is composed. Credential delivery remains disabled unless
the caller explicitly supplies this service factory to the AppContainer
supervisor lifecycle.

Regression coverage now constructs a complete project-scoped dependency
graph and rejects a missing authorization layer and cross-project lifecycle
storage. Tests remain unrun pending the consolidated regression pass.

### 6.9 M28.46 stdio MCP tool bridge

`integrations/windows_broker_mcp_server.py` implements a minimal stdio MCP
server for the one registered operation. It advertises exactly one tool,
`github_repository_read_metadata`, with an empty argument schema. The model
cannot provide repository names, credential references, URLs, headers, task
IDs, or execution selectors. The bridge creates the fixed protocol-v1 broker
request itself and uses the pipe name inherited from the harness environment.

The broker endpoint is intentionally one-shot per execution. The MCP server
caches the first tool result (including a safe error result) for subsequent
calls in the same MCP session; it does not attempt to reconnect to a consumed
endpoint. JSON-RPC parse errors and unknown methods use standard error
responses. Broker/provider failures are reduced to stable error codes and
never include exception text or provider response bodies.

The bridge is a stdio MCP server and should use the same Python
installation/environment that contains the Frankenstein package.

Hermes Agent registration in `%LOCALAPPDATA%\\hermes\\config.yaml`:

```yaml
mcp_servers:
  frankenstein_broker:
    command: "C:\\absolute\\path\\to\\python.exe"
    args: ["-m", "integrations.windows_broker_mcp_server"]
    env:
      FRANKENSTEIN_CREDENTIAL_BROKER_PIPE: "${FRANKENSTEIN_CREDENTIAL_BROKER_PIPE}"
    timeout: 30
    connect_timeout: 10
```

Oh My Pi registration in `.omp/mcp.json` (or the active profile's
`~/.omp/agent/mcp.json`):

```json
{
  "mcpServers": {
    "frankenstein_broker": {
      "type": "stdio",
      "command": "C:\\absolute\\path\\to\\python.exe",
      "args": ["-m", "integrations.windows_broker_mcp_server"],
      "env": {
        "FRANKENSTEIN_CREDENTIAL_BROKER_PIPE": "${FRANKENSTEIN_CREDENTIAL_BROKER_PIPE}"
      },
      "timeout": 30000
    }
  }
}
```

For OMP, configure this in its `config.yml` layer while this
execution-scoped broker is enabled:

```yaml
mcp:
  shared: false
```

OMP otherwise hosts MCP servers in its per-user daemon; the broker client must
instead run inside the harness execution so it inherits the AppContainer token
and Job Object membership. The current stdio server uses the handshake-era
MCP protocol, so OMP creates a session-owned server process when sharing is
disabled. OMP's `--config <file>` overlays can supply this setting without
persisting it, provided the overlay is created in a location readable by the
AppContainer.

Upstream configuration references:
- Hermes Agent: https://hermesagent.com/docs/user-guide/features/mcp
- Oh My Pi MCP configuration: https://github.com/dankalish/oh-my-pi/blob/main/docs/mcp-config.md
- Oh My Pi one-shot config overlays: https://github.com/dankalish/oh-my-pi/blob/main/docs/config-usage.md

Hermes and OMP configuration is intentionally not mutated by this module.
The snippets are operator configuration, not proof of runtime compatibility.
The Python executable and package directory must be readable/executable by
the execution's AppContainer; that ACL/runtime compatibility work is still
part of the native acceptance gate.

**Still not complete:** the MCP server is implemented, but Hermes and OMP
configuration/launch acceptance has not yet demonstrated that their native
MCP clients can start this bridge inside the AppContainer and successfully
call the operation. Native AppContainer launch and same-user
non-AppContainer rejection must be verified on the target Windows machine.
Managed credential delivery remains disabled.


### 6.10 M28.47 target-Windows peer acceptance harness

`tests/test_windows_broker_ipc_native.py` adds opt-in native acceptance cases
gated by `FRANKENSTEIN_RUN_BROKER_IPC_ACCEPTANCE=1`:

- A real AppContainer child connects to the execution-specific pipe, is
  authenticated against the package SID and Job Object, submits a protocol
  request, and receives a correlated broker response.
- A same-user process outside the AppContainer/Job boundary connects to the
  same DACL-authorized pipe and must be rejected before dispatch.

The test uses a standard-library-only pipe client inside the child process so
that the peer-authentication assertion does not depend on the MCP wrapper.
These tests have been added but have **not** been executed on the target
Windows machine. They are acceptance harnesses, not evidence that native
AppContainer launch or IPC compatibility has passed.


### 6.4 Fixed GitHub metadata service composition

`create_github_repository_metadata_invocation_service()` is the narrow
composition helper for the currently implemented operation. Deployment code
must first construct a `GitHubRepositoryMetadataOperation` from a trusted
project registration, credential resolver/authorization policy, and matching
project audit storage. The helper registers exactly
`github.repository.read_metadata.v1`; it does not accept model-selected
repository names, credential IDs, URLs, handlers, or additional operations.
It then binds the service to the authoritative task/attempt repository, from
which execution, project, role, and harness identity are reloaded on each
invocation.

The detached supervisor's optional
`broker_invocation_service_factory(task_id, attempt_id)` can return this
service. The callback arguments are selectors only; the service independently
loads persisted execution state before dispatch. The installed deployment
entrypoint still does not construct project registrations or enable this
callback automatically. Until the application supplies that trusted
project-aware composition and the native Hermes/OMP acceptance passes, managed
credential delivery remains disabled.


The companion `create_github_repository_metadata_invocation_service_factory()`
produces the exact callback shape expected by the Windows supervisor. Its
trusted `operation_resolver(task_id, attempt_id)` is responsible for resolving
the task's project registration from persisted state and returning the already
constructed fixed handler. Missing or invalid registrations fail closed before
the child is resumed. The helper does not interpret task metadata itself or
accept any project/repository/credential selectors from the harness.


### 6.5 Persisted project selection

For deployments with more than one configured project, use
`create_project_bound_github_repository_metadata_invocation_service_factory()`
with an immutable mapping of project IDs to already-constructed trusted
`GitHubRepositoryMetadataOperation` instances. Each mapping key must equal
the handler's registration project ID. The callback reads the task and
attempt through `get_broker_execution_snapshot()` (one repository statement),
requires an executing task, its current running attempt, and a confirmed
started dispatch, then selects only the operation registered for the task's
persisted `request.project_id`. Missing projects and stale/non-running
attempts fail closed before the child is resumed.

This is the first concrete project-selection implementation; it does not
create project credential references, authorization policies, provider
registries, or audit directories. Those dependencies must be constructed by
trusted application composition and supplied inside each operation. The
service still re-reads the authoritative execution snapshot at every actual
broker invocation, so this early selection is not a replacement for the
invocation-time context check.


The project selector is also validated as a non-empty string before mapping
lookup. The configured mapping is copied and frozen at factory construction,
so later mutation of the caller's original dictionary cannot widen the
project allowlist. Repository errors are converted to stable non-sensitive
broker errors.


### 6.6 Explicit project credential lifecycle bootstrap

The trusted deployment builder composes a project-scoped credential reference,
provider registry, four-layer authorizer, persistent lifecycle store, audit
store, lease registry, and fixed GitHub metadata operation. Composition does
not activate the credential. A newly composed credential has no lifecycle
record and the resolver denies use until an explicit initialization operation
succeeds.

`initialize_project_github_broker_credential` is the separate deployment
step. The caller supplies a `CredentialAuthorizationRequest` whose project
and credential must exactly match the fixed operation registration and whose
operation is `initialize`. The existing user, project, task, and harness
policy layers must each explicitly permit initialization. The lifecycle
manager verifies that the configured provider can resolve the reference,
writes the durable active record under its transaction lock, and uses the
existing audit barriers. Provider values are never copied into lifecycle
state or configuration.

The initialization call is intentionally not performed by the operation
builder: constructing a broker must not silently grant credential use. The
installer/operator must arrange a trusted initialization request and ensure
that the policy configuration contains the corresponding exact-match rules.
Revocation remains a separate authorized lifecycle operation. The current
deployment helper does not modify provider-side secret values or harness
configuration.


The deployment module also exposes
`revoke_project_github_broker_credential`. It accepts only a lifecycle
request for the exact registered project and credential with operation
`revoke`; all four policy layers must explicitly permit it. The lifecycle
manager persists the revoked state and invalidates leases under its existing
transaction/lease synchronization. Revocation does not delete or rewrite the
provider-side secret. Initialization and revocation remain explicit trusted
operator/application actions and are not exposed as harness operations.
