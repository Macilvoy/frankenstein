# Windows Restricted-Token Harness Boundary

**Status:** Design candidate; not implemented or validated on the target Windows machine.  
**Milestone:** M28.44  
**Platform:** Windows first; shared orchestration and broker contracts remain platform-neutral.

## 1. Decision to evaluate

AppContainer remains preferred when a harness passes its compatibility gate. Hermes 1.0.2 does not pass the current AppContainer launch test. The fallback candidate is a restricted primary token derived from the trusted worker token, with a per-execution restricting SID and the worker service SID excluded from the harness token. This is a feasibility candidate, not an approved security boundary.

This avoids storing a second Windows account password and moving orchestration into another service identity. It does not create a separate logon identity: the normal user SID may remain in the restricted token. Security therefore depends on restricted-token access checks and resource ACLs, not the account name.

## 2. Intended process topology

- **Trusted worker:** Runs as an installed Windows service and owns orchestration, authorization, broker invocation, and the broker named-pipe server. The current Task Scheduler deployment does not itself provide a service SID; that deployment distinction must be addressed before implementation.
- **Harness process tree:** Launched with a restricted primary token derived from the worker token. The token disables the worker service SID and includes a unique per-execution restricting SID. Remove unnecessary privileges and apply a low-integrity label only if compatible.
- **Job Object:** Create the harness suspended, assign it to a kill-on-close Job Object before resume, prohibit breakaway, and supervise the process tree.
- **Broker pipe:** DACL grants access to the worker service SID only. It must not grant access to the interactive user SID, broad groups, or the per-execution restricting SID. The server verifies the connecting process token and expected Job Object relationship before reading any request.
- **Project files:** Grant only required access to the per-execution restricting SID (and the normal worker identity where independently required). Do not grant broad user-profile, credential-store, or repository-parent access.
- **Other worker channels:** Existing same-user status/control files remain telemetry/control only. They are not broker authentication and must not carry operation requests or credential material.

## 3. Required Windows token semantics

A prototype must establish all of the following using kernel-reported token data:

1. The trusted worker token contains the expected service SID with an enabled attribute.
2. The restricted harness token does not have the worker service SID enabled for access checks. Disabled/deny-only is acceptable only if the broker pipe access check demonstrably rejects it.
3. The restricted token contains exactly the intended restricting SID set.
4. The restricted token has the expected restricted-token flags and privileges; unnecessary privileges are removed.
5. The launched process actually runs with that token, inspected from its process handle.
6. The broker pipe DACL allows the trusted worker and rejects both the restricted harness and a normal same-user process before request bytes are read.
7. A resource ACL granting the restricting SID permits the intended project operations, while a user-SID-only test resource is denied. This validates the restricting-SID access-check intersection rather than merely inspecting token metadata.

If the restricted token can open the broker pipe, user-SID-only resources remain accessible contrary to the expected access check, or the harness can recover/use the worker service SID, this candidate fails.

## 4. Process creation and supervision contract

Use supported Windows APIs to create a restricted primary token and launch the harness suspended. Never serialize tokens, put them in environment variables, or expose token handles to the harness. The worker retains process and Job Object handles.

Before resume, verify the child token and restricting SID, assign the process to a kill-on-close Job Object with breakaway disabled, verify membership, and establish the per-execution broker identity binding. Any failure terminates the suspended process and closes temporary resources. No fallback to ordinary subprocess.Popen is allowed for a broker-enabled execution.

The production adapter must preserve bounded output capture, secret redaction, cancellation, timeout, process-tree termination, and execution identity/recovery contracts. If the current adapter cannot safely own the native process handle, implement a separate Windows launcher primitive behind the existing adapter contract.

## 5. Feasibility sequence

Implement one opt-in diagnostic/prototype, not a production launcher:

1. Inspect the actual worker token and identify the service SID available in the installed-worker deployment. Do not assume one exists for Task Scheduler.
2. Create a disposable restricting SID and restricted primary token in memory.
3. Launch a Windows-owned harmless executable suspended; verify token groups, restricted SIDs, integrity level, privileges, and Job Object membership.
4. Create a temporary named pipe whose DACL grants only the worker service SID. Verify the worker connects, the restricted harness cannot, and a normal same-user process cannot. Authenticate before reading request data.
5. Create temporary ACL test directories: one accessible to the restricting SID and one accessible only to the normal user SID. Verify expected allow/deny outcomes.
6. Close handles, terminate the job, and remove only temporary test artifacts. Do not modify user-profile, harness-installation, or repository ACLs.
7. Only after the primitive passes, repeat with a harmless harness version command. This is a separate compatibility gate.

All diagnostics must be opt-in, no-credential, bounded, and self-cleaning. Never apply permanent ACL changes or create/delete local accounts as part of the feasibility probe.

## 6. Rejected shortcuts

- Running the harness as the same unrestricted interactive user and relying on a same-user named-pipe DACL.
- Treating close_fds, a random pipe name, parent PID, process name, command line, or caller-supplied worker ID as authentication.
- Granting the interactive user SID access to the broker pipe.
- Granting recursive access to the user profile, package manager, repository, or harness installation.
- Assuming CodexSandboxUsers is equivalent to an AppContainer package SID or a restricted-token SID.
- Enabling credentials because a version command or isolated primitive probe succeeds.
- Automatically falling back from restricted-token launch to an ordinary launch.

## 7. Enablement gates

This candidate is not a production security boundary until all are evidenced: kernel-verified token identity and restriction semantics; broker pipe DACL and server-side peer authentication including same-user negative tests; Job Object assignment before resume and helper-process containment; minimal project/configuration access with explicit ACL tests; representative harness workflow (including Hermes if supported); and trusted orchestrator mediation, execution-bound authorization, strict operation schemas, output redaction, cancellation/revocation, crash/replay behavior, and end-to-end evidence that credentials never enter harness state.

Until then, production broker IPC, harness operation registration, and managed credential delivery remain disabled. If the restricted-token candidate fails any access-check or process-creation requirement, stop and evaluate a separately provisioned low-privilege local account/service architecture as a distinct design; do not silently broaden this candidate.
