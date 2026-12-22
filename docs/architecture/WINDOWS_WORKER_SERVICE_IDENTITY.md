# Windows Worker Service Identity

**Status:** Deployment architecture decision; current interactive-token diagnostic completed; pywin32 SCM lifecycle host and strict service-config loader implemented. Focused verification: 35 passed, 1 skipped (user-reported 2026-12-22). M28.45 provisioning-layout and SCM regression tests: 13 passed, 2 skipped (user-reported 2026-12-22). Privileged installer and service-profile provisioning remain outstanding; M28.46 adds an ordered, side-effect-free ACL/provisioning plan.  
**Milestone:** M28.44 prerequisite.

## Current deployment fact

The implemented Windows worker integration uses Task Scheduler with the current user's interactive logon token. The task action enters the normal `frank worker run` CLI and selects persistent mode. This is useful for unattended same-user orchestration, but it does not create a Windows service SID and does not establish a distinct security principal for the trusted broker.

Therefore, the restricted-token candidate in `WINDOWS_RESTRICTED_TOKEN_HARNESS_BOUNDARY.md` cannot be enabled by the current deployment. Do not infer a service SID from the worker ID, task name, executable path, or user SID.

## Scope clarification

The SCM virtual-service-account deployment is a higher-trust host required
before production trusted credential-broker IPC or managed credential delivery.
It is **not** required for ordinary worker operation or for M29's
no-managed-credentials end-to-end execution validation. The existing same-user
Task Scheduler/foreground deployment remains the supported lower-trust
Windows mode. The privileged SCM installer and service-profile provisioning
are deferred until a concrete product requirement justifies that deployment.

## Required trusted-host model

The broker-owning worker must run as a Windows Service Control Manager (SCM) service with a dedicated virtual service account, for example `NT SERVICE\\FrankensteinWorker`, and the service SID must be enabled in its process token. The service SID—not the interactive user SID, task name, or process metadata—is the trusted broker principal.

The service host must:

- Use a dedicated, stable service name and configure the service SID as unrestricted for the trusted worker process (the harness receives a separately derived restricted token with that service SID disabled).
- Run under a least-privilege virtual service account; do not use LocalSystem or an administrator account by default.
- Keep the existing `ApplicationRuntime`, `WorkerService`, and `WorkerHost` lifecycle ownership. SCM start/stop callbacks adapt to the existing start, request-shutdown, drain, and stopped barrier rather than reimplementing task orchestration.
- Preserve the current Task Scheduler mode as an explicitly lower-trust development/on-demand mode. It must not start the credential broker or managed credential delivery.
- Protect service configuration, executable, Python environment, policy, and working directories from modification by the harness identity.
- Install, update, stop, and uninstall only through explicit administrator-approved operations. Never silently elevate or change the user's existing scheduled task.

## Selected host and implementation

Select the maintained optional Python SCM integration: `pywin32`, exposed as the `windows-service` extra. The service handler runs in the service process and delegates startup, supervision, graceful drain, and stopped-state ownership to the existing `ApplicationRuntime`, `WorkerService`, and `WorkerHost`; it does not create a second worker process or reimplement task orchestration. The SCM stop/shutdown callbacks only signal the host, which performs the existing shutdown barrier. The implementation is in `integrations/windows_scm_service.py`; it does not start unless pywin32 is installed and a strict, versioned service configuration exists under the machine-wide service configuration root.

The SCM host deliberately does not install itself or change service accounts. A separate administrator-approved installer is still required to create the service under its virtual service account, set and verify the service SID type, provision protected machine-wide configuration, and configure service recovery. The service configuration uses explicit machine-wide paths rather than inheriting `%LOCALAPPDATA%` from the interactive user.

**Provisioning blocker before installation:** the virtual service account has a distinct profile and Windows Credential Manager context. Existing user-scoped credential references, local harness installations, project registry, and project checkouts must not be assumed to be available to it. The installer/provisioning milestone must explicitly migrate or provision the database credential into a service-accessible protected store, provision the project registry and resource roots, and establish narrowly scoped read/execute access to approved harness binaries and project checkouts. Do not copy credential values into JSON configuration or grant recursive access to the interactive user's profile. Until those prerequisites are implemented and verified, do not install or start the SCM service.

## Service wrapper implementation gate

The selected pywin32 host must correctly implement SCM service status transitions, startup failure reporting, stop controls, bounded graceful drain reporting, crash recovery configuration, and service SID verification. A console process launched by SCM without a real service control handler is not an acceptable service implementation.

## Required identity proof

