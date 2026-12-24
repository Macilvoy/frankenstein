# Control Plane and User Interfaces

**Status:** Shared application/runtime foundations, transport-neutral Control API, PostgreSQL-backed operation/event persistence, authenticated Windows process identity and explicit command policy, durable operation inspection/reconnect/cancellation/reconciliation, standalone CLI, authenticated loopback HTTP transport, and initial local dashboard are implemented; consolidated regression verification remains pending; broader dashboard workflows and production hardening remain outstanding
**Scope:** Cross-phase platform capability

## 1. Purpose

The Control Plane provides a consistent way to interact with Frankenstein and its application services.

The standalone CLI remains the primary operator interface. An explicitly started HTTP transport and local dashboard are also being delivered as optional interfaces. They reuse the same Control API and remain off unless the operator starts the listener. The CLI remains fully usable without a browser, web server, or network listener.

## 2. Architectural principles

1. CLI-first operation: the CLI is the only interface in the current delivery scope.
2. Deferred web interface: no dashboard, HTTP server, or network listener is an acceptance criterion for this milestone.
3. Shared application services: interfaces must not duplicate business logic.
4. Single source of truth: application state must have one authoritative owner.
5. Execution independence: closing an interface must not implicitly terminate background work.
6. Shared semantics: future interfaces must reuse the same Control API contracts and application services.
7. Local-first security: local operation and loopback binding are the defaults.
8. Explicit authorization: sensitive operations must respect policy and approval requirements.
9. Observable behavior: operations must expose meaningful results, state transitions, and errors.
10. Headless compatibility: automation and server environments must not require a graphical interface.

## 3. Logical architecture

    User
      |
      v
     CLI
      |
      v
 Shared Control API
                |
                v
        Application Services
                |
       +--------+---------+
       |        |         |
       v        v         v
    Orches-  Environment Context
    tration    Manager    Engine
     Engine
       |
       v
    Execution and managed resources

The diagram represents logical responsibilities, not a requirement that every component run in a separate process.

The CLI, authenticated loopback HTTP transport, and initial local dashboard are clients of the same Control API. The HTTP listener binds only to 127.0.0.1, requires an operator-provided bearer token, and is started explicitly. Application services own business logic and state transitions.

## 4. Control API responsibilities

The Control API provides a stable boundary between user interfaces and application services.

It is responsible for:

- Accepting and validating commands.
- Enforcing authentication and authorization.
- Dispatching operations to application services.
- Returning structured results and errors.
- Exposing authoritative task and service state.
- Publishing state-change events.
- Supporting long-running operations.
- Providing consistent operation semantics across interfaces.

It must not independently implement orchestration, context assembly, dependency management, or harness execution logic.

## 5. Capability groups

### 5.1 Tasks

- Create tasks.
- Submit instructions and follow-ups.
- Inspect task state and history.
- Pause and resume tasks.
- Cancel tasks.
- Retry failed operations.
- Inspect plans, results, and artifacts.
- Approve or reject pending actions.

### 5.2 Projects

- List and inspect projects.
- Register and select projects.
- Manage project checkout locations.
- Inspect project configuration and resources.
- Validate project state.

### 5.3 Models and harnesses

- Discover available models and harnesses.
- Inspect capabilities and compatibility.
- Configure routing preferences.
- Inspect availability and health.
- Enable or disable integrations subject to policy.

### 5.4 Environment and services

- Inspect dependencies.
- Check compatibility.
- Install approved dependencies.
- Inspect service state.
- Start and stop managed services.
- Inspect health and readiness.
- View diagnostics and recovery results.

### 5.5 Context, memory, and knowledge

- Inspect context sources.
- Inspect assembled context and provenance where authorized.
- Manage permitted memory and knowledge integrations.
- Inspect retrieval and optimization metrics.
- Respect project, checkout, and data-classification boundaries.

### 5.6 Operations and observability

- Inspect logs and lifecycle events.
- Inspect resource usage and token consumption.
- Inspect execution latency and costs.
- Inspect validation and quality results.
- Export permitted reports and artifacts.

## 6. Command and operation lifecycle

Long-running operations must not depend on the lifetime of an HTTP request, CLI process, or browser session.

An operation should have:

- A stable operation identifier.
- An operation type.
- Submission timestamp.
- Current state.
- Progress information when available.
- Result or failure details.
- Authorization and approval state.
- Associated task or project identifiers where applicable.

The application service responsible for the operation owns its lifecycle.

Interfaces may disconnect and reconnect without losing the operation or its authoritative state.

## 7. Background execution

Background execution is an application capability, not a dashboard feature.

The lifecycle must distinguish:

- Interface lifecycle.
- Control API lifecycle.
- Application service lifecycle.
- Task and operation lifecycle.
- Managed service lifecycle.

Closing a terminal or browser must not implicitly cancel a task.

Frankenstein should support persistent execution through an appropriate background process or service architecture.

The application must define explicit behavior for shutdown, restart, interruption, recovery, and incomplete operations.

## 8. State ownership and persistence

Every authoritative state category must have a defined owner.

Examples include:

- Task lifecycle: Orchestration Engine.
- Context assembly and provenance: Context Engine.
- Dependency and service lifecycle: Environment Manager.
- Project registration and checkout locations: Project Management.
- Credential authorization and audit: Credential Management.
- User interface preferences: interface configuration.
- Cross-subsystem command and event contracts: Control Plane.

The Control API exposes state; it does not create competing copies of subsystem state.

Persisted state must support safe restart and recovery where required by the operation's lifecycle.

