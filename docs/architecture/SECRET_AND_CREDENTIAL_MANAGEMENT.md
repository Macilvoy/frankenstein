# Runtime Secret Resolution and Credential Management

**Status:** Approved architecture specification  
**Phase:** Frankenstein Phase 3 — Project and Resource System

## 1. Purpose

Provide secure, scope-aware credential management and runtime secret resolution for Frankenstein, allowing harnesses and tools to authenticate without exposing credential values to project configuration, resource packages, agent context, persistent task data, or logs.

Frankenstein owns credential references, authorization, resolution, delivery policy, lifecycle management, and auditing. Credential providers own secure storage and retrieval.

## 2. Core security invariants

1. Ordinary Frankenstein configuration and persistent project data never contain resolved secret values.
2. Credentials are resolved only when required for an authorized execution.
3. Every execution receives an explicit credential allowlist.
4. Access defaults to deny.
5. A task cannot grant itself additional permissions.
6. Credential values are not exposed to agent prompts or model context by default.
7. Secret values are never persisted in task snapshots, resource locks, project manifests, resource history, or audit events.
8. No implicit credential fallback or cross-project inheritance.
9. Security failures fail closed.
10. Credential use and management operations are auditable without recording secret values.

## 3. Credential references

Configuration uses logical credential names rather than embedding values.

Example:

```yaml
credentials:
  openai:
    provider: env
    key: OPENAI_API_KEY
```

A resource or harness configuration references the logical name:

```yaml
authentication:
  credential: openai
```

References identify a provider and provider-specific key or identifier. They may also declare expected credential type and non-secret metadata.

Inline secret values, arbitrary shell commands, and implicit environment-variable expansion are prohibited.

## 4. Credential providers

Two providers are first-class from the initial implementation:

- **Environment variables:** suitable for automation, CI, and externally managed environments.
- **OS credential stores:** suitable for persistent interactive use.

OS credential-store targets:

- Windows Credential Manager.
- macOS Keychain.
- Linux Secret Service or compatible keyring.

The provider interface must support future external secret-manager adapters without requiring changes to the runtime resolver.

Project-local plaintext credential files are prohibited by default. No silent fallback to plaintext storage is permitted.

## 5. Credential scopes and precedence

Three scopes are supported:

| Scope | Availability |
|---|---|
| User-global | Authorized projects belonging to the current OS user |
| Project | One explicitly associated project |
| Task/session | One task or execution session |

Resolution precedence:

**Task/session → Project → User-global**

Precedence does not imply automatic inheritance. A higher scope overrides a lower scope only when explicitly configured for the requested logical credential.

Projects cannot enumerate or access other projects' credentials. Project-to-global references require explicit authorization.

Cloning or relocating a project does not copy credentials. Unregistering a project does not delete credentials. Removing a reference does not automatically delete the underlying secret.

## 6. Credential management interface

Frankenstein provides a built-in CLI initially, with GUI support planned later.

Supported operations:

- Add.
- Reference.
- Inspect metadata and availability.
- Update.
- Rotate.
- Validate.
- Revoke.
- Delete, with explicit confirmation.

The interface must never echo secret values. Rotation preserves logical references. Revocation and reference removal are distinct operations.

Credential deletion requires explicit confirmation and must identify the provider and stored credential being deleted.

## 7. Runtime resolution and delivery

Resolution lifecycle:

1. Load configuration containing references only.
2. Validate references and provider availability.
3. Authorize the requested credential against applicable policies.
4. Resolve immediately before execution.
5. Deliver through an approved harness-specific channel.
6. Retain only for the necessary execution lifetime.
7. Invalidate and release managed credential material when no longer needed.

Supported delivery methods:

- Explicitly allowlisted process environment variables.
- Protected temporary credential files only when required by a compatible integration.
- Standard input or IPC when supported.

Credential values in command-line arguments are prohibited.

Harness adapters must declare their credential requirements, supported delivery mechanisms, subprocess behavior, environment forwarding, and ability to keep values out of model context.

If safe delivery cannot be established, execution is rejected.

## 8. Process isolation

Each execution receives only its explicitly authorized credentials.