`scripts/windows_worker_token_identity.py` reports the current process token's user SID, enabled and deny-only group SIDs, restricted SIDs, integrity SID, service SIDs, and privileges. It is read-only and does not create processes, accounts, services, or ACL changes. Run it once in the current worker context; repeat only after an SCM service exists. In the installed service deployment it must confirm the exact service SID is present and enabled. In the Task Scheduler deployment it must explicitly report that no Frankenstein service SID is available.

The diagnostic was run successfully in the current Task Scheduler/interactive context on 2026-12-22. It reported no service SIDs, no restricted SIDs, and Medium integrity (`S-1-16-8192`). The Administrators group (`S-1-5-32-544`) was deny-only, consistent with a filtered non-elevated interactive token. The report contained five privileges, only `SeChangeNotifyPrivilege` enabled. The user SID is intentionally not copied into this architecture document. This confirms that the current process is not the trusted service host; it does not indicate a worker failure. Do not repeat this diagnostic in Task Scheduler mode.

After a real SCM service is installed, run the diagnostic once in that service context and verify its exact enabled service SID. The restricted harness launch prototype must then prove, using the launched process handle, that the service SID is disabled/deny-only and that the per-execution restricting SID is present. It must also prove the broker pipe is inaccessible to the harness and an ordinary same-user peer, while the trusted service process can connect. No request bytes may be read before peer verification.

## Non-goals and safety

- Do not convert the current Task Scheduler task in place.
- Do not create a local user or store a service password.
- Do not grant recursive access to the user profile, repository, or harness installation.
- Do not enable broker IPC, harness operation registration, or managed credential delivery as a side effect of installing the service host.
- Do not treat a service SID's presence alone as proof of the complete harness isolation boundary.


## M28.45 — Provisioning layout contract (first implementation slice)

`integrations/windows_service_provisioning.py` defines a deterministic, side-effect-free machine-wide layout and reviewable manifest. Mutable service data is separated under the supplied ProgramData root from installed service binaries under ProgramFiles. The layout includes configuration, project registry, runtime, global resources, a service-identity credential-store location, service host files, and a dedicated harness installation root.

The manifest records the intended virtual service account (`NT SERVICE\\FrankensteinWorker`), unrestricted service SID, protected private-data ACL intent, read/execute-only service access to installed binaries, and no interactive-user access by default. Project checkout access remains a separate per-project approval; it is not inferred from the user's profile or granted recursively.

This first slice is planning only. Constructing a layout or rendering its manifest does not create directories, set ACLs, install/configure/start a service, or provision credentials. It rejects relative/nested roots, roots inside explicitly known user profiles, and existing symbolic-link components. A later privileged installer must independently verify Windows reparse points, apply and read back ACLs, configure SCM service SID/recovery settings, and prove rollback. Existing interactive-user credentials are not copied or assumed available.


## M28.46 — Ordered provisioning and ACL plan (no machine changes)

`WindowsServiceProvisioningPlan` expands the layout into an explicit parent-before-child directory sequence and per-directory protected ACL intent. Private service data grants SYSTEM, Administrators, and the virtual service account full control; installed service and harness binaries grant the same principals with service read/execute rights. Unlisted principals are denied by policy, and inheritance is marked protected at each managed boundary. The plan contains no interactive-user or harness-writable grant.

The plan is review data, not an executable installer. It explicitly records no service password, demand start, unrestricted service SID intent, and `service_installation_enabled=false`. Its manifest lists the outstanding gates: a packaged pywin32 executable/registration contract, Windows ACL application and read-back, SCM SID/recovery configuration, a durable transaction journal with verified rollback, and service-profile/credential provisioning.

**No privileged operations are implemented by this milestone.** In particular, no directory creation, ACL mutation, SCM operation, service start, credential migration, or project-checkout grant occurs. Do not interpret mocked/unit-level plan tests as Windows ACL or SCM verification. The real installer remains blocked until each backend can inspect pre-existing state, record exactly what it changes, verify postconditions, and restore only resources it created or security descriptors it replaced.

**Verification (user-reported, 2026-12-22):** `pytest tests/test_windows_service_provisioning.py tests/test_windows_scm_service.py -q` — **14 passed, 2 skipped in 0.62s**. This is focused unit-test evidence for the provisioning plan and SCM regression suite; it does not verify live ACL application, service installation, service identity, or rollback on Windows.

## M28.47 — Protected DACL compiler and adapter boundary (no live Windows changes)