Derived dashboard views and CLI displays are not authoritative state.

## 9. Events and live updates

The Control API should provide a consistent event model for:

- Task state transitions.
- Progress updates.
- Approval requests and decisions.
- Service lifecycle changes.
- Dependency installation.
- Health transitions.
- Execution results.
- Errors and recovery actions.

Events should contain stable identifiers, timestamps, event types, and relevant references.

Event delivery must tolerate temporary client disconnection.

Clients should be able to reconnect and retrieve current state rather than relying on uninterrupted event delivery.

The architecture should avoid requiring a specific transport protocol until implementation requirements are established.

## 10. CLI architecture

The CLI is a complete standalone interface, not merely a dashboard launcher or debugging utility.

It must support:

- Interactive commands.
- Non-interactive operation.
- Automation and scripting.
- Headless environments.
- Structured output where appropriate.
- Clear errors and actionable diagnostics.
- Authentication and authorization.
- Long-running operation inspection.
- Reconnection to existing background execution.

The CLI uses shared application services and the transport-neutral Control API. Any future dashboard or remote client must reuse these same contracts and operation semantics; no second lifecycle path is permitted.

## 11. Dashboard architecture

The web dashboard is optional and provides a complete graphical interface.

It should support:

- Task creation and interaction.
- Follow-up instructions.
- Approvals and action rejection.
- Task lifecycle controls.
- Project management.
- Model and harness configuration.
- Integration management.
- Dependency installation and service control.
- Context, memory, and knowledge inspection.
- Logs, metrics, usage, and results.

The dashboard must not become a second orchestration engine or independent source of truth.

Its absence must not reduce the essential capabilities available through the CLI.

## 12. Security

The current CLI deployment does not start a network listener. Future network interfaces, if approved, must bind local services to loopback by default and require explicit authentication.
- Enforce authorization at the application service boundary.
- Protect session credentials and tokens.
- Apply request validation and input limits.
- Protect against cross-origin and cross-site request attacks.
- Redact sensitive data from logs and event streams.
- Prevent unauthorized project and task access.

Remote access must require explicit configuration and an appropriate secure transport and authentication model.

A local dashboard must not be treated as automatically trusted merely because it runs on the same machine.

## 13. Failure handling

The Control Plane must distinguish:

- Invalid requests.
- Unauthorized operations.
- Unavailable application services.
- Failed operations.
- Interrupted connections.
- Stale client state.
- Partial operation results.
- Recovery-required states.

Errors must be structured and actionable.

A client connection failure must not be reported as task execution failure unless the underlying operation actually failed.

Interfaces should be able to recover by querying authoritative state.

## 14. Observability

The Control Plane should expose:

- Request and operation latency.
- Operation success and failure rates.
- Client connection and reconnection behavior.
- Event delivery and recovery metrics.
- Authorization failures.
- Background operation counts.
- Interface availability.

Observability must not expose secrets or unauthorized project data.

## 15. Implementation sequence

1. Define application service boundaries and state ownership.
2. Define shared command, result, error, and event contracts.
3. Establish persistent operation and task lifecycle requirements.
4. Implement the Control API over application services.
5. Implement standalone CLI access.
6. Implement background execution independent of interface processes.
7. Add authentication, authorization, and security controls.
8. Implement dashboard access using the shared API.
9. Add event delivery, reconnection, and observability.
10. Validate operational parity between CLI and dashboard.

## 16. Acceptance criteria

- Frankenstein can be installed, started, and operated through the CLI alone.
- The dashboard is not required for any essential operation.
- Both interfaces use shared application services.
- Both interfaces expose the same essential capabilities.
- There is one authoritative owner for each state category.
- Background operations survive interface disconnection.
- Long-running operations can be inspected after reconnection.
- Task and service lifecycle controls work independently of the dashboard.
- Authentication and authorization are enforced.
- Local operation is secure by default.
- Remote dashboard access requires explicit secure configuration.
- Interface failures do not silently corrupt or terminate application state.


## 17. Initial transport-neutral Control API foundation

The initial implementation defines immutable command, result, error, event, and
long-running-operation contracts. Payloads are restricted to finite JSON values
and recursively frozen. The in-process dispatcher exposes environment
inspection/planning, service inspection/list/start/stop/recovery, and explicit
integration installation through ApplicationRuntime. It validates exact
payload fields and returns stable sanitized errors.

Mutating commands require an injected authorization callback and fail closed
when no policy is configured. This is an application boundary, not an HTTP
server: no network listener, session system, persistence layer, or event broker
is implied. Transport selection remains deferred until the operation and
security contracts are established.


### 17.1. Dispatch semantics and data minimization

A command result must reflect the outcome of the underlying application operation,
not merely successful dispatch. Failed service operations and partial integration
installation results therefore produce a failed ControlResult while retaining
safe structured outcome metadata. Raw adapter diagnostics and local runtime paths
are withheld from Control API responses; detailed local diagnostics remain
available through the trusted operator surface. Mutating commands remain denied
unless an authorization policy is explicitly injected.


### 17.2. Durable operation and event lifecycle

Migration 013 adds PostgreSQL-backed control operation snapshots and per-operation event streams. The store allocates monotonically increasing event sequences while holding the parent operation row lock. Operation creation, state transitions, and their corresponding lifecycle events commit in the same transaction. State transitions are constrained (queued to running/cancelled; running to running/succeeded/failed/cancelled), terminal states are immutable, and optional expected-version checks reject stale writers. Event replay uses an exclusive sequence cursor and bounded pages. The store is non-owning: the application remains responsible for applying migrations and supplying the authorized database runtime.