- No wholesale inheritance of the Frankenstein environment.
- No unrelated credentials passed to harnesses or child processes.
- No automatic credential sharing between agents, roles, or parallel tasks.
- Reviewer, debugger, and other roles receive no executor credentials by default.
- Harness adapters must enforce the declared credential allowlist.
- Revocation blocks future resolutions; immediate enforcement against active processes requires explicit termination or supported invalidation.

## 9. Authorization and approvals

Credential access requires permission from all applicable layers:

1. User policy.
2. Project policy.
3. Task authorization.
4. Harness authorization.

All layers must permit the operation.

Authorization defaults to deny. Agents may request access but cannot approve their own requests or expand their permissions.

Access can be granted for a task, session, project, or harness. High-risk credentials may require per-task or per-session confirmation.

### Execution modes

- **Manual:** approve each new credential grant.
- **Guided:** approve new grants; reuse explicitly persistent grants within their defined scope.
- **Autonomous:** use pre-authorized policies; never self-approve new permissions.
- **CI/headless:** require explicit credentials and policies; fail immediately if approval would be required.

Persistent grants identify the credential, project, permitted operation, task or workflow scope, and recipient harness.

## 10. Secret protection and redaction

A centralized Secret Protection Layer serves the orchestrator, harness adapters, tools, logging, storage, and external-output boundaries.

It provides:

- Exact-value redaction for resolved credentials.
- Detection of common encoded representations where practical.
- Structured-field filtering for sensitive fields.
- Pattern-based detection of common credential formats.
- Streaming-aware redaction across output chunks.
- Sanitization of exceptions, tracebacks, stdout, stderr, and agent-generated output before persistence or forwarding.

If redaction fails, sensitive output must not be persisted or externally forwarded. The execution coordinator performs a second redaction pass on adapter results before persistence and forwarding; adapter capture remains responsible for redacting durable output streams so the protection survives worker restart. A failed or oversized redaction is recorded on the attempt and permanently blocks result persistence for that execution, including after coordinator restart.

Redaction is defense in depth, not permission to expose secrets to models or arbitrary processes. It cannot guarantee detection of every transformed or partially disclosed secret.

## 11. Expiration, rotation, and revocation

- Enforce provider-reported expiration.
- Support user-defined expiration where provider metadata is unavailable.
- Warn before configured expiration deadlines.
- Support configurable rotation policies and reminders.
- Never silently generate or replace external provider credentials.
- Require explicit authorization for credential changes.
- Invalidate cached values immediately after rotation or revocation.
- Re-resolve credentials for every new execution.
- Allow users to request termination of active processes using revoked credentials.

## 12. Caching and provider failures

Only per-execution in-memory caching is permitted. Persistent credential caches are prohibited.

A credential is resolved once for its authorized execution lifetime and reused only within that execution.

Provider failures:

- Missing credential: actionable error.
- Provider unavailable: safe provider error.
- Invalid credential: authentication failure.
- Expired credential: block execution.
- Authorization denied: block execution.
- Corrupted provider data: reject the credential.

Bounded retries may handle transient provider failures, but cannot change credential identity, scope, or authorization. No insecure fallback is permitted.

## 13. Audit trail

A separate local audit subsystem records security-relevant events:

- Credential creation, update, rotation, revocation, and deletion.
- Resolution requests and outcomes.
- Authorization grants and denials.
- Expiration detection.
- Redaction events.
- Security violations.

Events include safe identifiers, project, task, role, harness, provider, outcome, and UTC timestamp where relevant.

Credential values, authentication headers, and unrestricted process environments must never enter audit records.

The audit subsystem uses append-only records, restricted filesystem permissions, atomic writes, hash chaining, and integrity verification. It must report detected tampering rather than claiming absolute immutability.

Global events are stored in the global Frankenstein data directory. Project-specific audit events may be stored in project metadata when they genuinely concern project-level authorization or usage.

Audit retention must be configurable.

## 14. Integration boundaries

The credential subsystem is responsible for:

- Reference parsing and validation.
- Provider selection and retrieval.
- Scope resolution.
- Authorization.
- Expiration checks.
- Secure delivery.
- In-memory lifecycle.
- Redaction registration.
- Audit events.