`integrations/windows_acl.py` adds a narrow compiler and apply/read-back boundary for the provisioning ACL policies. It compiles only the two reviewed rights profiles (full control for private data; read/execute for installed binaries) into protected directory DACL SDDL, resolving each named principal to a SID through an injected adapter. ACEs are inheritable by child files and directories; the DACL is protected from parent inheritance, so unlisted inherited principals are not silently retained.

The backend refuses to modify a target unless the caller explicitly asserts that the directory was created by the active transaction. It also requires an existing directory and rejects reparse points. It snapshots the prior DACL, applies the requested DACL, reads it back for exact equality, and restores/verifies the prior DACL if application or verification fails. If restoration cannot be verified, it raises a distinct rollback error. It never creates directories and never recursively traverses descendants.

**Important limitation:** this milestone supplies the descriptor compiler and an injectable adapter contract, plus mocked tests. It does not yet include a concrete pywin32 adapter, Windows SID lookup, actual security-descriptor API calls, transaction journal, or machine-level verification. The caller's transaction-ownership assertion is a trust boundary and must only be supplied by a future installer that records successful creation itself. Do not use a caller-provided boolean from untrusted input. Existing/pre-existing directories remain ineligible for ACL replacement. SCM installation and service start remain disabled; broker IPC and managed credential delivery remain disabled.

**M28.47 verification (user-reported, 2026-12-22):** `pytest tests/test_windows_acl.py tests/test_windows_service_provisioning.py tests/test_windows_scm_service.py -q` — **24 passed, 2 skipped in 1.08s**. This verifies the injected/mock ACL boundary and existing provisioning/SCM unit tests. It does not verify concrete Windows API calls, live ACL changes, transaction journaling, SCM installation, or service identity on the target machine.

## M28.48 — Concrete pywin32 ACL adapter (mutation gated)

`integrations/windows_acl_pywin32.py` adds a lazily imported pywin32 adapter for the tested ACL boundary. It resolves account names with `LookupAccountName`, converts SIDs to their canonical string form, inspects directory/reparse attributes with `win32file.GetFileAttributes`, reads DACL security descriptors with `GetFileSecurity`, and converts descriptors to/from SDDL. The write path uses `SetFileSecurity` with DACL and protected-DACL security-information flags.

The adapter is not automatically selected by the provisioning plan. Its mutation switch defaults to disabled, and the backend remains read-capable by default. **Do not enable mutation for machine provisioning yet:** the current path-based SetFileSecurity operation has a path re-resolution/TOCTOU window between eligibility checks and the security change. A handle-anchored implementation, durable transaction journal, ownership proof, and Windows target-machine tests are still required before enabling it. Mocked tests validate the pywin32 call contract only; they do not exercise Windows APIs.

The virtual service-account SID may not resolve until SCM has registered the service. Principal resolution must fail closed if Windows cannot resolve it; do not substitute a guessed or derived SID. Service registration, service SID configuration, recovery settings, and credential provisioning remain separate blocked gates.


## M28.49 — Handle-anchored ACL contract and transaction receipts (prototype)

Added `integrations/windows_acl_handles.py` with a handle-oriented adapter contract and `WindowsHandleDirectoryAclBackend`. The backend opens the target once, checks directory/reparse attributes and file identity through that handle, validates a transaction receipt against the same handle identity, and performs DACL snapshot/write/read-back/restore through handle methods before closing the handle. It never calls the path-based mutation adapter. Tests cover receipt ownership, transaction invalidation, identity replacement, reparse/non-directory rejection, handle closure, and restoration after verification failure.

**Important limitation:** this milestone supplies the handle-based boundary and a process-local transaction authority prototype, not a concrete pywin32 handle adapter or durable transaction journal. The authority can only provide in-process receipt binding; it is not crash-safe or independently authenticated against arbitrary in-process callers. The existing pywin32 adapter remains path-based and mutation-disabled. Do not enable live ACL mutation or provisioning. Next gates are a concrete pywin32 handle implementation using Windows handle security APIs, an ACL-protected durable transaction journal with recovery semantics, and target-Windows verification. No machine ACLs or services were changed.


**M28.49 verification (user-reported, 2026-12-22):** `pytest tests/test_windows_acl_handles.py tests/test_windows_acl_pywin32.py tests/test_windows_acl.py tests/test_windows_service_provisioning.py tests/test_windows_scm_service.py -q` — **37 passed, 2 skipped in 0.82s**. The rollback test injects a mismatched read-back after the write, proving the backend restores and verifies the prior DACL. This is mock/interface-level verification; it does not establish concrete Windows handle API behavior or live ACL safety.