### 17.3. Authorized operation recovery queries

The in-process Control API can be composed with a PostgresControlStore to expose `operations.get`, `operations.events`, and `operations.reconnect`. All require the injected command authorizer; no implicit actor trust or unauthenticated operation lookup is provided. `operations.cancel` can atomically cancel a queued operation under the shared per-operation lock; it refuses running operations because the generic Control layer cannot safely interrupt their domain owner. Event reads accept an exclusive sequence cursor and a bounded page size (1–1000), allowing a reconnecting client to fetch the current operation snapshot and replay only events after its last acknowledged sequence. The combined reconnect command reads the operation snapshot and event page in one read-only repeatable-read transaction, then returns the snapshot, bounded event page, next exclusive cursor, and an exact `has_more` hint determined by a one-event lookahead. This prevents a concurrent state transition from producing a snapshot that is newer than the events returned alongside it. The store also rejects a cursor ahead of the operation's latest durable event sequence instead of silently returning an empty page that could strand the client beyond future events. If no durable store is configured, these commands fail safely rather than silently returning empty state.


### 17.4. Lifecycle invariants and validation

The durable store validates operation/event identifiers and JSON event payloads before opening a database connection. Event sequence pagination is exclusive (`sequence > after_sequence`) and bounded. Repeated running-state updates emit `operation.progress` events and increment the operation version. Progress is preserved unless explicitly updated; successful completion sets it to 100%. Error metadata is valid only on failed operations.


### 17.5. Public operation version

Every operation snapshot exposes its persisted monotonically increasing `version`. Clients use this value as `expected_version` on subsequent transitions to detect stale state. The version is returned by both initial operation reads and post-transition snapshots; it is not a server-only concurrency field.


### 17.6. Tracked mutation execution

`ControlApi.dispatch_tracked(command, operation_id=...)` provides an explicit synchronous execution path for authorized mutating commands. It acquires the same non-blocking per-operation PostgreSQL session lock used by recovery, records queued and running states before invoking the existing application handler, then atomically records the terminal result and event. The lock is held across the external handler so another worker cannot reconcile a still-active command or dispatch the same operation ID concurrently. The store commits immediately after acquiring the session-level advisory lock and again after releasing it, so no database transaction remains open while the external handler or resolver runs; process/connection loss releases the lock while leaving the durable running snapshot available for later recovery. The caller supplies an operation identifier as a duplicate-execution guard. A reused identifier is rejected and must be inspected through `operations.get`; it never triggers a second side effect. The ordinary `dispatch` path remains available and does not implicitly persist operations.

This is durable outcome tracking, not a background job queue. If the process exits after the running transition and before terminal persistence, the operation remains running and is intentionally not replayed automatically. Recovery policy for interrupted external side effects must be explicit and domain-specific; the generic Control API will not blindly retry them.


### 17.7. Operation discovery

Authorized clients can use `operations.list` to inspect the most recently submitted durable operations, optionally filtered by lifecycle state. The result limit is bounded to 1–1000 and ordering is deterministic by submission time and operation ID. This makes queued/running operations discoverable after a client reconnects; it does not imply automatic recovery or retry.

### 17.9. Evidence-gated interrupted-operation reconciliation

`ControlOperationReconciler` is an opt-in dependency for `ControlApi.operations.reconcile`. It accepts only running operations and delegates outcome inspection to an injected domain-authoritative resolver. The resolver must return a conclusive succeeded/failed observation and a non-empty evidence reference. The reconciler first acquires the same non-blocking PostgreSQL session advisory lock keyed by schema and operation ID held by tracked dispatch, serializing active execution, observation, and terminal commit across worker processes without holding a database transaction open during external inspection; the store commits the lock-acquisition SELECT before yielding control and commits again after the unlock SELECT. If the original process dies, PostgreSQL releases its session lock and the still-running operation becomes eligible for explicit reconciliation. It then performs a version-checked terminal transition and stores the evidence reference and observation time in the same lifecycle event. If the resolver cannot determine the outcome, it raises and the operation remains running. It never re-executes the original command, starts a replacement process, or retries a side effect. The reconciler must be composed with the same `PostgresControlStore` instance used by the API.


Operation progress is monotonic: updates while running must include an explicit percentage and may not move backwards. Completion sets progress to 100%.


### 17.8. Authenticated command identity binding

`AuthenticatedControlAuthorizer` adapts the existing trusted `AuthenticatedPrincipalProvider` contract to the Control API authorizer callback. It verifies that the principal is current and unexpired, binds `ControlCommand.actor` to the provider-asserted subject, rejects sensitive authorization payload keys, and delegates command-level permission to an injected policy callback. It fails closed on provider or policy errors. The provider and policy remain explicit composition dependencies; this adapter does not create an identity provider or infer permissions.


### 17.10. Typed operation resolver registry

`ControlOperationResolverRegistry` dispatches reconciliation only to a resolver registered for the operation's exact `operation_type`. Registration rejects duplicate or malformed operation types and non-callable handlers. Missing types remain unresolved; there is no fallback resolver or generic inference. Each handler must return a `ControlOperationResolution` and the registry validates that contract before the reconciler can persist a terminal state. The registry is an explicit composition primitive. Concrete managed-service and integration-install resolvers are described in sections 17.11 and 17.12; `create_environment_operation_resolver_registry(environment_manager)` wires those exact operation types for an explicitly composed Environment Manager. No resolver is enabled implicitly, and unsupported or unobservable outcomes remain unresolved.

