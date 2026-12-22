# Windows Worker Service Identity

**Status:** Deployment architecture decision; current interactive-token diagnostic completed; SCM host not implemented.  
**Milestone:** M28.44 prerequisite.

## Current deployment fact

The implemented Windows worker integration uses Task Scheduler with the current user's interactive logon token. The task action enters the normal `frank worker run` CLI and selects persistent mode. This is useful for unattended same-user orchestration, but it does not create a Windows service SID and does not establish a distinct security principal for the trusted broker.

Therefore, the restricted-token candidate in `WINDOWS_RESTRICTED_TOKEN_HARNESS_BOUNDARY.md` cannot be enabled by the current deployment. Do not infer a service SID from the worker ID, task name, executable path, or user SID.

## Required trusted-host model

The broker-owning worker must run as a Windows Service Control Manager (SCM) service with a dedicated virtual service account, for example `NT SERVICE\\FrankensteinWorker`, and the service SID must be enabled in its process token. The service SID—not the interactive user SID, task name, or process metadata—is the trusted broker principal.

The service host must:

- Use a dedicated, stable service name and configure the service SID as unrestricted for the trusted worker process (the harness receives a separately derived restricted token with that service SID disabled).
- Run under a least-privilege virtual service account; do not use LocalSystem or an administrator account by default.
- Keep the existing `ApplicationRuntime`, `WorkerService`, and `WorkerHost` lifecycle ownership. SCM start/stop callbacks adapt to the existing start, request-shutdown, drain, and stopped barrier rather than reimplementing task orchestration.
- Preserve the current Task Scheduler mode as an explicitly lower-trust development/on-demand mode. It must not start the credential broker or managed credential delivery.
- Protect service configuration, executable, Python environment, policy, and working directories from modification by the harness identity.
- Install, update, stop, and uninstall only through explicit administrator-approved operations. Never silently elevate or change the user's existing scheduled task.

## Service wrapper implementation gate

Before adding a dependency or installer, compare two supported hosting approaches:

1. A small native Windows service host that starts the existing Python worker process and supervises its lifetime; or
2. A Python SCM integration using a maintained Windows service package as an optional Windows extra.

The selected host must correctly implement SCM service status transitions, startup failure reporting, stop controls, bounded graceful drain, crash recovery, and service SID verification. A console process launched by SCM without a real service control handler is not an acceptable service implementation.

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