Harness adapters are responsible for declaring and enforcing safe delivery requirements.

The Context Engine must not receive resolved credential values as ordinary context. Tools should perform authenticated operations without returning literal credentials to agents.

## 15. Required validation

Implementation must include tests for:

- Provider retrieval and provider errors.
- Reference validation.
- Scope isolation and precedence.
- Explicit inheritance and override rules.
- Default-deny authorization.
- Agent privilege-escalation attempts.
- Harness credential allowlists.
- Process environment isolation.
- Secret redaction, including split output chunks.
- Persistent-storage and audit leakage prevention.
- Expiration, rotation, and revocation.
- Cache invalidation.
- Concurrent access and lifecycle operations.
- Provider failure and bounded retry behavior.
- Cross-platform OS credential-store adapters.

Security tests must verify that secret values never appear in persisted artifacts, logs, exceptions, or agent-visible output.

## 16. Implementation boundary

This subsystem belongs to Phase 3. Task-level credential grants and task-specific permission snapshots must integrate with the later Phase 5 task lifecycle and orchestration model.

Phase 3 should provide the provider, reference, resolution, authorization, delivery, and audit foundations without prematurely implementing the complete orchestration permission lifecycle.
## 17. Finalized technical decisions

The following implementation decisions were explicitly reviewed and approved.

### 17.1 Versioned credential references

Use a strict versioned reference schema with:

- Stable logical credential ID.
- Explicit scope.
- Explicit provider.
- Provider-specific key or identifier.
- Optional credential type and non-secret metadata.
- Strict rejection of unknown fields and malformed references.

The schema version is mandatory. Secret values are never valid reference fields.

### 17.2 Cross-platform providers

- Windows Credential Manager.
- macOS Keychain.
- Linux Secret Service when available.
- Environment provider for headless Linux and CI.

An unavailable OS credential service produces a clear error. No plaintext fallback is permitted.

### 17.3 Environment provider

- Read exactly the environment variable named by the reference.
- Do not automatically discover or load `.env` files.
- Do not perform shell expansion or interpolation.
- Reject missing and empty values.
- Never inherit the complete Frankenstein environment into a harness.

### 17.4 Temporary credential delivery

Prefer stdin or IPC, then explicitly allowlisted environment variables. Temporary files are permitted only when required by an integration.

Temporary files must:

- Be created exclusively with unpredictable names.
- Use restrictive permissions or user-restricted Windows ACLs.
- Reside outside project directories and repositories.
- Be deleted immediately after execution.
- Trigger a security event and cleanup retry if deletion fails.

If secure creation or cleanup cannot be established, reject the delivery method.

### 17.5 Streaming-aware redaction

The centralized Secret Protection Layer must:

- Match exact resolved values.
- Detect common encoded forms where practical.
- Filter sensitive structured fields.
- Handle secrets split across output chunks.
- Handle UTF-8 boundaries correctly.
- Use bounded buffering.
- Isolate redaction state between executions.
- Prevent raw-output bypasses.

Sanitization failure blocks persistence and external forwarding.

### 17.6 Audit integrity

Use canonical JSON records with versioned SHA-256 hash chaining.

Each event includes:

- Schema version.
- Sequence number.
- UTC timestamp.
- Event type and safe metadata.
- Previous event hash.
- Current event hash.

Use atomic writes, restricted permissions, and integrity verification. Report tampering or corruption explicitly. Hash chaining detects modification, deletion, and reordering within a chain but does not prevent an attacker with sufficient filesystem access from rewriting the entire chain.

### 17.7 Credential validation

Expose three distinct validation levels:

1. Reference validation: structure and provider configuration.
2. Credential availability: provider can retrieve a non-empty value.
3. Authentication testing: optional provider-specific external test.

Authentication testing requires explicit authorization. Availability must never be reported as proof of successful authentication.

### 17.8 Active-process revocation

Support three enforcement levels:

- Immediate: block new resolutions and invalidate managed caches.
- Terminate: explicitly authorized termination of affected processes.
- Cooperative: notify integrations supporting reload or session invalidation.

Frankenstein must not claim it can erase credential copies already read into process memory. Complete credential invalidation ultimately requires revocation at the external provider.

### 17.9 Caching and provider failures