### 17.11. Sanitized request context and managed-service outcome resolution

Migration 014 adds a JSON-object `request_context` to durable operation snapshots. `dispatch_tracked` atomically creates the running snapshot together with both queued and running lifecycle events in one database transaction before invoking any external handler. This closes the crash window between a committed queued row and the running transition: a crash before commit leaves no operation record and no side effect has started; after commit, the operation is running and eligible for explicit recovery if the process disappears. `dispatch_tracked` stores only operation-specific stable selectors: a managed-service identifier for service lifecycle commands, or the exact selected integration identifiers for integration installation. If the caller omits selectors, the current default-install catalog is resolved and snapshotted before dispatch; the durable operation never depends on a later registry default changing. It deliberately excludes arbitrary command payloads, wheelhouse/local paths, credentials, and execution options that are not needed to identify the resulting resource state. Service and integration selectors are constrained to identifier syntax before persistence, preventing path-like values from entering the durable context. The contract freezes and validates this context as finite JSON; the store persists and returns it with operation snapshots.

`ManagedServiceOutcomeResolver` now resolves `services.start` and `services.recover` only from a fresh healthy `ServiceManager.health_check` observation, and `services.stop` only from a fresh `ServiceManager.inspect` observation. A known non-target state is recorded as failed; transitional, unknown, mismatched, missing-selector, or unavailable observations remain unresolved. The resolver never invokes start/stop/recover, never kills a process, and never infers success from the original command result. Compose it through `ControlOperationResolverRegistry` for the three exact service operation types. Integration-install resolution is now implemented through fresh per-integration inspections; integrations whose installer cannot report a definitive installed state remain unresolved.

### 17.12. Integration installation outcome resolution

`ManagedIntegrationInstallOutcomeResolver` uses `EnvironmentManager.inspect_integration` for every selected integration. For newly tracked operations it uses the exact persisted allowlisted identifiers, including the default-install set captured before dispatch. Legacy snapshots whose selector is `null` retain the registry-derived behavior. It succeeds only when every selected integration reports `installed is True`, fails when any reports `installed is False`, and remains unresolved if any status is `None`, the selector set is empty, an observation fails, or an identity mismatches. The evidence reference is a SHA-256 digest of the exact ordered selector/status observations; the terminal result contains only integration identifiers and confirmed booleans. This deliberately means integrations without an authoritative installation check (for example external tools whose catalog has no inspectable dependency contract) cannot be reconciled to success merely because an install command was launched.

The explicit `create_environment_operation_resolver_registry(environment_manager)` composition helper wires these service and integration resolvers to their exact operation types for one Environment Manager instance. The application still constructs the `ControlOperationReconciler` with its own durable store and supplies it to `ControlApi`; no implicit runtime startup or background recovery is introduced.

The local PostgreSQL credential boundary explicitly allowlists each Control store connection purpose (`control.operation.*`, `control.operations.list`, `control.event.append`, and `control.events.read`) in both the runtime operation allowlist and all four credential-policy layers. These permissions remain scoped to the existing local Frankenstein system requester, project, task, harness, and database profile; arbitrary SQL or broader credential access is not introduced.


Operation creation requires a caller snapshot at version 1 for both queued-only and atomic queued-to-running insertion; the latter persists version 2. This prevents callers from smuggling an arbitrary optimistic-concurrency version into a newly created row. The PostgreSQL acceptance suite also exercises the failure boundary in both directions: closing the lock-owning connection releases the session advisory lock, and a failed lifecycle-event insert rolls back its associated terminal snapshot update so the operation remains recoverable.


Both the combined reconnect read and standalone event replay now distinguish an unknown operation from an existing operation with no later events. They also reject cursors beyond the latest durable event sequence, preventing clients from silently moving beyond the stream. Standalone replay performs its existence, latest-sequence, and page reads in one read-only repeatable-read transaction.


Generic event append is restricted from writing the reserved lifecycle event types (`operation.queued`, `operation.running`, `operation.progress`, and terminal operation events). Those events can only be created by the transactional operation creation/transition methods, so the replay log cannot claim a state transition that the durable snapshot did not make.


If the command/resolver raises and advisory-lock cleanup also encounters a database error, the original command/resolver exception is preserved. Exiting the connection scope closes the lock-owning PostgreSQL session, which releases the session-level lock; cleanup errors do not replace the primary failure.


Tracked integration-install operations reject an explicitly empty selector list before creating a durable operation. An omitted selector still means the Environment Manager's default-install set; an empty list means no target integrations and is not a recoverable mutation.


Tracked dispatch authorizes the command before reading the Environment Manager's default integration catalog or validating/persisting domain selectors. Unauthorized requests therefore cannot trigger registry inspection or distinguish its availability through request-validation responses.


### M33.25 — Strict JSON payload normalization (implementation added; verification pending, 2026-12-24)

Control event and operation JSON normalization now rejects non-string object keys instead of allowing the JSON encoder to silently coerce them, and rejects naive datetimes instead of interpreting them in the host's local timezone. Aware datetimes are normalized to UTC. Added regression coverage for rejection before database access and deterministic UTC serialization. Tests remain unrun pending consolidated verification.


### M33.26 — Control contract timestamp and progress validation (implementation added; verification pending, 2026-12-24)

Control command/result/event/operation timestamps now use the same genuine-awareness predicate, including operation snapshots; a custom tzinfo object returning no offset is rejected; a custom tzinfo object that returns no offset is rejected. Operation progress rejects NaN and positive/negative infinity. Added contract regression coverage. Tests remain unrun.