## M28.50 — Concrete pywin32 handle ACL adapter

Added `integrations/windows_acl_pywin32_handles.py` implementing the M28.49 handle contract. It opens the final directory component with `CreateFile` using `FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT`, requests `READ_CONTROL | WRITE_DAC | FILE_READ_ATTRIBUTES`, and obtains directory/reparse attributes plus volume/file identity from `GetFileInformationByHandle`. DACL reads use `GetSecurityInfo`; DACL writes use `SetSecurityInfo` against the same handle and set the protected-DACL information flag. A NULL DACL is rejected. The wrapper owns and closes its pywin32 handle. The no-follow flag applies to the final path component; Windows still resolves intermediate path components while opening the full path. Therefore this does not yet establish trusted-parent ancestry against concurrent ancestor replacement/reparse changes. A hardened implementation must anchor traversal from a trusted directory handle (or otherwise prove and hold the complete parent chain) before live provisioning.

The handle adapter's mutation flag defaults to false. The existing path-based adapter remains separately mutation-disabled. A read-only Windows integration test is available only when explicitly opted in with `FRANKENSTEIN_RUN_WINDOWS_ACL_READ_TESTS=1`; ordinary tests use injected API doubles. **This is not approval for live provisioning:** the receipt authority remains process-local, there is no durable ACL-protected transaction journal/recovery, and target-Windows API verification has not yet been reported. No ACL or service changes are performed by this milestone.


**M28.50 focused verification (user-reported, 2026-12-22):** `pytest tests/test_windows_acl_pywin32_handles.py tests/test_windows_acl_handles.py tests/test_windows_acl_pywin32.py tests/test_windows_acl.py tests/test_windows_service_provisioning.py tests/test_windows_scm_service.py -q` — **44 passed, 3 skipped in 0.84s**. This verifies the mocked pywin32 handle API contract and related ACL/provisioning/SCM unit tests. The opt-in real-Windows read-only integration test was not established by this result; target-Windows API behavior, trusted-parent ancestry, durable transaction journaling/recovery, and live ACL mutation remain unverified and disabled.


## M28.51 — Trusted-parent traversal contract

The handle ACL backend now traverses an absolute target path component-by-component through `open_directory_root` and `open_directory_child` adapter operations. Each component is opened relative to the previously validated open parent handle; the parent remains open until the child has been checked as a directory and rejected if it is a reparse point. Only then is the parent handle closed. The final ACL snapshot, write, read-back, and rollback continue to use the final returned handle. Relative paths are rejected and there is no full-path fallback in the backend.

This milestone establishes and tests the traversal contract, not the native Windows implementation. `PyWin32WindowsHandleAclAdapter` deliberately rejects the new root-relative operations until they are implemented using a supported native Windows relative-open primitive. Its existing `open_directory(path)` remains a final-component-only operation and is not used by the backend. Therefore the concrete adapter cannot yet be used for ACL application through this backend. The native relative-open implementation must validate the volume root, use parent-relative opens for every component, request no-follow semantics for each child, verify directory/reparse attributes from each returned handle, and fail closed for unsupported path forms. Mutation remains disabled; no ACL or SCM changes were made.


**M28.51 focused verification (user-reported, 2026-12-22):** `pytest tests/test_windows_acl_handles.py tests/test_windows_acl_pywin32_handles.py tests/test_windows_acl_pywin32.py tests/test_windows_acl.py tests/test_windows_service_provisioning.py tests/test_windows_scm_service.py -q` — **48 passed, 3 skipped in 0.90s**. This verifies the parent-relative traversal contract using test doubles and the associated ACL/provisioning/SCM unit tests. It does not verify native Windows relative opens; the pywin32 adapter intentionally fails closed for those operations. No live ACL changes.


## M28.52 — Native Windows parent-relative directory opens

Added `integrations/windows_nt_relative_open.py` and wired it into `PyWin32WindowsHandleAclAdapter`. The adapter opens a local drive-letter root with `NtCreateFile` using a fully qualified NT path, then opens each single child component with `NtCreateFile` using `OBJECT_ATTRIBUTES.RootDirectory` set to the already-open parent handle. This ensures the root handle is also created by the native file-open API. Each child request uses `FILE_DIRECTORY_FILE` and `FILE_OPEN_REPARSE_POINT`, `FILE_OPEN` (never create), shared read/write/delete access, and the required directory traversal/read-ACL/write-ACL/read-attributes/synchronization access. The traversal layer checks the returned handle's directory and reparse attributes before releasing the parent. Component names reject separators, drive syntax, dot components, trailing dot/space, NUL, and overlong UTF-16 names. No full-path fallback is used.