- Permit in-memory caching only within one authorized execution.
- Prohibit persistent credential caches.
- Re-resolve for every new execution.
- Invalidate managed cached values after rotation or revocation.
- Permit bounded retries for transient provider failures.
- Never change credential identity, scope, or authorization during retries.
- Never silently fall back to another provider or plaintext storage.


### 17.7 Supervised harness execution boundary

The execution request may carry a prepared credential delivery bound to one execution ID and harness ID. Adapters must reject identity mismatches before launching a process.

The current supervised Codex, Hermes, and Oh My Pi adapters:

- Build child environments from a narrow operating-system baseline rather than inheriting the full parent environment.
- Reject all prepared managed-credential deliveries at the Codex, Hermes, and Oh My Pi adapter boundaries until a delivery channel with demonstrated model-context isolation exists. The adapter closes the supplied lease and refuses to launch the harness.
- Do not treat environment allowlisting, process-environment control, or outer-process output redaction as proof that a harness cannot read a secret and forward it into model context.
- Retain supervised output capture and redaction infrastructure as defense in depth, not as a substitute for model isolation.
- Keep the existing file-backed Codex output path for executions without managed credentials so process reattachment remains available.

Managed credential delivery is intentionally disabled in these adapters. The preparation and lease foundations remain available to a future verified integration, but caller-supplied capability declarations cannot override the adapter's fail-closed policy. Real-harness behavior, a demonstrably isolated broker channel, process-crash termination, and platform-specific environment handling still require verification. M28.31 adds persistence-boundary regression tests for the shared one-shot process-adapter sink and Codex JSONL sink, including split-chunk secrets and partial-capture failure. Those tests validate the tested sinks but do not establish end-to-end security for live managed-credential operations.

### 17.7.1 Output-sink regression coverage

The Codex JSONL event sink and shared one-shot process-adapter output sink
must be tested at the persistence boundary, not only through unit tests of
the redactor. Tests feed managed secrets across arbitrary read-chunk
boundaries and assert that persisted bytes contain only redacted output.
Injected stream failures after partial capture must discard the entire
output file, close the stream, and abort the redactor. These tests do not
enable managed credential delivery; they validate the sinks that a future
trusted delivery path would depend on.

### 17.8 Brokered authenticated operations — proposed boundary

Raw managed credentials must not be delivered to a model-driven harness, including
through environment variables, stdin, IPC, files, or another channel that the
harness can expose to its model or shell tools.

The next integration direction is a broker for narrowly defined authenticated
operations. This is a proposed architecture boundary, not an implemented or
verified capability.

A brokered operation must satisfy all of the following:

- The model may select only a statically registered operation identifier and
  provide structured arguments validated against that operation's schema.
- The operation handler is trusted code running outside the model-controlled
  harness process. It receives the credential internally and never returns the
  credential, authentication headers, provider objects, or unrestricted process
  state to the caller.
- The handler performs one bounded operation. It must not accept arbitrary
  shell commands, executable paths, scripts, dynamic module names, unrestricted
  URLs, or model-supplied handler code.
- Credential authorization is evaluated for the specific operation, execution,
  project, task, requester, and credential reference. Missing policy layers,
  invalid arguments, expired credentials, and ambiguous identity fail closed.
- The broker resolves the credential only after authorization, uses it only
  within the trusted handler, and releases execution-scoped values promptly.
  It does not create a credential lease for the general-purpose harness.
- Results are constrained by an operation-specific output schema, size limits,
  and safe error mapping. The broker must not return raw provider responses
  without validation or allow secret-bearing fields to reach model context.
- Audit events record safe operation identifiers, execution identity, credential
  reference identity, outcome, and timestamps. They never record secret values,
  authentication headers, or unrestricted arguments that may contain secrets.
- Revocation and expiration are checked before each operation. Long-running
  handlers require an explicit cancellation and revocation strategy.
- Operation registration is controlled by trusted application configuration.
  A harness or model cannot register, replace, or widen an operation's
  permissions.

The broker is not a generic credential proxy and must not expose a reusable
authenticated HTTP client, arbitrary request forwarding, or a general-purpose
"run with this secret" interface. Each supported operation needs a concrete
handler, argument schema, output schema, authorization policy, timeout, and
security tests.