### M33.27 — Immutable reconciliation evidence snapshots (implementation added; verification pending, 2026-12-24)

Reconciliation results now pass through the recursive Control operation JSON contract, rejecting non-string keys and non-finite values while freezing nested mappings and sequences. Observation timestamps require a genuine UTC offset. Added regression coverage for key rejection, mutation isolation, and invalid timezone offsets. Tests remain unrun.


### M33.28 — Store-level finite progress enforcement (implementation added; verification pending, 2026-12-24)

The PostgreSQL Control store now rejects NaN and infinite progress values before opening a database connection, matching the immutable ControlOperation contract. Added regression cases proving rejection occurs before persistence access. Tests remain unrun.


### M33.29 — Operation snapshot timestamp predicate alignment (implementation added; verification pending, 2026-12-24)

Corrected `ControlOperation.submitted_at` to use the shared genuine-timezone-awareness predicate. Source review found that the existing regression test covered a custom `tzinfo` whose `utcoffset()` returns `None`, but the operation contract still checked only whether `tzinfo` was present. This made the M33.26 contract test fail for operation snapshots despite command, result, and event contracts rejecting the same invalid timestamp. The implementation now aligns all four contracts. Tests remain unrun pending consolidated verification.


### M33.30 — Control operation result/state invariant (implementation added; verification pending, 2026-12-24)

The immutable `ControlOperation` contract now rejects non-empty result data for queued, running, failed, and cancelled operations; only succeeded operations may carry result data. This aligns the public snapshot contract with tracked-store transitions and reconciliation semantics, preventing contradictory persisted or externally constructed snapshots. Added regression coverage for each non-success state and empty-result compatibility. Tests remain unrun pending consolidated verification.


### M33.31 — Store boundary result-state validation (implementation added; verification pending, 2026-12-24)

Aligned PostgreSQL transition validation with the M33.30 snapshot contract. Failed operations can no longer accept non-empty result data that would later make snapshot reconstruction invalid; the store rejects the contradiction before opening a database connection. Added a regression asserting zero database commits and no operation creation. Tests remain unrun.


### M33.32 — Pre-connection result JSON validation (implementation added; verification pending, 2026-12-24)

The PostgreSQL transition path now recursively normalizes and serializes result data before opening a database connection. Non-string object keys and non-finite numbers are rejected at the store boundary without acquiring a connection or beginning a transaction. This matches the existing pre-connection validation of event metadata and progress values. Added regression cases for invalid keys, NaN, and infinity. Tests remain unrun.

### M33.33 — Returned event payload normalization (implementation added; verification pending, 2026-12-24)

Generic event append now creates one recursively normalized JSON snapshot and uses it for both PostgreSQL persistence and the returned immutable ControlEvent. This keeps timezone-aware datetimes consistently converted to UTC ISO-8601 strings in the caller-visible event, including nested mappings and sequences, rather than persisting a normalized payload and then failing while constructing a return value from the original datetime objects. Added regression coverage comparing the returned event payload with the exact JSON persisted. Tests remain unrun pending consolidated verification.

### M33.34 — Database-enforced operation result invariant (implementation added; verification pending, 2026-12-24)

Migration 015 adds a PostgreSQL CHECK constraint requiring every operation result to be a JSON object and requiring non-succeeded operations to retain an empty result object. This makes the result/state contract durable at the database boundary as well as in the immutable Python contract and transition method. Migration discovery and SQL-invariant regression coverage were added. Tests remain unrun pending consolidated verification.

### M33.35 — Generic filesystem path redaction (implementation added; verification pending, 2026-12-24)

Control result normalization now redacts every pathlib Path value, including paths nested in collections or exposed under fields not covered by the existing named-field redaction list. This closes a leak where an unrecognized path-bearing field could serialize a local filesystem location. Added regression coverage for top-level and nested Path objects. Tests remain unrun.

### M33.36 — Pre-connection request-context serialization (implementation added; verification pending, 2026-12-24)

Both queued-only and atomic queued-to-running operation creation now recursively normalize and serialize the immutable request-context snapshot before opening a database connection. This keeps malformed or non-serializable context failures outside database access, matching the existing pre-connection validation of operation results and appended event payloads. Added regression coverage for both creation paths using an integer beyond Python's JSON integer conversion limit and a tracking database that asserts no connection is opened. Tests remain unrun.

### M33.37 — Successful-operation completion invariant (implementation added; verification pending, 2026-12-24)

The immutable ControlOperation contract now requires every succeeded snapshot to have exactly 100 percent progress. Migration 016 adds the matching PostgreSQL CHECK constraint, explicitly rejecting NULL as well as partial progress for succeeded rows. This aligns snapshots, transition behavior (which sets success to 100%), and durable storage. Added contract and migration regression coverage. Tests remain unrun.

### M33.38 — Cross-platform pure-path redaction (implementation added; verification pending, 2026-12-24)

Control API serialization now redacts pathlib.PurePath values rather than only concrete pathlib.Path instances. This covers both concrete and pure POSIX/Windows path representations, including path values created for a non-host platform. Added regression coverage for Path, PurePosixPath, and PureWindowsPath. Tests remain unrun.

### M33.39 — Overflow-safe progress validation (implementation added; verification pending, 2026-12-24)

ControlOperation and PostgreSQL transition validation now check the progress range before applying floating-point finiteness checks, and apply `math.isfinite` only to float values. Arbitrarily large Python integers are mathematically finite but cannot be converted to float by `math.isfinite`; previously that edge case leaked an OverflowError instead of the contract's normal ValueError. Added oversized-integer regression coverage alongside NaN and infinity cases. Tests remain unrun.