The implementation currently supports only local drive-letter volume roots. UNC paths, volume-GUID paths, and other device/namespace forms fail closed. The native syscall binding and `pywintypes.HANDLE` wrapping are covered by injected tests, not yet by a real Windows run. The opt-in read-only test now exercises a multi-component parent-relative walk and final-handle DACL read. This is still not permission to mutate ACLs: durable ACL-protected transaction journaling/recovery, transaction authority hardening, and real Windows verification remain outstanding. No ACL or SCM changes were made.

Implementation references: [Microsoft `NtCreateFile` documentation](https://learn.microsoft.com/en-us/windows/win32/api/winternl/nf-winternl-ntcreatefile) documents `OBJECT_ATTRIBUTES.RootDirectory` relative-name semantics, `FILE_DIRECTORY_FILE`, and `FILE_OPEN_REPARSE_POINT`. [Microsoft `OBJECT_ATTRIBUTES` documentation](https://learn.microsoft.com/en-us/windows/win32/api/ntdef/ns-ntdef-_object_attributes) describes the root-directory handle.


**M28.52 verification correction:** The first focused Windows run exposed two test issues (the embedded-NUL validator compared against the four-character escape spelling, and the NTSTATUS test expected a different sanitized error string); both are corrected. The two opt-in real-Windows ACL tests now skip when the optional `windows-service` extra (`pywin32`) is not installed. To execute those real Windows reads, install with `python -m pip install -e ".[windows-service,dev]"` and set `FRANKENSTEIN_RUN_WINDOWS_ACL_READ_TESTS=1`. No ACL mutation is enabled.


M28.52 target-machine follow-up: Windows testing exposed additional pywin32 constant assumptions and a rejected NT object-manager drive-root spelling. The concrete adapter now opens a strictly validated local drive root through Win32 CreateFile with backup-semantics/open-reparse-point flags, then opens every descendant through NtCreateFile relative to the validated parent handle. Reparse-point detection uses the SDK attribute bit directly. The opt-in read-only Windows checks must be rerun; ACL mutation remains disabled.


## Durable provisioning journal and crash recovery boundary

The first durable journal primitive is \`integrations/windows_provisioning_journal.py\`. It stores append-only, versioned JSONL events with a per-transaction sequence, duplicate-key rejection, SHA-256 hash chaining, an inter-process lock, and durable file flush. Each resource intent stores the previous and desired state before any future mutation. The journal rejects commit until all intended resources have a verified applied state, and rejects rollback closure until every intended resource has a recorded restoration.

Recovery is a **read-only plan**, not an executor. The caller must inspect each resource and supply its observed state. A resource is eligible for a proposed restore only when an apply event was durably recorded and the observed state still equals the journaled desired state. If the process may have changed a resource but crashed before recording the apply event, the planner requires manual reconciliation; it does not infer success or overwrite state. A value matching neither the previous nor desired state also requires manual reconciliation. The planner never mutates ACLs, directories, SCM configuration, or credentials.

**Not yet a privileged recovery store:** hash chaining detects accidental corruption and record tampering that does not recompute the chain, but it is not an authenticity mechanism. The journal directory must be protected by a trusted Windows ACL before any privileged use; this implementation does not provision or verify that ACL. The future installer must also bind each resource observation to stable handle identity and perform compare-before-restore through the same trusted handle. Until those controls and target-machine tests pass, ACL mutation and service installation remain disabled.


## M28.54 — Read-only provisioning journal store security preflight

Added `integrations/windows_provisioning_store_guard.py`. The guard traverses the
journal directory from a local drive root through validated parent handles,
rejects non-directory and reparse-point handles, reads the DACL from the final
handle, and requires exact equality with the reviewed protected full-control
allow-list compiled from the supplied provisioning policy. It checks the
directory identity before and after the DACL read and returns a descriptive
attestation containing the observed path, volume/file identity, and expected
SDDL. It performs no writes.

This is deliberately a **preflight primitive, not a secure journal store**.
The existing journal still opens its lock and JSONL files by pathname after
checking the directory. A directory-only preflight cannot close the race
between verification and those later path-based opens, nor does it validate
the individual file DACLs or authenticate the hash chain. Do not wire this
attestation into privileged authorization, enable journal recovery, or enable
ACL/SCM mutation. The next gate is handle-relative file creation/open/read/
append for the journal and lock, with no-follow semantics, stable file
identity, protected file ACL verification, and Windows target-machine tests.


### M28.54 Windows traversal access correction

Target-machine testing exposed that the first parent-relative child open
requested READ_CONTROL and WRITE_DAC on every ancestor. That is unnecessary
for traversal and is denied on ordinary protected ancestors such as
`C:\\Users`. The handle walk now distinguishes intermediate components from
the final target: ancestors request only FILE_READ_ATTRIBUTES, FILE_TRAVERSE,
and SYNCHRONIZE; the final target retains the DACL rights required by the
handle-based ACL backend. The native component validator also rejects a
single backslash (not merely a doubled backslash) within a child name. This
does not weaken reparse-point checks or introduce path-based fallback.


The concrete adapter preserves `final=True` as the default for direct
`open_directory_child` calls, maintaining the original public method behavior
for callers that explicitly open a target child. The anchored path walker passes
`final=False` for intermediate components and `final=True` only for the
requested target, so traversal ancestors do not receive unnecessary DACL rights.


## M28.55 — Retained verified provisioning-store handle

The store guard now offers open_verified(), returning a
process-local lease that owns the exact directory handle used for the
trusted-parent walk, identity checks, and protected-DACL comparison. The
handle remains open for the lease lifetime and is exposed as the parent
anchor for future child-relative file operations. verify() remains
backward-compatible: it returns the immutable attestation and closes the
temporary handle. The lease is context-manageable and closes idempotently.

**Security boundary:** retaining the handle prevents a future implementation
from having to resolve the directory path again between preflight and file
access, but this milestone does not yet implement those relative file
operations. The current journal still uses path-based lock and JSONL opens.
Do not treat the lease or attestation as authorization for recovery or
privileged mutation. The next implementation must open the lock and journal
relative to lease.directory_handle, reject reparse points, verify stable
file identities and protected file DACLs, and keep all reads/appends/locking
on those handles. No machine changes are made.


## M28.56 — Native parent-relative file-open primitive

The native opener and concrete pywin32 handle adapter now support opening an
existing file relative to a retained, verified directory handle. The native
request uses FILE_OPEN (never create), FILE_NON_DIRECTORY_FILE,
FILE_OPEN_REPARSE_POINT, and synchronous I/O. The caller must provide an
explicit positive access mask. The adapter returns an owned handle wrapper
and exposes volume/file identity, regular-file/reparse metadata, and DACL
reads through that exact handle. There is no pathname fallback.

**Not yet a journal-store implementation:** provisioning.jsonl and
provisioning.lock continue to use path-based Python file opens. This slice
only establishes the native file-handle primitive and inspection methods.
Before journal use, a store layer must validate both file handles against
the reviewed protected DACL, enforce stable identity, and implement
inter-process locking plus durable append/read operations on those handles.
No ACL or SCM mutation is enabled.


## M28.57 — Verified parent-relative provisioning store files
The provisioning-store lease now opens the existing `provisioning.lock` and
`provisioning.jsonl` files relative to its retained verified directory handle.
Only those two reviewed single-component names are accepted. File opens request
read-only inspection access (READ_CONTROL, FILE_READ_ATTRIBUTES, SYNCHRONIZE)
and use the native no-follow, non-directory `FILE_OPEN` primitive; missing
files fail closed and are never created.

Each returned handle is checked as a regular non-reparse file. The lease reads
the file DACL through that same handle and requires exact equality with the
reviewed protected principal/rights policy, using non-inheriting file ACEs.
Volume/file identity is sampled before and after DACL inspection and must remain
stable. Verified file handles remain owned by the lease and are closed before
the retained directory handle. Duplicate opens and unreviewed filenames are
rejected.

**Important limitation:** this is a read-only handle-bound open and inspection
layer, not yet the journal store. The journal still performs its actual locking,
reads, and appends through path-based Python file operations. No native file
locking, handle-based reads/appends, file creation, ACL mutation, SCM operation,
or automatic recovery is enabled. The next gate is to implement durable
locking/read/append directly on these retained handles and integrate the
journal without any Windows pathname fallback. The directory and file DACL
policy must be provisioned by a trusted installer before these checks can pass.


## M28.58 — Handle-bound Windows provisioning journal I/O

The provisioning-store lease now opens the lock and journal with distinct,
least-privilege data access: the lock file receives read/write-data access for
byte-range locking, while the journal receives read-data plus append-data
(no arbitrary overwrite access). The pywin32 adapter duplicates each already
verified file handle into a short-lived CRT descriptor; the duplicate refers
to the same underlying file object and is closed after each operation. The
lease retains the original verified handles and closes them before the parent
directory handle.

On Windows, the journal now requires a verified store lease and fails closed
without one. It performs lock initialization, one-byte inter-process locking,
journal reads, append-only writes, and durable flushes through descriptors
duplicated from those retained handles. Windows journal code has no pathname
fallback and never creates either file. The POSIX implementation remains
path-based and unchanged.

The Windows lock uses a single-byte msvcrt.locking range on the retained
lock-file object. Journal appends use append-only access granted at native
open and O_APPEND; writes are completed in a loop and flushed before return.
The journal hash chain remains corruption/tamper detection, not authentication.

**Verification boundary:** unit tests use a descriptor-backed test lease; the
opt-in target-Windows test must verify pywin32 handle duplication and actual
file descriptor reads. This milestone does not provision files or ACLs and
does not authorize ACL mutation, SCM installation, privileged recovery, or
automatic rollback. Existing provisioning files must already exist and pass
the reviewed directory/file DACL checks.


**Target-Windows verification:** M28.58 passed the focused provisioning-store, journal, native relative-open, pywin32 handle, ACL, service provisioning, and SCM test suites: **112 passed, 3 skipped**. The opt-in real-handle descriptor test was enabled for this run.


## M28.59 — Verified journal session ownership

The journal now provides `open_verified_store()`, which obtains a retained
store lease from the reviewed guard and binds the journal session to the same
normalized directory identified by both the policy and the lease attestation.
The returned journal owns that lease and closes it on explicit `close()` or
context-manager exit. Construction failures close the newly acquired lease,
and closed journal sessions reject further operations. Direct constructor
injection remains available for controlled integrations and tests; ownership
stays with the caller in that case.

This is a lifecycle and capability-binding improvement only. It does not
perform provisioning, mutate ACLs or SCM state, execute recovery, or authorize
resource rollback. Windows journal I/O remains lease/handle-bound; the recovery
planner remains read-only.


**Target-Windows verification:** M28.59 passed the focused provisioning-store, journal, native relative-open, pywin32 handle, ACL, service provisioning, and SCM suites: **115 passed, 3 skipped**. The opt-in real-handle test was enabled for this run.


## M28.60 — Plan-bound read-only provisioning transaction session

A `WindowsServiceProvisioningPlan` can now open a transaction session using
a dedicated journal directory, the reviewed store guard, and its matching ACL
policy. The session factory rejects relative journal paths and any journal
directory that is equal to, inside, or an ancestor of a managed provisioning
directory. It then delegates to the journal's verified-store factory, binding
the session lifetime to the retained directory/file handles.

The returned facade intentionally exposes only validated event reads,
read-only recovery planning, and close/context-manager operations. It does
not expose append, ACL mutation, directory creation, credential operations,
SCM changes, or rollback execution. The journal directory and files must
already exist and pass the reviewed protected DACL policy. Hash chaining
remains integrity detection rather than authentication. This milestone does
not authorize privileged recovery or live provisioning.

Target-Windows verification: the focused provisioning-store, journal, native relative-open, pywin32 handle, ACL, service provisioning, and SCM suites passed with **119 passed, 3 skipped**. The opt-in real-handle test was enabled.


## M28.61 — Read-only provisioning recovery coordinator

The journal exposes `recovery_snapshot()`, which reads and validates the
journal and derives compare-before-restore actions while holding one journal
lock. This ensures the event list and derived actions in a recovery report
refer to the same journal snapshot.

`WindowsProvisioningRecoveryCoordinator` accepts only a transaction-session
object exposing this snapshot capability. It returns an immutable report
with transaction status and per-resource evidence: prior and desired values,
caller-observed value, durable apply/verification/restoration records, and
the conservative recovery classification. Missing observations, intents
without an apply record, and unexpected values require manual reconciliation.
A desired-state match is merely a proposed restore candidate, never an
instruction to mutate.

The coordinator has no resource adapter or mutation API. Reports explicitly
mark automatic recovery as false and mutation authorization as false. No
ACL, filesystem, credential, or SCM changes are performed. Target-Windows
verification is pending.


**M28.61 target-Windows verification (user-reported, 2026-12-22):** The focused provisioning-store, journal, recovery coordinator, native relative-open, pywin32 handle, ACL, service provisioning, and SCM suites passed with **124 passed, 3 skipped**. The opt-in real-handle test was enabled. This verifies the read-only recovery report and journal snapshot behavior; it does not authorize automatic rollback or live ACL/SCM mutation.


## M28.62 — Identity-bound provisioning recovery evidence

The recovery coordinator now accepts immutable `ProvisioningResourceObservation`
records instead of bare resource-value strings. Each observation carries a
resource ID, stable resource identity, observed value, and evidence-source
label. Coordinator construction requires a reviewed mapping of expected
resource identities. It compares each observation's identity to that mapping
and passes only matched values to the journal's existing recovery planner.
Mismatches are withheld from the planner and reported as
`identity_mismatch_manual_reconciliation`; absent expected bindings are
reported separately. Reports retain both identities, the evidence-source
label, and an explicit identity-match flag.

This does not itself inspect Windows handles, query SCM, or authenticate
caller-supplied evidence. Identity strings and evidence-source labels are
claims supplied by the caller; the expected mapping must be independently
reviewed, and a future native collector must bind observations to the actual
opened handle or SCM object. No automatic rollback, ACL mutation, filesystem
mutation, credential operation, or SCM change is introduced.

Target-Windows verification: 126 passed, 3 skipped in 1.78s (user-reported 2026-12-22).


## M28.63 — Native handle-bound directory resource observation

`WindowsDirectoryAclObservationSource` now collects a directory's stable
volume/file identity and DACL from one native handle. It uses the anchored
parent-relative traversal but opens the final target with a dedicated
read-only access mask (READ_CONTROL plus required metadata/traversal rights,
without WRITE_DAC). It rejects non-directory and reparse-point targets,
samples identity before and after the DACL read, and closes the handle chain
deterministically. The emitted observation uses the same immutable record
consumed by the recovery coordinator and a fixed evidence-source label.

The collector is intentionally limited to directory ACL resources. It does
not query SCM, inspect arbitrary files, authenticate the expected-identity
inventory, or authorize a restore. The expected identity must be independently
reviewed and must match the volume serial/file index emitted by the collector.
No ACL, filesystem, credential, or SCM mutation and no automatic rollback is
enabled.

Target-Windows verification: **130 passed, 3 skipped in 1.83s** (user-reported 2026-12-22).


## M28.64 — Coordinator-owned native directory observations

The recovery coordinator accepts an optional concrete
`WindowsDirectoryAclObservationSource`. When configured,
`assess_directories()` accepts only resource-ID-to-`pathlib.Path` mappings
and performs the native observation itself. Callers do not pass identity,
DACL, or evidence-source strings to this entry point; those values are
produced by the configured handle collector and then checked against the
reviewed expected-identity inventory. The coordinator rejects duck-typed
lookalike source objects. The lower-level `assess(observations)` remains
available for caller-asserted evidence and tests, and must not be confused
with the native collection path.

This narrows accidental evidence substitution but is not a security boundary
against arbitrary in-process Python code: the caller still controls object
construction and can inject an adapter when constructing the concrete source.
The expected identity inventory must remain independently reviewed. No
automatic rollback, ACL/filesystem mutation, credential operation, or SCM
change is enabled.

Target-Windows verification (user-reported, 2026-12-22): **133 passed, 3 skipped in 1.91s**. The focused provisioning-store, journal, recovery coordinator, native relative-open, pywin32 handle, ACL, service provisioning, and SCM suites passed with the opt-in real-handle read test enabled. This verifies the coordinator-owned native directory observation path and associated read-only recovery behavior; it does not authorize automatic rollback or live ACL/SCM mutation.


## M28.65 — Journal-bound native directory resource definitions

Provisioning intent records now optionally carry an absolute resource-definition
path. The definition is included in the event hash, validated when the journal
is read, and exposed through the read-only transaction facade. Legacy schema-v1
records without this optional field remain readable and are treated as having
no recorded definition; they cannot be used by the native directory assessment
entry point.

The coordinator's native directory assessment no longer accepts a caller path
mapping. It resolves resource IDs and absolute paths from validated journal
intent records, collects each DACL through the native handle observer, and
checks that the journal event sequence remains unchanged across observation.
This removes assessment-time path substitution. The definition is still an
intent recorded by the transaction, not proof that a privileged installer
created or owns that directory; expected handle identities remain independently
reviewed. Recovery remains read-only and requires manual reconciliation where
no definition or matching identity exists. No ACL, filesystem, credential, or
SCM mutation and no automatic rollback are enabled.

Target-Windows verification: pending user run.


M28.65 verification: target-Windows focused suite passed — 133 passed, 3 skipped (2026-12-22). This verifies journal-bound native directory observation and the legacy journal compatibility path covered by the suite.