Implementation should begin with one narrowly scoped operation whose handler
and result contract can be independently reviewed. Until such an operation is
implemented and tested end to end, managed credential delivery to Codex,
Hermes, and Oh My Pi remains disabled. Environment allowlisting, process
isolation, and outer output redaction do not satisfy this boundary.

## 18. Implementation acceptance criteria

The implementation is not complete until all of the following are demonstrated:

1. References are strictly validated and versioned.
2. Environment and available OS providers retrieve credentials without persisting values.
3. Scope isolation and explicit precedence are enforced.
4. Unauthorized and cross-project access is rejected.
5. Agents cannot grant themselves permissions.
6. Harnesses receive only explicitly authorized credentials through supported secure channels.
7. Unrelated environment variables and credentials are not inherited.
8. Temporary credential files meet permission, location, and cleanup requirements.
9. Redaction handles exact values, structured fields, and chunk boundaries.
10. Secret values cannot enter persistent project data, task snapshots, resource history, logs, audit events, or agent-visible output.
11. Expiration, rotation, revocation, and cache invalidation behave as specified.
12. Provider failures and retries fail closed.
13. Audit hash chains detect corrupted, modified, deleted, or reordered records.
14. Concurrent credential operations preserve isolation and consistency.
15. Tests cover supported operating systems and explicitly report unavailable platform capabilities.
16. Harness integrations reject unsupported or unsafe credential delivery methods.

Security tests must inspect persisted artifacts and captured output for actual secret values, not merely verify that expected redaction functions were called.

## 19. Phase boundary and implementation order

This specification defines Phase 3 credential infrastructure.

Implementation order:

1. Credential reference schema and validation.
2. Provider interface and environment provider.
3. OS credential-store adapters.
4. Scope resolution and authorization.
5. Secure runtime delivery and harness contract.
6. Central redaction and safe logging.
7. Credential CLI and lifecycle management.
8. Audit trail and integrity verification.
9. Integration tests and security hardening.

Task-level permission snapshots and orchestration lifecycle integration remain Phase 5 responsibilities. Phase 3 must provide the foundations without prematurely implementing the complete orchestration permission lifecycle.

## Implementation Status

The repository now contains substantial credential-management infrastructure:
scoped credential references and values, environment and OS credential-store
providers, layered authorization, expiry checks, lease invalidation,
lifecycle operations, redacted operation status, append-only audit events,
hash-chain integrity, archival/indexing, and crash-recovery transaction
handling. The approved security architecture in this specification remains
authoritative.

This implementation does not mean credentials are enabled for general
harness execution. The Windows inference pipe, optional supervisor lifecycle
hook, and credential-leased local-model gateway core are now implemented, but
the installed Hermes/OMP worker composition does not yet configure the handler
factory. Automatic local-model delivery remains disabled pending the
HTTP-to-pipe harness adapter, private configuration overlays, actual protocol
capture, target-Windows native acceptance, and real inference verification.

### Established foundations

- Credential reference schemas and strict identifier/value handling.
- Scoped references and authorization across user, project, task, and
  session layers, with persistent user-global/project storage boundaries.
- Environment and OS credential-store provider support.
- Authorization-before-provider-lookup, expiry enforcement, and lease
  invalidation.
- Lifecycle manager operations for initialize, revoke, rotate, restore,
  and deletion of provider/reference state.
- Append-only audit events with redaction, hash-chain integrity checks,
  archive indexing, retention configuration, and transaction recovery.
- Tests for denial, corruption, concurrency, crash recovery, archival
  integrity, and secret-value exclusion from audit records.

These foundations do not establish that every provider, authorization layer, delivery mechanism, lifecycle operation, or output-sink protection is complete.

### Remaining implementation and verification

The following requirements remain in scope unless supported by implementation and test evidence:

- Complete platform-specific provider compatibility verification and
  deployment configuration beyond the tested operating-system paths.
- Finish any remaining user-facing credential management/validation
  operations and operational recovery tooling.
- Complete dispatch-time task permission snapshots and revalidation against
  the final selected project, role, model, and harness.