### M33.40 — Immutable event append input snapshot (implementation added; verification pending, 2026-12-24)

`append_event` now recursively snapshots and normalizes caller payload data before opening a database connection, then passes only that detached snapshot into the transaction. This closes a mutation race in which a caller-owned mapping could change after pre-validation but before the store serialized it, potentially causing an invalid value to be encountered only after database access or persisting content different from the validated input. Added regression coverage that mutates the original mapping during connection acquisition and verifies the persisted/returned event retains the pre-connection snapshot. Tests remain unrun.

### M33.41 — Reconciliation success contract alignment (implementation added; verification pending, 2026-12-24)

Source review found that M33.37's requirement for succeeded ControlOperation snapshots to carry 100 percent progress also applied to the temporary snapshot used to validate reconciliation evidence. The reconciliation validator now supplies completed progress when constructing that validation snapshot, so conclusive success resolutions remain valid while retaining the shared recursive JSON and immutability checks. Added a focused regression test; tests remain unrun pending consolidated verification.

### M33.42 — Immutable lifecycle transition metadata snapshot (implementation added; verification pending, 2026-12-24)

Closed the remaining validation-to-persistence mutation window in transition_operation. Reconciliation/lifecycle event metadata is now recursively normalized and detached before database connection acquisition, and the exact snapshot validated at the boundary is merged into the persisted lifecycle event. This mirrors the immutable pre-connection snapshot already used by generic event append. Added a regression that mutates nested caller-owned metadata as the connection is acquired and verifies the persisted event retains the validated snapshot. Tests remain unrun pending consolidated verification.

### M33.43 — Execute the persisted default integration target snapshot (implementation added; verification pending, 2026-12-24)

Tracked integration installation now rebuilds its internal dispatch command with the exact validated selector list persisted in the operation request context. Previously, omitted selectors were snapshotted for recovery but the original command still passed None to the installer, allowing the Environment Manager to resolve a changed default catalog and execute a different target set. Updated the regression to mutate the default catalog after its first read and assert the installer receives the original snapshot with no second catalog lookup. Tests remain unrun pending consolidated verification.

### M33.44 — Fail closed when integration recovery lacks persisted selectors (implementation added; verification pending, 2026-12-24)

Integration outcome reconciliation no longer substitutes the current default-install catalog when a durable operation lacks its original selector snapshot. Missing or empty persisted targets now remain unresolved, preventing a recovery decision from inspecting integrations that may not have been part of the interrupted operation. The resolver no longer requires catalog access; target selection belongs to tracked submission, and recovery inspects only the persisted set. Updated regression coverage to assert missing selectors cause no integration inspection. Tests remain unrun pending consolidated verification.

### M33.45 — JSON-compatible tracked selector reconstruction (implementation added; verification pending, 2026-12-24)

Adjusted the reconstructed tracked-install command to use a JSON-compatible list when copying persisted selector values back into the immutable ControlCommand contract. The durable request-context snapshot is recursively frozen to tuples, while ControlCommand payload validation intentionally accepts JSON arrays as lists; converting back to a list preserves the exact selector values without violating the command contract. Existing tracked-default regression coverage exercises this reconstruction. Tests remain unrun pending consolidated verification.

### M33.46 — Revalidate persisted recovery selectors at the domain boundary (implementation added; verification pending, 2026-12-24)

Managed-service and integration outcome resolvers now independently enforce the same bounded identifier syntax used by tracked submission before calling subsystem inspection methods. This protects recovery from malformed or manually altered durable request-context values instead of relying solely on the original Control API validation path. Added regression coverage proving path-like persisted selectors are rejected without invoking service or integration inspection. Tests remain unrun pending consolidated verification.

### M33.47 — Single-pass immutable Control contract snapshots (implementation added; verification pending, 2026-12-24)

Replaced the previous validate-then-freeze traversal in Control contract mapping snapshots with one recursive operation that validates each value as it copies it into immutable mappings/tuples. This closes a time-of-check/time-of-use gap for nested custom Mapping implementations whose contents change between traversals. Non-string keys, non-finite floats, and non-JSON values are still rejected, while caller-owned nested structures remain detached. Added a regression mapping that changes its value on a second read and verified the contract boundary reads it only once. Tests remain unrun pending consolidated verification.

### M33.48 — Rehydrate immutable JSON arrays safely (implementation added; verification pending, 2026-12-24)

Extended the single-pass Control contract snapshotter to accept tuples as JSON arrays as well as lists. Control snapshots intentionally freeze arrays into tuples; durable store paths and recovery code can legitimately reconstruct a contract from an existing immutable snapshot. Rejecting those tuples made such round-trips fail despite the data already satisfying the JSON array contract. Added a reconstruction regression for an operation with frozen integration selectors. Tests remain unrun pending consolidated verification.

### M33.49 — Canonical UTC reconciliation evidence timestamps (implementation added; verification pending, 2026-12-24)

Reconciliation evidence observations now normalize valid timezone-aware timestamps to UTC at the resolution contract boundary. The persisted lifecycle event therefore uses a canonical timestamp representation regardless of the resolver's local offset, while naive or invalid-offset timestamps remain rejected. Added a non-UTC offset normalization regression. Tests remain unrun pending consolidated verification.

### M33.50 — Explicit queued-operation cancellation (implementation added; verification pending, 2026-12-24)