- Implement and verify harness-specific secure credential delivery.
- Verify per-execution credential allowlists and process environment isolation.
- Complete centralized secret redaction across all supported structured, textual, and streaming output paths.
- Extend UTF-8 boundary, bounded-buffer, and chunk-boundary verification to every production sink.
- Verify that secrets are redacted before persistence, logging, or forwarding in live brokered operations.
- Continue long-running, multi-process, filesystem-failure, and
  deployment-scale audit/archive stress verification.
- Verify revocation behavior for active executions.
- Complete real output-sink leakage tests once actual harness execution and output pipelines are available.

### Dependencies

Some requirements depend on later implementation phases:

- Task-level authorization and permission snapshots integrate with the Orchestration Engine.
- Harness-specific credential delivery integrates with Phase 6.
- Real output-sink leakage tests require actual execution and output pipelines.
- End-to-end revocation and lifecycle tests require integrated execution processes.

These dependencies do not relax the security requirements or permit insecure interim behavior.

### Security invariants

The following rules apply throughout implementation:

- Literal secrets must never enter project configuration, resource packages, task state, model context, or ordinary logs.
- Credential references are not credentials and must not bypass authorization.
- Access is explicitly scoped and authorized.
- Missing, invalid, or ambiguous authorization fails closed.
- Agents cannot approve their own permission escalation.
- Only explicitly authorized credentials may be delivered to an execution.
- Secret redaction occurs before data is persisted or forwarded.
- Audit records must not contain secret values.
- Credential revocation and expiration must be handled according to the approved lifecycle contract.
- No fallback may silently weaken credential isolation or authorization.

### Status policy

A documented requirement is not automatically an implemented or verified capability.

Mark individual capabilities complete only when their implementation and relevant tests provide evidence. Unit tests alone do not establish end-to-end security across real harness pipelines.

Phase 3 remains in progress until its applicable credential-management foundations and lifecycle requirements are satisfied. Cross-system verification remains tracked against its later-phase dependencies.

### Narrow brokered operation progress (2026-12-24)

A fixed GitHub repository metadata operation now has an explicit project-bound deployment builder and an opt-in installed Windows supervisor callback. The builder requires a project-scoped logical credential reference, an exact project authorization rule for the fixed operation, an explicit provider instance, all four authorization layers, execution leases, project-owned lifecycle storage, and project-owned append-only audit storage. The installed callback selects only from the immutable project allowlist using persisted task/attempt identity. This does not complete general harness credential delivery, output-sink leakage verification, revocation during live native execution, or the remaining Phase 3 requirements. Native AppContainer MCP operation remains unverified; default credential delivery remains disabled.


### Local-model inference gateway progress (2026-12-28)

The existing `local-model-api-key` reference remains the single stored
user-global credential. The local-model CLI now manages it through the
persistent lifecycle manager: initial registration, rotation, restore, status,
and revocation are authorized and audited. Revocation marks the lifecycle
record before provider-entry deletion; execution-bound leases check the
persistent lifecycle revision on each retrieval, so a revocation in another
process prevents subsequent key retrieval.

The supervisor-side gateway factory resolves this reference through all four
authorization layers and creates one execution-bound lease. The handler holds
the resolved value only in trusted supervisor memory and adds it to requests
for the fixed loopback model endpoint. It never places the upstream key in a
harness environment, pipe frame, task record, or audit event. The initial
route allowlist is limited to `POST /v1/chat/completions` and `GET /v1/models`,
with bounded request bodies, concurrent streams, response chunks, timeouts,
and cancellation.

This is gateway-core implementation, not an enabled delivery path. The
factory is not wired into the installed Hermes/OMP worker composition; the
HTTP-to-pipe bridge and private harness configuration overlays are not yet
implemented. Target-Windows AppContainer loopback/isolation acceptance and
real Hermes/OMP inference remain required. See
`docs/architecture/EXECUTION_SCOPED_INFERENCE_GATEWAY.md` and
`docs/operations/LOCAL_MODEL_CREDENTIAL.md`.

Hindsight retains its existing child-only environment delivery. Rotation or
revocation affects future Hindsight starts but cannot erase a key already
present in a running Hindsight process; stop that service to discard its
launch-time copy.