Added an authorized `operations.cancel` command and a store-level cancellation boundary for queued operations. Cancellation takes the same per-operation exclusive lock used by tracked execution and recovery, re-reads the operation under that lock, and persists the `cancelled` state with its lifecycle event and an operator-requested audit marker. Running operations are intentionally not marked cancelled: the generic Control store has no signal to interrupt the owning service safely, so such requests return an operation conflict and leave the operation running for its domain owner/reconciler. Added store and API regressions for successful queued cancellation, authorization denial, and fail-closed running cancellation. Tests remain unrun pending consolidated verification.


## Current implementation boundary (2026-12-24)

The current Control Plane milestone is intentionally CLI-first. The transport-neutral Control API, durable operation lifecycle, event replay/reconnect, authorization adapter, reconciliation, and queued-operation cancellation are shared foundations. The following interface work is explicitly deferred and is not a completion dependency for this milestone:

- HTTP/network transport, including loopback server lifecycle, request authentication, transport schemas, and streaming delivery.
- Optional web dashboard and browser-specific interaction/state management.

The active implementation scope is complete: the shared Control API contract, explicit Windows process-token identity and command-policy composition, and CLI workflows for operation inspection, event replay/reconnect, queued cancellation, and evidence-gated recovery are implemented. The CLI remains independently usable; no dashboard process or network listener is required. Consolidated regression verification is a separate pending activity and is not represented as complete here. Deferred interfaces must consume the same Control API later rather than introduce parallel business logic.


### M33.51 — recursive sensitive-result redaction

The transport-neutral Control API recursively redacts credential-bearing result fields using the same normalized sensitive-key denylist as authorization payload validation. Redaction is case-insensitive and treats hyphens and underscores consistently, including nested mappings and arrays. This protects environment inspection and future domain results even when a subsystem returns a secret-bearing field that was not part of the command request. Null values remain null; non-null sensitive values are replaced before leaving the API boundary. Regression coverage exercises nested mappings, arrays, key normalization, and safe-field preservation. Verification remains pending.


### M33.52 — namespaced credential-key detection

Sensitive-field detection is centralized in the authorization policy module and shared by input validation and Control API output redaction. It recognizes credential components embedded in namespaced field names (provider-prefixed API keys, database passwords, OAuth tokens, and private keys), including dotted, hyphenated, and underscored naming. This closes a gap where exact-key matching could allow a namespaced credential field through. Regression coverage includes positive credential patterns and ordinary operational metadata. Verification remains pending.


### M33.53 — scope-consistent CLI-first architecture

Reconciled the architecture's purpose, logical diagram, principles, and interface/security sections with the explicit scope decision: CLI is the current operator interface; HTTP transport and dashboard are deferred. Future interfaces must reuse the shared Control API rather than introduce parallel business logic. No server or browser implementation is included in this milestone.


### M33.54 — common session-token and process-environment aliases

Extended the shared sensitive-field detector to cover session, identity, bearer, and JWT token fields, plus process-scoped environment aliases. The detector continues to distinguish operational token metrics and environment status metadata from credential-bearing values. Added focused regression cases. Verification remains pending.


### M33.55 — Explicit Control command policy and fresh identity assertions

Added a reusable explicit command allowlist constrained by trusted principal issuer and provider provenance, with an optional exact subject allowlist. Empty allowlists deny by construction; mutations are never implicitly enabled. The authenticated authorizer also rejects principal assertions older than its configurable five-minute default, in addition to future, expired, mismatched, or untrusted assertions. This strengthens policy composition without inventing an OS identity provider or treating a process username/environment variable as authentication. Regression coverage covers command allowlisting, issuer/provider/subject mismatch, stale identity, and invalid freshness configuration. Verification remains pending.


### M33.56 — Windows process-token principal provider

Added an isolated Windows identity adapter that reads the current process access token's TokenUser SID through Win32 APIs and mints a short-lived authenticated-principal assertion. Native handles and LocalAlloc SID strings are released on all paths; malformed or unavailable token data fails closed. The provider is explicitly described as process-token identity, not interactive re-authentication, and must be combined with the explicit command policy. Added platform-independent injected-resolver tests for principal provenance, bounded assertion lifetime, and malformed SID rejection. Windows-native API execution remains part of the later Windows verification pass.


### M33.57 — CLI durable Control operation workflows

Added a CLI command family backed exclusively by the shared Control API: operation list/get, event history, reconnect snapshot plus event replay, queued cancellation, and evidence-gated recovery reconciliation. The Windows CLI composition uses the current process-token SID provider, explicit issuer/provider policy, the durable PostgreSQL Control store, and the Environment Manager's authoritative resolver registry. State-changing commands require an explicit --confirm flag and are added to the command allowlist only for that invocation; cancellation still applies only to queued operations, while reconciliation never replays side effects. No HTTP listener or dashboard is introduced. Added parser coverage for all operation actions and confirmation requirements. Tests remain unrun; native Windows identity execution is pending the consolidated Windows verification pass.


M33.57 follow-up coverage also exercises CLI dispatch composition: reconnect is sent through the shared API with the process-token subject bound as the actor, and a confirmed cancellation is accepted only through the configured command allowlist. The Windows identity adapter binds OpenProcessToken and GetTokenInformation from Advapi32, GetCurrentProcess/CloseHandle/LocalFree from Kernel32, and SID conversion from Advapi32.


The Windows identity regression suite also includes a mocked native-boundary test that verifies TokenUser retrieval is bound to Advapi32 and that both the process token handle and converted SID allocation are released after successful resolution. This exercises native API wiring without requiring a Windows host; actual Windows execution remains pending.


CLI integration follow-up: interactive help now advertises the Control operation command family. Failure to read the current Windows process token is converted into a concise, fail-closed CLI error rather than allowing a raw Win32 OSError to escape the command boundary.


The Windows identity tests now also cover non-Windows fail-closed behavior and verify that the process-token handle is closed when TokenUser retrieval fails, not only on the successful SID-conversion path.


Additional CLI regression coverage verifies that missing PostgreSQL configuration is rejected before identity setup and that native process-token acquisition failures become explicit fail-closed command errors.


M33.58 tightened the Windows SID trust boundary: both native and injected SID values now pass canonical structure checks, a 48-bit identifier-authority bound, the Windows 32-bit subauthority bound, and the maximum subauthority count before becoming principal subjects.


M33.59 makes the reusable command policy a frozen, slotted dataclass. All configured command, issuer, provider, and optional subject collections are copied into frozensets at construction, preventing later caller mutation or accidental runtime reassignment from silently changing authorization decisions.


M33.60 adds a dedicated operator guide at `docs/CONTROL_CLI_OPERATIONS.md`, linked from the README. It documents prerequisites, exact CLI syntax, reconnect cursors, queued-only cancellation, evidence-only reconciliation, supported resolver types, identity semantics, output redaction, and deferred HTTP/dashboard scope.


M33.61 hardens native identity resource handling: failure to release the converted SID allocation or close the process-token handle now fails closed. The original native-operation exception is preserved while token cleanup is attempted on failure paths. Regression coverage exercises both cleanup-failure branches.


M33.62 also rejects a nominally successful OpenProcessToken call that returns a null handle, before attempting any TokenUser query. A regression verifies that no later native API is invoked for this invalid handle state.

CLI help text now distinguishes the two state transitions accurately: cancellation applies to queued operations, while reconciliation applies to running operations and requires authoritative evidence.


### M33.83 — Implementation scope closeout

The shared Control API and standalone Windows CLI implementation scope is complete. Durable operation/event persistence, tracked mutation execution, authenticated process identity, explicit command policy, operation discovery and reconnect, queued cancellation, and authoritative evidence-based reconciliation are implemented. The CLI is the only current interface.

HTTP transport, loopback/network listeners, streaming delivery, and the optional dashboard remain deferred and are not blockers for this milestone. Consolidated regression verification has not yet been run; implementation completion must not be interpreted as verified test status.


## 20. Current HTTP and dashboard implementation boundary

The initial local interface implementation provides:

- An explicitly started IPv4 loopback listener bound only to `127.0.0.1`.
- A deployment-provided bearer token; no token is generated, persisted, printed, or placed in browser storage by the interface.
- Actor identity derived from the authenticated listener configuration rather than accepted from request JSON. The shared Control authorizer independently verifies that actor against the trusted Windows process-token principal and command policy.
- A bounded JSON command envelope at `POST /v1/commands`, duplicate-key rejection, a 1 MiB request limit, strict content type, and generic error responses.\n- Authenticated server-sent events at `GET /v1/operations/{operation_id}/events/stream`, with replay cursors, snapshot/event frames, terminal-state closure, and a 60-second maximum connection lifetime.
- A self-contained dashboard at `/` for operation inspection, event history, queued cancellation, service listing, and environment inspection.
- No CORS exposure, external scripts, third-party assets, or wildcard/LAN bind option.

Start it explicitly with `FRANKENSTEIN_CONTROL_HTTP_TOKEN` configured and `frank control serve`. The token must be a locally generated URL-safe secret of at least 32 characters. The current CLI identity composition is Windows-only. The HTTP listener is not a remote administration service.

Still required before treating the interface as complete:

- Streaming operation-event delivery with bounded connection lifetime and reconnect cursors.
- Complete dashboard coverage for the approved task, project, worker, approval, and execution workflows exposed by the shared API.
- Explicit confirmation and audit presentation for every consequential action.
- Startup/shutdown, port-conflict, token rotation, browser-session, and Windows acceptance coverage.
- Consolidated verification and security review.

The dashboard intentionally does not fabricate reconciliation evidence or expose recovery as a one-click action. Evidence-based reconciliation remains in the trusted CLI workflow until an equally explicit evidence input and confirmation flow is implemented.


## 26. Shared consequential-action confirmation

Confirmation is part of the transport-neutral `ControlCommand` contract, not a
CLI-only convention. The API rejects consequential commands unless the command
carries `confirmed=True` before invoking the configured authorizer. This
applies to managed service start/stop/recovery, integration installation,
queued operation cancellation, and running-operation reconciliation.

The CLI binds its required `--confirm` option into the command. HTTP clients
must set the explicit `confirmed` boolean in the command envelope; the local
dashboard sends it only after its confirmation prompt. Authorization remains
independent: confirmation does not grant permission and an authorized identity
does not bypass confirmation. Cancellation remains queued-only, and
reconciliation remains evidence-gated.


### Regression hardening: command snapshots, authorization, and diagnostics

Control commands recursively snapshot JSON payloads before dispatch. Sequence values are immutable tuples inside the command contract; handlers that accept JSON arrays must therefore accept the immutable tuple representation as well. Approval-queue reads require the configured trusted authorizer, just like approval decisions and other task-control operations. Event replay validates operation existence before returning a page, so an unknown operation is reported as not found rather than an empty stream.

The public result projection recursively converts dataclass fields through the same redaction boundary as mappings. Local filesystem paths and diagnostic strings are withheld even when they originate in typed environment/service result objects. Transport-neutral API results remain immutable snapshots; callers must not rely on mutable list/dict identity.
