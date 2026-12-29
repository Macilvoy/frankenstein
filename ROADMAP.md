# Frankenstein Roadmap

## Product direction

Frankenstein is a local-first AI orchestration platform that simplifies AI-assisted work while maximizing efficiency.

**Efficiency is the primary engineering objective. Simplification is the primary UX objective.** Quality, correctness, reliability, security, and completeness are non-negotiable.

The user should focus on ideas and outcomes. Frankenstein should handle the technical decisions: model and harness selection, context preparation, workflows, tools, memory, validation, and escalation.

The roadmap prioritizes reducing total task cost and effort, not merely reducing prompt tokens.

## Local-first architecture constraints

Frankenstein is a single-user application running on the user's own machine.
It is not a multi-tenant SaaS, distributed worker fleet, or horizontally scaled
service. Architecture and operational complexity must be proportionate to that
deployment model.

- The orchestration core must not branch on operating system, harness, or model.
- The worker and execution coordinator use platform-neutral contracts.
- Harness adapters translate generic requests to native harness commands and
  results; they do not own orchestration policy.
- Optional execution providers may implement process supervision, persistence,
  or recovery, but those providers must be injected behind a generic contract.
- The default local path uses ordinary native harness processes and must not
  require a detached supervisor, IPC service, Task Scheduler, AppContainer,
  Job Object, or platform-specific deployment.
- Restart recovery should use the simplest reliable local mechanism. If a
  native execution cannot be identified safely, preserve an uncertain state
  rather than adding duplicate distributed-systems machinery.
- Real-harness smoke tests validate adapter compatibility. Generic fake-provider
  tests validate orchestration, worker recovery, output continuity, and
  finalization. Platform-provider acceptance is optional and isolated.
- Do not add harness-specific timing or output thresholds to generic tests.

## Development principles

- Local-first execution, with cloud escalation when it provides meaningful value.
- Frankenstein owns orchestration; external harnesses retain their native execution loops.
- Reuse mature tools and integrations instead of unnecessarily rebuilding them.
- Default-enable broadly useful context optimizations.
- Use task-aware semantic compression conservatively, preserving quality and recoverability.
- Prefer automated routine decisions while requiring explicit authorization for sensitive or consequential actions.
- Measure improvements through quality, success rate, tokens, latency, compute, cost, and rework.
- Avoid duplicate capabilities and unnecessary architectural complexity.
- Preserve project isolation, security boundaries, and backward compatibility.

## Phase overview

| Phase | Scope | Status |
|---|---|---|
| 1 | Product definition and architecture | Largely complete |
| 2 | Repository and core infrastructure | Foundation established |
| 3 | Project and resource system | Core registry/resource and credential foundations substantially implemented; lifecycle and execution-boundary verification still open |
| 4 | Context Engine | Implementation complete; real-world validation outstanding |
| 5 | Orchestration Engine | Operational baseline implemented; worker/harness path validated; broader production validation ongoing |
| 6 | Harness integrations | Three adapters implemented and live-validated; remaining compatibility targets deferred |
| 7 | Real-world validation | Evaluation infrastructure and foreground Hermes/OMP executor implemented; automated regression CI passes. Target-Windows benchmark runs, human-reviewed quality evidence, complete measured baselines, routing activation/rollback acceptance, and release gates remain open |

Statuses describe the current known project state. They do not imply that every acceptance criterion has passed.

## Next Implementation Steps — authoritative execution order

This is the current working sequence. Later milestone evidence and this
ordered list take precedence over older historical unchecked items
elsewhere in the roadmap.

1. **Complete worker host and runtime integration.**
   - The explicit CLI path performs structured submission, verified target
     discovery, trusted project/checkout validation, typed analysis,
     human approval, and atomic READY preparation.
   - The default `TaskExecutionRequestFactory` bridges persisted approved
     task state and verified Context Engine output into a harness request.
   - A signal-aware foreground `WorkerHost` and `frank worker run`
     command start and supervise the worker in a dedicated process. The CLI
     defaults to on-demand execution with a ten-second idle exit; explicit
     `--persistent` mode remains available for opt-in service deployments.
   - The CLI now loads a strict deployment-owned JSON task policy and binds
     it to the configured worker ID. Explicit satisfied, approval-required,
     and denied requirement classifications are supported; unclassified
     requirements remain UNKNOWN and fail closed.
   - Durable human authorization approval/rejection/revocation is now
     exposed through task-scoped CLI controls backed by the existing atomic
     repository operations and append-only event history.
   - Add installed process-manager integration and deployment recovery
     validation. M28.20 implements bounded graceful-shutdown overdue
     reporting; M28.21 adds atomic cross-process worker health snapshots and
     the `frank worker status` reader. M28.22 adds a separate one-shot
     same-user graceful-stop control channel and `frank worker stop`; focused
     tests and Windows cross-process shutdown are verified. M28.23 adds a
     same-user Windows Task Scheduler adapter with logon startup and a repeating
     watchdog trigger; focused tests and target-machine
     install/start/health/stop/uninstall verification are complete. The
     initial abnormal-exit test showed RestartOnFailure does not supervise an
     action after successful launch; M28.24 replaces it with a periodic
     watchdog and persistent graceful-stop disablement.
   - Task inspection (`task show`, `task events`), cancellation, planning
     approval, and execution-authorization approval/rejection/revocation are
     implemented. Read-only `task progress` reports persisted task, attempt,
     and recent-event state. `task result` retrieves terminal output stored
     separately from attempt metadata in a bounded result table through the
     task-authorized result service; the coordinator applies a second
     redaction pass before persistence, while managed-delivery adapters must
     redact durable capture. Codex has the capture hook; managed credential
     delivery remains disabled pending isolation verification. Redaction
     failures persist a blocking attempt marker. The optional harness
     artifact contract and bounded Codex per-execution discovery source are
     implemented. A separate format-aware artifact-redaction contract rejects
     unverified content and re-identifies transformed bytes. Migration 006 and
     the repository now persist immutable, bounded artifact bytes separately
     from execution text; every artifact write/list/read requires the
     deployment-owned project authorization resolver, validates terminal
     attempt ownership, and rechecks content hashes. The coordinator now collects terminal artifacts as one bounded set,
     requires a trusted artifact-specific redactor, stages and validates all
     transformed bytes before atomic persistence, and records safe collection
     failure states without failing the completed task. Repeated terminal
     polls do not recollect successfully stored/empty sets. The orchestration
     service exposes task-authorized metadata listing and byte retrieval;
     `frank task artifacts` lists metadata; `frank task artifact` exports one
     artifact to an explicit, new destination without overwriting or following
     symlinked parent paths. See
     `docs/architecture/TASK_ARTIFACTS.md`.
   - Keep task and execution ownership in shared application services,
     independent of CLI/dashboard lifetime.

3. **Validate complete execution and secure harness boundaries.**
   - Exercise representative end-to-end flows from submission through
     preparation, authorization, dispatch, recovery, and result collection.
   - Complete adapter failure, cancellation, recovery, and compatibility
     checks. Recovery support must remain adapter-specific and fail closed.
   - Specify and implement a trusted, model-isolated broker for narrowly
     registered authenticated operations. Keep raw managed-credential
     delivery disabled. M28.31 verifies redaction at the shared process and Codex JSONL persistence sinks. M28.34 adds and locally verifies the internal GitHub metadata handler; M28.35 adds strict transport-independent protocol framing. M28.36 adds immutable in-process registration/dispatch. M28.40 documents the Windows process-isolation candidate; M28.41 verifies AppContainer/Job Object launch primitives; M28.42 verifies named-pipe AppContainer peer identification and server-side rejection of a same-user non-AppContainer process on the target Windows machine. M28.43 defines the real-harness compatibility gate. M29 verifies the complete Windows WorkerService-to-Hermes/OMP-to-PostgreSQL execution paths on the target machine; both installed native harnesses completed real worker-dispatched tasks with persisted results on 2026-12-22. M28.44 adds an execution-isolated Windows broker named-pipe transport primitive: it verifies the actual AppContainer token, per-execution package SID, user SID, and Job Object membership before reading request bytes, then binds the strict request to trusted task/attempt selectors. M28.45 adds opt-in AppContainer profile ownership and suspended process creation, plus trusted supervisor-lifecycle composition of the one-shot broker endpoint using the child package SID and worker-owned Job Object. Blocked synchronous broker I/O is cancellable during child teardown. Default detached execution remains unchanged. M28.46 adds a stdio MCP bridge exposing one argument-free GitHub metadata tool through the execution-scoped broker. The trusted broker service factory can be injected through detached supervisor composition using only task/attempt selectors; no bootstrap command, environment, prompt, or redaction material is passed into that factory. M28.47 adds opt-in target-Windows acceptance tests for a real AppContainer broker client and same-user non-AppContainer rejection before dispatch; these tests are added but not yet executed. Hermes/OMP native MCP configuration and launch acceptance inside AppContainer, target-machine AppContainer compatibility and negative peer acceptance, helper-process policy, and managed credential delivery remain outstanding; delivery stays disabled. M30 cross-task session reuse is implemented and verified, including worker dispatch integration: the task request factory can opt in with an explicit affinity key; the worker reserves the project/checkout/harness/model/role-scoped session, injects the prior native session ID, persists only the scope digest, records the returned session ID, and releases only after terminal confirmation. Migration 007 stores project IDs as text, with migration 008 upgrading already-created schemas. Migration 009 adds audited explicit reconciliation; live PostgreSQL tests cover both reuse/discard decisions and sequential cross-task reservation through the worker. Actual multi-turn Hermes/OMP continuity is verified. M31's detached Windows execution provider is optional experimental infrastructure, not a prerequisite for normal local execution. The opt-in native worker-kill/replacement acceptance has now passed on the target Windows machine for both Hermes/Qwen4 and OMP/Qwen4, including replacement-worker reattachment, durable output continuity, terminal task/attempt finalization, terminal ACK, and no redispatch. This closes the M31.4 acceptance gate but does not change the default process-local execution path or make detached supervision a release requirement.
   - Establish quality, reliability, and efficiency baselines.

4. **Complete shared platform and interface foundations.**
   - Implement Environment/Runtime Manager lifecycle capabilities. Read-only `frank doctor`, `frank services list`, and environment inspect/plan use the lightweight Environment Manager path without bootstrapping the application runtime or starting PostgreSQL; M42's target-Windows smoke test confirms managed PostgreSQL is reported ready/healthy without restart.
   - Stabilize the shared Control API and make the CLI use shared
     application-service boundaries for essential operations.
   - The initial authenticated IPv4-loopback HTTP transport and dependency-free
     operator dashboard are now implemented as explicit opt-in interfaces.
     They reuse the shared Control API and Windows process-token authorization;
     they do not introduce separate business logic or start automatically.
   - Complete bounded event streaming/reconnect delivery, dashboard coverage
     for task/project/worker/approval workflows, explicit consequential-action
     confirmation, token rotation, lifecycle hardening, and target-Windows
     acceptance. Keep the CLI fully usable without the listener or browser.

5. **Run real-world validation and release hardening.**
   - M34.1–M34.16 establish privacy-classified workload metadata, metric contracts, reproducible paired schedules, PostgreSQL experiment/sample persistence, service composition, CLI inspection, evidence-backed quality assessment, conservative decision gates, provenance, and multi-variant reports. M34.17 adds a durable per-run reservation/terminal ledger so in-flight and failed runs remain visible across crashes; migration 018 backfills existing completed samples. M34.18 adds deterministic paired-bootstrap confidence intervals and directional improvement probabilities for success, quality, cost, duration, and tokens. M34.19 adds persisted decision records plus fingerprint-pinned promotion and rollback audit operations; these records do not silently mutate production routing. M34.20 adds append-only human quality review evidence tied to completed runs and pinned workload criteria. M34.22 adds explicit latest-human quality overlays for comparisons and decisions, with source provenance persisted in decision policy JSON. M34.23 binds decisions to a quiescent store snapshot and rejects stale evidence before promotion. Remaining: real Hermes/OMP executor composition, explicit aggregation of human and deterministic assessments, measured baselines, and a separately authorized routing-activation adapter.
   - Validate Frankenstein's own documented workflows and core operator journeys.
   - Measure quality, task success, latency, tokens, compute, cost, retries,
     recovery, and user effort against explicit baselines.
   - Resolve security, reliability, compatibility, documentation, and
     operational gaps before making production-readiness claims.

**M28.24 — deployment recovery validation: complete.** Windows watchdog restart and durable Codex execution reattachment were exercised on the target machine; the full suite subsequently passed 1,415 tests with 34 skipped and two expected project-registry recovery warnings. The worker CLI now defaults to on-demand idle exit, with persistent mode reserved for explicit opt-in. Native Codex process exit-code confirmation remained unavailable after worker restart, while durable turn completion and task finalization were verified. Read-only task progress inspection is now implemented; the next operator-workflow slice is output-sink redaction and validated artifact retrieval; the new `task result` command currently exposes safe persisted metadata only. M28.22 cross-process graceful-stop is now verified on
Windows: the focused worker/CLI suite passed 45 tests with two
environment-dependent skips, and a separate CLI process accepted a graceful
stop request while the foreground worker shut down cleanly. A follow-up
status-reporting correction ensures old heartbeat timestamps on terminal
records do not mislabel a cleanly stopped worker as stale. Cross-process
worker status publication and reading are verified on Windows: the focused worker/CLI suite passed 48 tests
with one environment-dependent skip, and a live foreground run confirmed
ready/running snapshots, PID and heartbeat visibility, graceful shutdown, and
a persistent stopped record. The M28.22 stop-request implementation is committed and locally verified. The opt-in live PostgreSQL
authorization dispatch suite and installed Hermes/OMP process-adapter smoke
test documented in docs/architecture/INDEPENDENT_WORKER_SERVICE.md remain
separate execution-boundary checks. M28.18 adds real PostgreSQL
worker/authorization integration coverage with a deterministic adapter;
installed-harness smoke remains a separate adapter-level diagnostic and does
not yet prove the complete WorkerService-to-native-harness path. Windows Task Scheduler process-manager integration is implemented and target-machine
verified (M28.23/M28.24). External identity attestation remains outstanding.
The optional SCM service installer is deferred: it is not a prerequisite for
ordinary same-user worker execution and must not block real-harness end-to-end
validation. The SCM identity is required only before enabling the trusted
credential broker and managed credential delivery. M28.12 preparation creates a READY attempt; it does not
dispatch or authorize execution. M28.13 request construction, M28.14
foreground host/CLI wiring, M28.15 deployment-owned policy composition,
M28.16 authorization operator controls, and M28.17 deterministic
WorkerService-to-HarnessExecutionCoordinator integration coverage are
implemented and locally verified (1,382 passed, 19 skipped). The JSON worker
identity is a local deployment binding, not external identity attestation. M28.10 project authorization is
implemented and verified; deployment-specific trusted identity, registry,
and policy configuration remain operational prerequisites. Dashboard work
is deliberately later. Phase 7 validation does not replace these steps.

## Phase 1 — Product Definition and Architecture

**Objective:** Establish the product's purpose, architectural ownership, security model, and implementation direction.

### Completed decisions and foundations

- Frankenstein product identity and direction.
- Efficiency-first engineering and simplification-first UX principles.
- Local-first execution and cloud escalation strategy.
- Orchestration ownership model.
- Project isolation principles.
- Project and resource architecture.
- Project registry and checkout-location design.
- Credential and secret-management design.
- Versioned resource package layout.
- Architectural decision records 0001–0004.

### Remaining work

- Finalize workflow evaluation and experimentation specification.
- Reconcile documentation and implementation status.
- Ensure all architecture documents agree on subsystem ownership, lifecycle, and dependencies.

### Exit criteria

- Product goals and non-negotiable constraints are documented.
- Architectural ownership boundaries are explicit.
- Project, resource, and credential contracts are stable.
- Workflow evaluation strategy is specified.
- Documentation accurately distinguishes implemented foundations from future work.

---

## Phase 2 — Repository and Core Infrastructure

**Objective:** Establish a maintainable, testable, secure foundation for the platform.

### Established foundations

- Python project and package structure.
- Configuration foundations.
- Core project and resource modules.
- Credential-management foundations.
- Test infrastructure for existing implemented subsystems.
- Documentation and development conventions.

### Remaining work

- Address any outstanding core infrastructure defects discovered during integration.
- Maintain consistent configuration, error handling, logging, and test conventions.
- Ensure new subsystems use existing foundations rather than creating parallel implementations.

### Exit criteria

- Core package structure is stable.
- Configuration and shared infrastructure have documented contracts.
- Existing foundation tests provide reliable regression coverage.
- Security-sensitive infrastructure has appropriate test coverage.
- New subsystems can be implemented without restructuring the foundation.

---

## Phase 3 — Project and Resource System

**Objective:** Provide isolated projects, stable project identity, portable configuration, versioned resources, and secure credential references.

### Established capabilities

- Project configuration and runtime foundations.
- Project registry and checkout-location foundations.
- Stable project identity independent of checkout path.
- Multiple checkout and worktree design.
- Versioned resource package layout.
- Resource composition and precedence foundations, including immutable task-scoped packages, SHA-256 pin verification, task isolation, and Task > Project > Global resolution.
- Resource compatibility enforcement: PEP 440 `compatibility.frankenstein` constraints are checked during resource resolution, and registered project resources' `compatibility.harnesses` declarations are checked against the verified selected harness before preparation queues execution.
- Credential references and secure-management foundations.
- Project and resource architecture documentation.

### Remaining work

1. Reconcile implementation with the full project-location lifecycle contract.
2. Complete remaining resource lifecycle and retention integration, including full reference-source coverage and explicit recovery/rollback lifecycle cases. The application-level read-only inventory now composes project locks/history with persisted task pins and task-store scanning.
3. Resource update/rollback provenance has focused lifecycle verification. Task-scoped content installation, checksum pinning, isolation, precedence, and application/worker context propagation are implemented. Activation history links to a verified predecessor only when its resulting checksum matches the next transition's starting checksum; external lock edits start a new root branch. Rollback creates a child transition linked to the committed state it reverses, and a subsequent activation links to that rollback head.
4. Continue integration of project and resource state with runtime/task lifecycle, including any remaining dispatch-time revalidation and retention-reference coverage.
5. Complete credential lifecycle and authorization integration where not already implemented.
6. Complete real output-sink secret-leakage tests once harness execution pipelines exist.
7. Verify atomic persistence, recovery, and concurrency behavior.
8. Update documentation to reflect actual implementation and test evidence.

Task-scoped resource verification: the focused contract, store, context, analysis, preparation, resolver, project-runtime, context-application, and worker-recovery regression set passed **134 tests with 3 skipped** on 2026-12-23. This verifies the covered application/context propagation and recovery paths; it does not close the remaining resource lifecycle, retention, or end-to-end execution criteria.

Resource compatibility verification: the user-reported focused resolver, catalog, project-runtime, task-preparation, context-application, and task-resource-context regression set passed **94 tests with 4 skipped in 4.99s** on 2026-12-23. This covers version-specifier validation and the selected-harness project-resource gate; it does not close the remaining resource lifecycle, retention, dispatch-time revalidation, or end-to-end execution criteria.

Dispatch-time resource compatibility verification: the user-reported focused task-execution-request, task-preparation, project-runtime, registered-project-runtime, context-application, worker-recovery, and execution-lifecycle regression set passed **73 tests in 1.72s** on 2026-12-23. The default `TaskExecutionRequestFactory` now reloads the registered project/checkout runtime and rechecks resource harness compatibility against the persisted attempt's selected harness immediately before request construction; failures block dispatch. Custom request factories remain responsible for equivalent validation. This closes the default-path preparation-to-dispatch compatibility gap, but does not close broader task/checkout revalidation, resource lifecycle, retention, or end-to-end criteria.

Task-resource retention inventory verification: the user-reported focused resource-service, task-resource-retention, task-resource-contract, and task-resource-store regression set passed **32 tests with 2 skipped in 1.83s** on 2026-12-23. The read-only inventory now cross-checks persisted task pins against task-store packages, verifies package identity and checksums, and reports valid unreferenced packages separately. Staging, malformed, tampered, and symlinked package entries are reported as inventory problems. This does not authorize deletion: pruning remains disabled, and the inventory remains incomplete when required reference sources or package evidence cannot be validated.

Application-level retention integration verification: the user-reported `test_context_application.py`, `test_resource_service.py`, `test_task_resource_retention.py`, and `test_task_resource_store.py` regression set passed **38 tests with 2 skipped in 2.66s** on 2026-12-23. `ApplicationRuntime.resource_retention_inventory()` now composes the registered-project inventory with the configured task repository and task store; the application retains the configured store, and supplying only one task-reference source fails closed. This verifies the application composition path, not deletion safety or full resource lifecycle completion.

Resource history provenance/retention verification: the user-reported focused `test_resource_service.py`, `test_resource_updates.py`, `test_task_resource_retention.py`, and `test_task_resource_store.py` regression set passed **64 tests with 3 skipped in 5.78s** on 2026-12-23. The retention inventory now rejects unresolved prepared transitions, missing or non-committed parents, and parent/child checksum discontinuity; it continues to include both snapshots for validated entries. A schema-valid out-of-band lock edit creates a new provenance root rather than a false parent link. This remains a read-only inventory, not deletion authorization; `safe_to_prune()` remains empty. The focused run verifies the implemented chain checks but does not establish complete reference coverage or authorize pruning.

Rollback provenance regression: the user-reported focused `test_resource_updates.py`, `test_resource_service.py`, `test_task_resource_retention.py`, and `test_task_resource_store.py` run passed **65 tests with 3 skipped in 7.85s** on 2026-12-23. The added scenario activates 1.0.0 → 2.0.0 → 3.0.0, rolls back the current head to 2.0.0, then reactivates 3.0.0. It verifies rollback parentage, reversed snapshot checksum continuity, and that the new activation links to the rollback entry. This verifies that rollback does not sever the provenance chain; it does not authorize pruning or close full reference-source coverage.

Resource provenance-cycle verification: the user-reported focused `test_resource_service.py`, `test_resource_updates.py`, `test_task_resource_retention.py`, and `test_task_resource_store.py` regression set passed **66 tests with 3 skipped in 6.18s** on 2026-12-23. The retention inventory now detects cycles across the complete recorded parent graph in addition to checking parent existence/status and snapshot checksum continuity. The regression creates a cycle with individually continuous checksum links, ensuring graph validation—not only local edge validation—rejects it. Retention remains read-only and `safe_to_prune()` remains empty.

Interrupted rollback recovery verification: the user-reported focused
`test_resource_service.py`, `test_resource_updates.py`,
`test_task_resource_retention.py`, and `test_task_resource_store.py` run
passed **71 tests with 3 skipped in 8.98s** on 2026-12-23. The new regression
injects interruption before the active lock replacement and before the rollback
commit marker. Recovery classifies the first as `not_applied` and abandons it,
and the second as `applied_uncommitted` and finalizes it; both reconciled
histories are then accepted by the retention inventory with both snapshots
preserved. This verifies the two interrupted rollback boundaries, not
cross-process concurrency or deletion safety; `safe_to_prune()` remains empty.

Replaced task-resource version retention: the user-reported focused
`test_resource_service.py`, `test_resource_updates.py`,
`test_task_resource_retention.py`, and `test_task_resource_store.py` run
passed **74 tests with 3 skipped in 13.39s** on 2026-12-23. A regression pins
the newer version of a task resource while retaining the older package in the
store; inventory reports the old version as unreferenced, verifies the new pin,
and reports no scan problems. This confirms version-level orphan reporting,
not deletion safety; `safe_to_prune()` remains empty.

History-entry payload validation: the user-reported focused
`test_resource_service.py`, `test_resource_updates.py`,
`test_task_resource_retention.py`, and `test_task_resource_store.py` run
passed **73 tests with 3 skipped in 10.73s** on 2026-12-23. Each history entry
now rejects missing required files and any unexpected file or directory;
only the before/after snapshots, record, and recognized terminal marker files
are accepted. A regression verifies an additional untracked payload makes
retention inventory incomplete. This is validation of the history-entry
layout, not a deletion policy; `safe_to_prune()` remains empty.

Cross-process retention snapshot verification: the user-reported focused
`test_resource_service.py`, `test_resource_updates.py`,
`test_task_resource_retention.py`, and `test_task_resource_store.py` run
passed **72 tests with 3 skipped in 13.37s** on 2026-12-23. Retention inventory
now acquires the same per-checkout transition lock used by activation,
rollback, and recovery while reading the active lock and history. A spawned
independent process test holds that lock and verifies inventory waits rather
than reporting a mixed snapshot. This serializes inventory against
Frankenstein-managed transitions; arbitrary external filesystem edits remain
outside the guarantee. Inventory remains read-only and `safe_to_prune()`
remains empty.

Recovery-to-retention integration verification: the user-reported focused `test_resource_service.py`, `test_resource_updates.py`, `test_task_resource_retention.py`, and `test_task_resource_store.py` run passed **68 tests with 3 skipped in 6.92s** on 2026-12-23. Both explicit recovery outcomes are covered: finalize a prepared transition when the active lock matches its after snapshot, and abandon it when the active lock matches its before snapshot. In both cases the reconciled terminal entry and both verified snapshots are accepted by the read-only retention inventory. The first test attempt exposed an invalid YAML fixture (literal backslash-n sequences); the fixture was corrected before this passing run. This does not authorize pruning; `safe_to_prune()` remains empty.

### Dependencies

Some end-to-end security tests depend on the execution and output pipelines introduced by later phases. They must remain explicitly tracked rather than being incorrectly marked complete.

### Exit criteria

- Project identity and checkout locations behave according to the approved contracts.
- Project isolation is enforced.
- Resources are versioned, traceable, and reproducible.
- Resource composition follows explicit precedence.
- Credential references are secure and scoped.
- Lifecycle and retention behavior is defined and tested.
- Outstanding cross-system tests have owners and scheduled implementation phases.

---

## Foundational Platform Work — Environment and Control Interfaces

These capabilities are cross-phase foundations. They must be designed
and implemented in dependency order without discarding existing work
in Phase 4.

### Environment and Runtime Management

- Dependency discovery and compatibility checks.
- Safe installation and isolated runtime management.
- Service registration, startup, readiness, monitoring, and shutdown.
- Bounded recovery and failure reporting.
- Ownership tracking for managed versus user-owned software.
- CLI and headless lifecycle operations.

### Shared Control API

- Common command, result, event, and error contracts.
- Shared authorization and application service boundaries.
- Authoritative state ownership and persistence.
- Live updates and reconnection behavior.
- Interface-independent task and service lifecycles.

### CLI and optional dashboard

- Full essential standalone CLI operation.
- Optional full-featured graphical dashboard.
- Shared capabilities and state across both interfaces.
- Independent interface and execution lifecycles.
- Dashboard authentication and API authorization.

### Implementation dependencies

1. Establish dependency, service, command, event, and state contracts.
2. Implement Environment Manager foundations and lifecycle operations.
3. Expose stable operations through the Control API.
4. Integrate the CLI with shared application services.
5. Build the optional dashboard against the same API.
6. Integrate managed dependencies as their consuming subsystems require them.

Hindsight and OpenWiki are local, read-only context providers. They are
discovered automatically; a stopped provider does not block Frankenstein
startup. Hindsight resolves `project-<stable-project-id>` by default and
supports explicit per-project overrides. No project may read another
project's bank.

---


### Resource lifecycle integration

- Registered-checkout service boundary exposes validated update preview, activation, rollback, history, and recovery operations.
- Read-only retention inventory accounts for current locks and historical before/after snapshots across registered checkouts.
- Incomplete inventories fail closed; automatic package deletion remains disabled pending complete reference coverage.

## Phase 4 — Context Engine

**Objective:** Build an intelligent context system that supplies each execution with the minimum sufficient information for high-quality results.

### Scope

**Context collection**
- Project and task context.
- Instructions, workflows, skills, and role resources.
- Repository files and documentation.
- Code intelligence and symbol relationships.
- Persistent memory and structured knowledge.
- Relevant execution history and artifacts.

**Context selection**
- Task-aware retrieval.
- Relevance ranking.
- Dependency-aware selection.
- Role-specific context.
- Context budgeting based on model and execution constraints.

**Context optimization**
- Lossless deduplication and normalization.
- Structural compression and selective retrieval.
- Default-enabled, conservative semantic compression.
- Adaptive compression based on task type and evidence.
- Source traceability and information recovery.
- Protection of exact technical and security-critical information.

**Context lifecycle**
- Reusable context artifacts.
- Cache invalidation and freshness.
- Provenance and source tracking.
- Project and task isolation.
- Context preparation for direct models and external harnesses.

### Ecosystem evaluation

Evaluate and integrate useful capabilities from:

- RTK.
- Caveman.
- LLMLingua / LLMLingua-2.
- Repomix.
- TokenSave.
- Instructify.
- Shared agent skills.

Hindsight and OpenWiki are already integrated as local, read-only memory and
knowledge providers; their populated-data effectiveness and target-Windows
isolation still require acceptance.

Each capability must have clear ownership, measured value, and defined activation conditions.

### Exit criteria

- Context can be assembled for a task and execution role.
- Context selection is relevant and budget-aware.
- Optimization is enabled by default with safe quality controls.
- Semantic compression is recoverable and evidence-driven.
- Context provenance and project isolation are preserved.
- Reusable context does not introduce stale or cross-project information.
- Metrics measure total context and task efficiency.

---

### Implementation status

**Phase 4 implementation complete — all 8 planned milestones completed.**

Verified foundations include context request/result contracts, project and
checkout isolation, bounded repository retrieval, code intelligence,
role-aware optimization and token budgeting, memory and knowledge provider
interfaces, conservative semantic-compression safeguards, cache lifecycle,
security controls, observability, evaluation aggregation, and the application
integration boundary.

The application-boundary checks pass for registered checkout resolution,
preparation metrics, and rejection of conflicting checkout selections.
Synthetic evaluation aggregation scenarios also pass.

The Context Engine exposes a stable contract consumed by the operational
Orchestration Engine. M39 completes dispatch-time activation: role/model-aware
requests, enforced token budgets, task-derived path/symbol retrieval,
automatically discovered local Hindsight/OpenWiki providers, and content-free
context telemetry. Live local-provider effectiveness, end-to-end workload
quality, and efficiency validation remain open.

**Outstanding validation — not Phase 4 implementation blockers:**
- Real task-quality and end-to-end efficiency comparisons.
- Representative LLMLingua compression-quality evaluation.
- Populated OpenWiki retrieval and checkout-isolation verification.
- Hindsight memory effectiveness evaluation. Four facts have been retained
  successfully in the dedicated `project-frankenstein` bank. The direct retain
  operation succeeded, but live worker-dispatched recall, relevance, and task
  quality still require target-Windows acceptance. Runtime configuration uses
  deterministic project-to-bank resolution and grants read-only scope only
  to the matching project.
- Compatibility, privacy, and effectiveness evaluation of TokenSave,
  RTK, Caveman, Repomix, and other candidate integrations.
- Broader security and cache-freshness stress evaluation.

Phase 4 completion does not establish production readiness. Phase 7 remains
responsible for real-world validation.

---

## Phase 5 — Orchestration Engine

**Status: core task lifecycle and on-demand worker lifecycle implemented; full workflow-resumption behavior and measured real-world quality/reliability/efficiency validation remain open.**

The repository contains task lifecycle and persistence, typed task analysis,
explicit human approval, evidence-backed model/harness discovery, routing
profiles, planning bridges, trusted project-context checks, atomic queue
preparation, worker coordination, recovery, authorization, and execution
boundary enforcement. The CLI supports `frank task targets`, structured
durable submission, task lookup, and `frank task prepare`. Preparation uses
the explicit analysis -> approval -> queue-preparation workflow. Submission
does not automatically plan or execute, and preparation does not dispatch
or authorize execution.

Live PostgreSQL worker, project-authorization, and recovery integration
tests have passed. Latest user-reported verification (2026-12-20), with
`FRANKENSTEIN_POSTGRES_INTEGRATION=1`:

- Focused live PostgreSQL project-authorization and worker integration:
  **8 passed in 3.77s**.
- Full test suite: **1,305 passed, 18 skipped, 2 expected registry-recovery
  warnings in 35.30s**.
- Both commands returned exit code 0.
- A Windows cross-process project-registry lock-flush race was exposed by
  the full suite, fixed in `core/projects/location_storage.py`, and its
  concurrency regression test passed **10 consecutive runs** before the
  full suite passed.

The skipped tests are environment-dependent; warnings are expected
project-registry backup-recovery scenarios.

**Remaining validation and completion work:**
- Decide and implement the supported automation boundary from submission
  through analysis, approval, and READY preparation. The explicit CLI path
  now exists; it is intentionally user-approved and not automatic. Its
  multi-step durable workflow has no automatic resume after interruption
  between analysis, approval, and queue preparation.
- Verify interruption/resume behavior across the durable submission → analysis → human approval → READY preparation workflow; the individual operations and on-demand worker lifecycle are implemented, but automatic continuation after interruption between preparation stages is not.
- Complete task inspection, approval/rejection/revocation, cancellation,
  result and artifact retrieval through the CLI/shared control boundary.
- Exercise representative end-to-end task workflows across planning,
  authorization, dispatch, recovery, result collection, and artifact
  retrieval; validate interruption/resume behavior across the multi-step
  preparation workflow and confirm task controls through the shared service boundary.
- Establish measured task-quality, reliability, and efficiency baselines.


**Objective:** Implement Frankenstein's central task coordination and execution lifecycle.

### Scope

**Task lifecycle**
- Task creation and state management.
- Planning and decomposition.
- Dependencies and execution graphs.
- Cancellation, interruption, and recovery.
- Result and artifact collection.

**Coordination**
- Role assignment.
- Agent and harness scheduling.
- Parallel and sequential execution.
- Shared task state with isolation boundaries.
- Coordination and conflict resolution.

**Routing and escalation**
- Capability-aware model selection.
- Harness selection.
- Local-first execution.
- Cloud escalation.
- Cost, latency, and quality constraints.
- Bounded retries and safe fallbacks.

**Validation**
- Acceptance criteria.
- Output validation.
- Independent review when beneficial.
- Evidence-based retry and escalation.
- Final result assembly.

**Security**
- Task-level authorization.
- Permission snapshots.
- Credential delivery coordination.
- Output redaction and audit integration.
- Explicit approval for sensitive actions.

### Exit criteria

- Frankenstein can coordinate a complete task lifecycle.
- Task state and execution ownership are explicit.
- Roles and execution methods are selected based on requirements.
- Retries and escalation are bounded and observable.
- Results are validated before completion.
- Security and project isolation apply across the entire task.
- Execution metrics support efficiency and quality evaluation.

---

## Phase 6 — Harness Integrations

**Status: three adapters implemented and live-validated for their documented scopes; broader lifecycle/security validation remains outstanding.**

Active adapters:
- Codex — implemented; live end-to-end execution validated. Codex App
  Server model/provider discovery, out-of-order RPC handling, cached
  response-envelope handling, and local context metadata enrichment are
  implemented. The current reported model context window is 272,000 tokens;
  maximum context window is 872,000 tokens. Do not confuse these values.
- Hermes — implemented; standalone, coordinator, and real worker-dispatched
  execution validated. Optional Windows detached-supervisor worker-restart
  reattachment also passed target-machine acceptance. Active-model discovery
  reflects the latest successful configuration, not a complete provider
  catalog or proof of every capability.
- Oh My Pi (OMP) — implemented; standalone, coordinator, and real
  worker-dispatched execution validated. Optional Windows detached-supervisor
  launch, completion, durable output, and terminal acknowledgement passed;
  worker-restart reattachment has not been verified and is not a release gate.
  Live model discovery has reported the configured Qwen4 target and a
  69,000-token catalog context window.

Claude Code, Pi, Antigravity, ChatGPT, and Mistral Vibe remain compatibility
targets rather than implemented adapters. OpenCode is excluded.

Managed credential delivery is deliberately disabled for the active adapters
until a trusted, model-isolated delivery mechanism is implemented and
verified. The proposed brokered-operation boundary is documented in
`docs/architecture/SECRET_AND_CREDENTIAL_MANAGEMENT.md`; it is not yet an
implemented capability.

**Remaining work:**
- Continue adapter failure, cancellation, recovery, and compatibility
  validation using generic provider capabilities; do not add harness- or
  platform-specific branches to shared orchestration.
- Implement additional adapters only when their value and security contracts
  justify the work.
- Do not claim general Phase 6 completion while compatibility targets and
  end-to-end validation remain outstanding.


**Objective:** Connect Frankenstein to external execution systems without replacing their native execution loops.

### Compatibility baseline

- Codex.
- Claude Code.
- Pi.
- Antigravity.
- ChatGPT.
- Hermes.
- Oh My Pi (OMP).
- Mistral Vibe.

OpenCode is excluded from the baseline.

### Integration scope

Each adapter should define:

- Availability and capability discovery.
- Supported execution modes.
- Input and context delivery.
- Output and artifact collection.
- Process lifecycle and cancellation.
- Timeout and failure behavior.
- Credential requirements and secure delivery.
- Environment-variable forwarding.
- Permission and approval behavior.
- Token, latency, and usage metrics where available.

### Integration strategy

- Preserve native harness behavior.
- Use common adapter contracts.
- Avoid harness-specific logic leaking into the orchestration core.
- Use RTK and other ecosystem tools where they provide measurable value.
- Support direct model execution when an external harness is unnecessary.
- Keep integrations independently testable.

### Exit criteria

- Each baseline harness has a documented compatibility assessment.
- Implemented adapters pass their integration tests.
- Credentials and permissions are handled safely.
- Execution and result collection are reliable.
- Failures, cancellations, and timeouts are handled consistently.
- Compatibility claims are supported by actual verification.

---

## Phase 7 — Real-World Validation

**Objective:** Validate Frankenstein against real workloads, identify bottlenecks, and improve the complete user experience.

### Initial validation scope

- Frankenstein's own core operator journeys and isolated, repository-contained fixtures.

These workloads evaluate repository understanding, coding, research, orchestration, tool use, and iterative development without relying on any external project.

### Evaluation dimensions

**Quality**
- Correctness.
- Completeness.
- Acceptance-criteria compliance.
- Regression rate.
- User acceptance.

**Efficiency**
- Tokens per successful task.
- Prompt and completion tokens.
- Latency and time to first token.
- Generation throughput.
- Compute consumption.
- API and cloud cost.
- Local versus cloud execution.
- Compression overhead.
- Retries and rework.

**Reliability**
- Task completion rate.
- Failure recovery.
- State consistency.
- Integration stability.
- Security and authorization compliance.

**Usability**
- User effort.
- Number of required decisions.
- Setup complexity.
- Clarity of failures and approvals.
- Ability to focus on outcomes rather than technical details.

### Current implementation status — 2026-12-24

The evaluation infrastructure now includes versioned workload metadata, isolated executable fixture files, deterministic fixture and native-route fingerprints, durable experiment/run/sample/review/decision/promotion records, paired comparisons, bootstrap uncertainty, regression gates, and a foreground native Hermes/OMP executor. The local Control interface includes operation inspection, task/project/worker views, and an authenticated approval queue with explicit approve/reject actions.

The native executor is wired to the configured application harness registry and the existing HarnessExecutionCoordinator. It requires exact route and fixture pins, blocks local project-specific data from cloud routes, enforces a wall-clock limit, requests cancellation and waits for acknowledgement, and persists metrics rather than raw prompts/output. It does not change production routing.

**Not yet verified:** no tests for the newest evaluation/Control changes have been run, and no new Windows live-harness benchmark has been executed. The route example is a configuration template, not evidence that the configured model endpoint is available. Token, CPU/GPU, memory, and TTFT metrics remain unknown unless the adapter supplies validated measurements; cost requires adapter telemetry or an explicitly pinned per-run estimate. Workload semantic acceptance remains human-reviewed; no automated semantic correctness checker is claimed.

**Still required for Phase 7 completion:** run the consolidated Windows verification suite; run representative Hermes and OMP fixtures against the configured local model endpoint; capture human-reviewed quality and complete resource measurements; generate routing feedback from sufficient measured evidence; and execute Windows acceptance for the explicit routing activation/rollback path. Activation is implemented through the durable promotion ledger and is consumed only by task preparation with --use-promoted-routes; it has not yet been exercised on the local Windows runtime.

### Exit criteria

- Representative real-world tasks complete successfully.
- Efficiency improvements are measured against a baseline.
- Quality does not regress due to optimization.
- Local-first and cloud escalation behavior is validated.
- Security boundaries hold across integrated systems.
- User workflows are simpler and require less technical intervention.
- Remaining limitations and priorities are documented.

---

## Cross-phase requirements

These requirements apply throughout development.

### Efficiency

Every subsystem should minimize unnecessary tokens, latency, compute, cost, external calls, and rework. Measure the total task, not isolated components.

### Simplification

Routine technical decisions should be automated. Expose controls and explanations when they provide meaningful user value, not as a substitute for intelligent defaults.

### Quality and reliability

Efficiency improvements must be validated against output quality and task success. Compression, routing, and workflow changes must not silently weaken results.

### Security

Credential isolation, authorization, redaction, project boundaries, and safe failure behavior must be built into subsystem contracts rather than added as an afterthought.

### Reuse

Prefer existing implementations and shared capabilities. Add dependencies and integrations only when their unique value justifies their cost.

### Documentation and evidence

Keep architecture, roadmap, implementation status, and test evidence synchronized. Never report an implementation or verification as complete without evidence.

## Completion definition

Frankenstein is successful when a user can express an intended outcome and the platform can reliably coordinate the necessary context, models, harnesses, tools, and workflows to achieve it with minimal unnecessary cost and user effort.

The system must maximize useful work per unit of resource while preserving quality, correctness, reliability, security, and user control.




### M27.8 routing integration update — 2026-12-20

- [x] Add a planning entry point that consumes only verified inventory capabilities and explicit routing profiles.
- [x] Add a strict bridge from verified capability inventory to routing candidates, with explicit routing profiles for non-discovery metrics.
- [x] Add evidence-backed OMP and Codex model catalog/compatibility providers; [ ] add an equivalent provider for Hermes.
- [ ] Integrate task analysis and task-type/capability extraction with planning.
- [ ] Enforce authorization and trusted project context before atomic READY preparation.
- [ ] Expose an independently managed worker lifecycle and connect CLI run controls.

## M27.8 — Evidence-backed capability inventory

- [x] Add a read-only inventory boundary over registered harness adapters.
- [x] Require explicit model discovery and compatibility providers as a pair.
- [x] Admit only available harnesses and explicitly verified model/harness compatibility.
- [x] Preserve capability evidence levels; only verified capabilities qualify for routing.
- [x] Keep discovery failures isolated and avoid persisting raw exception details.
- [x] Implement OMP discovery through its metadata-only JSON CLI and Codex discovery through the App Server metadata protocol; [ ] implement Hermes discovery.
- [ ] Connect verified inventory to task analysis, role selection, and routing.
- [ ] Complete task authorization and project-isolated context preparation before READY.
- [ ] Wire prepared tasks into a separately managed worker lifecycle.



### Historical milestone notes

The M27.8 entries below are retained as implementation history. Their
unchecked items describe the state at that point and are superseded by the
later M28.10 and Phase 5 status above. Use the authoritative ordered
sequence near the top of this roadmap rather than treating old checkboxes
as current work.

### Latest verified orchestration progress — 2026-12-20

M27.7 atomic execution preparation and M27.8 evidence-backed capability inventory are locally verified. The focused M27.8 tests pass (8/8); the full suite passes (1,161 passed, 18 skipped, 2 expected registry-recovery warnings). The inventory remains a discovery boundary only: real model catalogs, verified harness/model compatibility providers, planning/routing integration, pre-READY authorization/context preparation, and an independent worker lifecycle remain open.


### M27.8 OMP model discovery update — 2026-12-20

- [x] Discover OMP chat models from its machine-readable CLI catalog without sending model prompts.
- [x] Preserve provider-qualified model IDs and catalog-reported context/output limits.
- [x] Verify compatibility only for entries in the latest successful OMP catalog snapshot.
- [x] Keep authentication and live request acceptance explicitly unverified at discovery time.
- [ ] Add equivalent evidence-backed model catalog providers for Codex and Hermes.


### M27.8 Codex model discovery update — 2026-12-20

- [x] Discover the active Codex model provider through `modelProvider/list`.
- [x] Discover picker-visible models through `model/list` without creating a thread or starting a turn.
- [x] Preserve provider identity and model selection IDs; expose only catalog-reported text/image input modalities as verified capability evidence.
- [x] Compose Codex and OMP providers behind one harness-dispatched discovery interface.
- [ ] Verify Codex discovery against the installed CLI and run focused/full test suites.
- [ ] Add equivalent evidence-backed model discovery for Hermes.


### M28.8 OIDC verification closeout — 2026-12-20

- [x] Verify OIDC identity adapter: 15 focused tests passed.
- [x] Verify complete suite: 1,274 passed, 18 skipped, 2 expected project-registry recovery warnings.
- [ ] Review provider-specific claim compatibility before selecting a concrete identity provider.

### M28.9 — OIDC orchestration composition (verified — 2026-12-20)

- [x] Compose the OIDC principal provider with repository-enforced authenticated approvals and the matching orchestration-service gate.
- [x] Keep identity trust inputs deployment-owned; do not infer issuer, audience, JWKS, token source, or session validation from task/project data.
- [x] Align repository authentication freshness with the configured OIDC maximum authentication age.
- [x] Complete the explicit database operation allowlist for task analysis, approval/rejection/revocation, execution preparation, worker claim, inspection, and recovery.
- [x] Add composition and operation-allowlist regression tests.
- [x] Focused verification: **123 passed** across OIDC identity/composition, database-operation allowlist, authorization orchestration, and database-boundary tests.
- [x] Full-suite verification: **1,279 passed, 18 skipped, 2 warnings** in **28.80s** (user-reported, 2026-12-20). The two warnings are expected project-registry backup-recovery warnings.

## M28.10 — Project authorization and trusted execution context (verified — 2026-12-20)

- [x] Define a deployment-owned project access policy/resolver for authenticated principals; authentication alone does not imply project access.
- [x] Resolve project and checkout selectors through the trusted project-location registry; selectors are not trusted paths or authority.
- [x] Add repository-level project authorization preflight to task creation, reads, events, attempts, analysis, planning, execution preparation, retries, and approval/authorization mutations.
- [x] Add project authorization preflight to task-specific worker lease, recovery, heartbeat, release, and finalization operations; reject broad unscoped worker claims, lookups, and bulk lease recovery.
- [x] Add project authorization preflight to direct task-control request, poll, acknowledgement, and resume operations.
- [x] Add opt-in service-level project authorization preflight for task creation and task lookup; reject broad unscoped worker claims/lookups when the resolver is configured.
- [x] Pass an explicitly supplied project authorization resolver through OIDC orchestration composition.
- [x] Bind persisted-task authorization to each repository, worker, and control operation transaction: lock the task row with `SELECT ... FOR UPDATE`, authorize its persisted project/checkout selectors through the deployment resolver, then perform the operation using the same cursor/connection.
- [x] Add and execute opt-in live PostgreSQL integration tests proving the task row remains locked while project authorization runs and denied task transitions leave task state/events unchanged.
- [x] Add and execute live PostgreSQL recovery tests proving concurrent recovery claims grant exactly one owner and expiry-scan races preserve the lease; recovery follows task -> attempt -> lease lock ordering.
- [x] Add and execute concurrent cross-project authorization coverage at the resolver and live PostgreSQL persistence boundaries, including rejected-operation non-mutation under concurrent authorized work.
- [x] Define and review the consistency/freshness contract for external registry, checkout-manifest, principal-provider, and policy state in `docs/architecture/PROJECT_REGISTRY_AND_LOCATIONS.md`.
- [x] Fail closed in the resolver on unknown projects, unregistered checkouts, invalid/unavailable checkout state, stale/expired principals, and policy failures.
- [x] Add focused resolver tests for forged checkout IDs, cross-project location substitution, manifest tampering, policy denial/exception, and authentication freshness.
- [x] Add service-boundary tests proving denied task creation/read and broad worker claims fail before downstream mutation.
- [x] Add deterministic persistence-boundary denial tests and run focused/full suites; live PostgreSQL and full-suite verification are recorded below.

**Security boundary:** service, repository, worker, and control enforcement are opt-in and require the same deployment-owned resolver. For persisted tasks, repository/worker/control operations now lock the task row and authorize its stored project/checkout selectors inside the same PostgreSQL transaction before continuing on that cursor. This closes the database task-row TOCTOU window for cooperating operations. The trusted registry, checkout filesystem/manifest, authenticated-principal provider, and access policy are external to PostgreSQL and are not atomically committed with it; task creation also authorizes its not-yet-persisted request before insertion. The task/attempt/lease recovery lock-order and concurrent-claim tests have been executed successfully. The closeout additions are implemented and locally verified. The concurrent resolver test passes, and the live PostgreSQL project-authorization/worker integration suite passes with 8 tests, including simultaneous authorized and denied cross-project transitions with non-mutation assertions. The external-state consistency/freshness contract is documented and reviewed. The complete suite passes with live PostgreSQL integration enabled: 1,305 passed, 18 skipped, and 2 expected registry-recovery warnings. M28.10 is verified. Project authorization remains opt-in and must not be described as production-ready until deployment supplies and validates its trusted registry, identity, and access-policy integrations. Project authorization remains opt-in and must not be described as production-ready until deployment supplies and validates its trusted registry, identity, and access-policy integrations.


## M28.10 verification closeout — 2026-12-20

- Focused resolver verification: `tests/test_project_authorization.py` —
  **12 passed**.
- Focused live PostgreSQL project-authorization and worker integration:
  **8 passed in 3.77s** with `FRANKENSTEIN_POSTGRES_INTEGRATION=1`.
- Added and verified concurrent cross-project resolver decisions and a live
  PostgreSQL race in which an authorized task transition succeeds while a
  denied project's task remains READY/version 0 with no event rows.
- Added and reviewed the external-state consistency/freshness contract for
  registry, checkout filesystem/manifest, authenticated principal provider,
  and deployment policy.
- The first full-suite run exposed a Windows cross-process lock-file flush
  race in project-location storage. The lock implementation was corrected;
  the dedicated concurrency regression passed **10 consecutive runs**.
- Final user-reported full suite with live PostgreSQL enabled:
  **1,305 passed, 18 skipped, 2 expected warnings in 35.30s**.
- M28.10 implementation and verification are complete. Deployment-specific
  trust configuration remains required; this is not a claim of universal
  production readiness.


## M28.23 — Windows Task Scheduler worker integration (verified — 2026-12-21)

- [x] Register a same-user, current-user-logon scheduled task with an interactive token and no stored password.
- [x] Configure same-user logon startup and verify scheduled installation/start on the target Windows machine.
- [x] Verify sustained worker operation: status reported RUNNING, a live PID, fresh heartbeat, ready/accepting-work health, four initial cycles, and no service errors.
- [x] Verify graceful shutdown through `frank worker stop`: the worker reached STOPPED, reported `can_exit: true`, had no active executions, and exposed shutdown-requested health.
- [x] Verify scheduled-task uninstall.
- Focused automated verification: **54 passed, 2 skipped** across scheduler, worker control/host/status, and CLI tests; subsequent CLI verification: **31 passed**.
- Target-machine verification was user-reported on Windows (2026-12-21). The worker completed **46 cycles** before the graceful stop; all reported error counters were zero.
- M28.23 is complete. The adapter provides same-user Windows Task Scheduler lifecycle integration; this does not establish deployment recovery correctness or external identity attestation.

**Complete:** M28.24 — deployment recovery validation (verified on Windows, 2026-12-21)

**Objective:** prove that a worker deployment recovers durable orchestration
and native execution state safely after an unexpected worker-process exit.

- [x] Replace ineffective RestartOnFailure-only supervision with a repeating
  one-minute time-trigger watchdog; preserve single-instance behavior with
  IgnoreNew and disable the task on graceful stop / re-enable on explicit
  start.
- [x] Verify the watchdog relaunches the worker after abnormal exit using
  the same worker identity and deployment policy, with a new PID and fresh
  heartbeat and no overlapping worker.
- [x] Verify startup recovery runs before new task dispatch and reattaches
  only to an existing execution whose persisted adapter identity is valid.
- [x] Verify recovered work is never restarted through a new adapter
  `start` call; preserve task, attempt, native process, manifest, and session
  identity.
- [x] Verify PostgreSQL lease expiry/reclaim and concurrent recovery claims:
  expired execution leases are retained, existing Codex work is reclaimed
  without new dispatch, and concurrent claims grant one owner.
- [x] Verify terminal-state reconciliation and task/attempt finalization
  against durable Codex turn-completion evidence.
- [x] Verify unsupported adapters (currently Hermes/OMP process adapters)
  remain fail-closed and are not redispatched after restart.
- [x] Verify recovery failure/deferred-recovery state is observable and stale
  recovery errors clear after successful reattachment or a clean terminal scan.
- [x] Run focused recovery regressions and the opt-in live PostgreSQL worker
  integration suite; user-reported full suite: **1,414 passed, 34 skipped,
  2 expected project-registry recovery warnings**.
- [x] Run a controlled target-Windows abnormal-exit/restart exercise; verify
  a replacement PID, fresh heartbeat, same worker ID, no overlapping worker,
  and successful graceful-stop / explicit-start watchdog control.
- **Evidence limitation:** after worker restart, Codex's durable
  `turn.completed` event proved successful turn completion, but the original
  native process exit code could not be recovered. The manifest records
  `native_exit_confirmed: false` and `return_code: null`; the system does not
  fabricate native-exit confirmation. This is a documented limitation, not
  a reason to redispatch or discard the verified task result.


## M28.12 — End-to-end task preparation CLI (implemented; full-suite covered 2026-12-20)

- [x] Add strict, versioned JSON configuration for role definitions and per-target routing profiles; reject duplicate keys/roles/targets, unknown fields, incomplete measurements, and non-finite metrics.
- [x] Keep the checked-in planning configuration intentionally empty. Operators must add reviewed roles and measured quality/latency/cost/locality values; no routing benchmark data is fabricated.
- [x] Add `frank task targets` for lazy verified harness/model discovery, including verified capabilities and bounded diagnostics; target discovery does not require PostgreSQL task storage.
- [x] Extend `frank task submit` to preserve structured intended outcome, explicit requirements, acceptance criteria, and user constraints.
- [x] Add `frank task prepare` as an explicit human-approved workflow using the conservative `ExplicitTaskAnalyzer`, configured roles/profiles, verified capability discovery, and atomic queue preparation.
- [x] Validate project-scoped context through the registered project/checkout runtime before analysis state mutation and revalidate it before queue preparation; worker dispatch continues to rebuild context independently.
- [x] Preflight role and route availability before changing task state; validate approver identity and explicit approval values before analysis.
- [x] Document configuration, commands, routing measurement requirements, and current interruption/resume boundary in `docs/architecture/TASK_PREPARATION_WORKFLOW.md`.
- [x] User-reported full suite after this implementation: 1,349 passed, 18 skipped, 2 expected project-registry recovery warnings. This was the normal full-suite run; it does not replace opt-in live PostgreSQL integration verification.
- **Boundary:** preparation queues a `READY` attempt only. It does not dispatch a harness, authorize execution, start the worker service, or claim that interrupted multi-step CLI preparation automatically resumes.


## M28.25 — Task artifact CLI retrieval

- [x] Add metadata-only `frank task artifacts TASK_ID ATTEMPT_ID` listing.
- [x] Add single-artifact `frank task artifact TASK_ID ATTEMPT_ID ARTIFACT_ID --output PATH` export.
- [x] Route both operations through task-authorized orchestration service methods and the repository's independent project-authorization checks.
- [x] Refuse existing destinations; require an existing, non-symlinked/non-redirected parent directory and create files exclusively.
- [x] Add CLI parser, service-boundary, byte-integrity handoff, overwrite, and symlink-parent regression tests.
- [x] Update the artifact architecture contract and roadmap in the same implementation batch.
- **Boundary:** CLI export does not bypass artifact collection policy. Without a deployment-injected, verified format-aware artifact redactor, collection remains blocked and there are no artifact bytes to retrieve.
- **Verification:** Windows focused CLI and artifact suites passed (123 passed, 2 skipped).


## M28.26 — Artifact redactor application composition

- [x] Expose an optional deployment-owned `artifact_redactor` argument on `create_application()`.
- [x] Pass the supplied implementation to the shared `HarnessExecutionCoordinator`; its existing capability validation rejects objects without `redact_artifact`.
- [x] Add a composition regression test proving the exact trusted instance reaches the coordinator without executing it.
- [x] Document the injection seam and explicitly retain fail-closed behavior when no redactor is supplied.
- **Not included:** no generic pass-through, text-only, or format-agnostic binary redactor is provided. A real implementation must be selected and validated for supported artifact formats before collection can be enabled.
- **Verification:** Windows focused application-composition and artifact suites passed (73 passed, 2 skipped).


## M28.27 — Execution-scoped managed-secret artifact redaction

- [x] Keep the execution's managed-secret redactor alive until terminal artifact collection finishes; do not clear it immediately after terminal text-output persistence.
- [x] Apply managed-secret scrubbing before the deployment-owned format-aware artifact redactor for strict UTF-8 `text/plain` artifacts.
- [x] Re-identify the scrubbed intermediate bytes before format-aware verification and final persistence.
- [x] Fail closed for credentialed binary, structured, non-UTF-8, or unsupported media types; do not attempt generic binary replacement.
- [x] Clear the execution-scoped secret redactor after artifact collection, including failed collection and output-persistence failure paths.
- [x] Persist a managed-secret-redaction-required marker and block credentialed artifact collection after worker restart when the in-memory redactor cannot be reattached.
- [x] Add regression coverage for secret removal, terminal cleanup, and binary rejection; update the artifact security contract.
- **Boundary:** This does not enable generic credentialed PDF/archive/image redaction. Such formats require a deployment implementation that can safely process and verify their format while handling managed secrets.
- **Verification:** Windows focused artifact/execution suite passed **82 passed, 2 skipped** (user-reported, 2026-12-22).


## M28.28 — Bounded credential-aware JSON artifact redaction

- [x] Add structural redaction for `application/json` and `+json` media types; redact every JSON string value and object key before deployment-specific artifact redaction.
- [x] Reject duplicate keys, post-redaction key collisions, non-finite values, invalid UTF-8, oversized JSON, excessive nesting, and excessive node counts.
- [x] Re-serialize and re-identify transformed JSON bytes before the deployment redactor; retain the existing verified-result and final hash checks.
- [x] Add bounded XML redaction for `application/xml`, `text/xml`, and `+xml`; forbid DTDs, entities, and external resources, and scrub text/tail nodes plus attribute values.
- [x] Reject comments, processing instructions, secret-bearing element/attribute names, malformed UTF-8/XML, and excessive XML size/depth/node counts.
- [x] Add contract tests for nested values/keys, malformed and ambiguous JSON, key collisions, media-type suffixes, size/depth limits, and coordinator integration.
- [x] Update the artifact security contract.
- **Boundary:** JSON/XML formatting and insignificant whitespace may change because content is parsed and serialized. XML comments and processing instructions are unsupported; secret-bearing XML names fail closed. PDF, archive, image, and generic binary redaction remain disabled.
- **Verification:** Windows focused artifact/execution/context suites passed **91 passed, 2 skipped** (user-reported, 2026-12-22).


## M28.29 — Bounded credential-aware XML artifact redaction

- [x] Add `defusedxml` as a parser dependency and enable XML redaction for `application/xml`, `text/xml`, and `+xml` media types.
- [x] Forbid DTD declarations, entity expansion, and external resource access at parser level.
- [x] Redact element text, tail text, and attribute values; fail closed if a managed secret would alter an element or attribute name.
- [x] Reject comments and processing instructions rather than silently dropping potentially sensitive content.
- [x] Enforce strict UTF-8, a 5 MiB input cap, 64-level nesting, and 250,000 element/attribute structural nodes.
- [x] Re-serialize and re-identify transformed XML before the deployment redactor; preserve final verified-redactor and hash checks.
- [x] Add regression coverage for text/attribute redaction, DTD/entity/external-resource rejection, malformed input, comments/PIs, name redaction, size/depth limits, and `+xml` media types.
- [x] Update the artifact architecture contract.
- **Boundary:** XML formatting, namespace prefixes, and declaration details may change. Comments and processing instructions are rejected. Binary, PDF, archive, and image formats remain blocked for managed-secret executions.
- **Verification:** Windows focused artifact/execution/context suites passed **104 passed, 2 skipped** (user-reported, 2026-12-22).


## M28.30 — Case-insensitive artifact media-type dispatch

- [x] Normalize validated artifact media types for credential-aware format dispatch; MIME media type tokens are case-insensitive.
- [x] Preserve the originally declared media type in artifact metadata while applying normalized matching only at the redaction boundary.
- [x] Add regression coverage for mixed-case plain-text, JSON, vendor JSON, XML, and vendor XML media types.
- [x] Update the artifact security contract.
- **Boundary:** Media-type parameters remain outside the current artifact metadata grammar; unsupported types continue to fail closed.
- **Verification:** Windows focused media-type and artifact suites passed **109 passed, 2 skipped** (user-reported, 2026-12-22).


## M28.31 — Harness output-sink redaction regression tests

- [x] Exercise the shared one-shot process-adapter output sink with managed secrets split across independent byte reads.
- [x] Exercise the Codex JSONL event sink with managed secrets split across independent byte reads.
- [x] Verify only redacted bytes reach durable output files and the redactor is finalized.
- [x] Inject failures after partial output and verify the complete capture is discarded, streams are closed, and redaction state is aborted.
- [x] Document the distinction between redactor unit tests and persistence-boundary verification.
- **Boundary:** This verifies capture sinks using injected execution-scoped redactors; it does not enable raw managed-credential delivery to Codex, Hermes, or Oh My Pi.
- **Verification:** Windows focused output-sink, credential-redaction, execution-boundary, and artifact suites passed **135 passed, 2 skipped** (user-reported, 2026-12-22).


## M28.32 — Trusted credential-operation broker architecture

- [x] Define a model-isolated broker boundary that keeps raw managed credentials out of harness processes, prompts, stdin, environment variables, and files.
- [x] Specify trusted operation registration, strict argument/result schemas, operation-specific authorization, bounded execution, safe errors, and audit requirements.
- [x] Define the Windows-first local IPC and process-identity requirements without introducing a network listener or generic credential proxy.
- [x] Identify the security gates and evidence required before enabling any managed-credential operation.
- **Boundary:** Architecture only. No broker, operation handler, credential delivery, or harness enablement is implemented by this milestone. A concrete first operation must be selected and reviewed before implementation.


## M28.33 — Select first trusted broker operation

- [x] Select a concrete read-only operation grounded in the GitHub-backed development workflow: `github.repository.read_metadata.v1`.
- [x] Bind the repository and credential reference to trusted project configuration; keep all model-supplied routing and authentication fields out of the request.
- [x] Specify the fixed HTTPS endpoint, strict empty input schema, allowlisted metadata result, bounded response, safe errors, and audit requirements.
- [x] Define operation-specific authorization and negative test requirements.
- [x] Preserve the rule that the operation is not exposed to harnesses before trusted orchestrator mediation and Windows IPC/process-identity verification.
- **Boundary:** Operation contract selected; handler, broker runtime, IPC bridge, and harness tool exposure are not implemented. Next: implement the internal trusted handler and its isolated tests without registering it as a model-callable harness tool.


## M28.34 — Internal GitHub metadata broker handler

- [x] Implement the fixed-purpose internal handler with trusted project/repository/credential binding.
- [x] Compose existing authorization-first credential resolution with a short-lived broker-owned lease.
- [x] Add a dedicated hash-chained `credential.broker_operation` audit event type and schema support.
- [x] Enforce fixed HTTPS GET, no redirects, fixed headers, timeout, bounded response, strict UTF-8/JSON, duplicate-key rejection, repository identity validation, and allowlisted output.
- [x] Reject secret-bearing output and sanitize provider/credential failures.
- [x] Add focused tests for authorization denial, audit barrier, argument injection, project binding, response validation, size limits, and secret leakage.
- **Boundary:** Internal handler only. No harness tool registration, broker IPC, or model-callable endpoint.
- **Verification:** Windows focused broker/audit/resolver suite: **118 passed, 1 skipped** (user-reported, 2026-12-22).


## M28.35 — Versioned credential broker protocol framing

- [x] Define transport-independent version-1 request and response envelopes with exact field sets.
- [x] Bind each request to a canonical request ID and namespaced operation ID; keep execution, task, project, requester, harness, and credential identity out of the wire envelope.
- [x] Enforce strict UTF-8 JSON, duplicate-key rejection, finite JSON values, exact protocol version, unknown-field rejection, and bounded frame sizes (16 KiB request / 64 KiB response).
- [x] Add round-trip and malformed-frame tests for duplicate fields, unknown fields, invalid identities, invalid encodings, non-finite values, response-shape errors, and size limits.
- [x] Update the broker architecture and roadmap with the protocol contract and explicit trust limitations.
- **Boundary:** Framing only. No peer authentication, Windows named pipe, trusted orchestrator bridge, operation registry/dispatcher, listener, or harness tool is implemented. The transport must derive identity from authenticated trusted state, never from message arguments. Managed credential delivery remains disabled.
- **Verification:** Windows focused broker/protocol/audit/resolver suite: **134 passed, 1 skipped** (user-reported, 2026-12-22).


## M28.36 — Immutable trusted broker registry and dispatcher

- [x] Add an application-composed registry that snapshots explicit trusted operation registrations and rejects duplicate/invalid IDs or handlers without the required execution interface.
- [x] Make the registry immutable after construction; expose exact-ID lookup and a read-only sorted ID view only.
- [x] Add a transport-independent dispatcher that accepts a protocol request and a separate trusted execution context.
- [x] Ensure execution/project/task/requester/role/harness identity is never sourced from request arguments; unknown operations fail without invoking a handler.
- [x] Map handler failures to stable non-sensitive errors and reject malformed/non-JSON results.
- [x] Add tests for registry immutability, duplicate registration, unknown operations, trusted context separation, exception sanitization, and invalid results.
- [x] Update broker architecture and roadmap.
- **Boundary:** In-process trusted component only. No IPC listener, peer authentication, bridge, application runtime wiring, default GitHub operation registration, or harness exposure. The registry constructor is for trusted application composition only.
- **Verification:** Windows focused broker/dispatcher/protocol/GitHub/audit/resolver suite: **146 passed, 1 skipped** (user-reported, 2026-12-22).


## M28.37 — Persisted broker execution-context binding

- [x] Add a trusted context factory that accepts only task/attempt selectors and a service identity fixed at composition time.
- [x] Resolve execution ID from the persisted native dispatch record; resolve project, role, harness, and task identity from authoritative task/attempt state.
- [x] Require the task to be EXECUTING, the selected attempt to remain current and active, and dispatch state to be confirmed as `started`.
- [x] Reject missing execution IDs, stale attempts, ambiguous/starting dispatches, and incomplete persisted identity.
- [x] Add regression tests for valid binding, immutable context, stale/missing state, and rejected caller identity overrides.
- [x] Document the remaining authenticated-peer and operation-authorization requirements.
- **Boundary:** Context binding only. It does not authenticate a process, authorize broker operations, create an IPC endpoint, or expose the broker to harnesses. The future bridge must authenticate the peer before requesting a context.
- **Verification:** Windows focused broker/context/dispatcher/protocol/GitHub/audit/resolver suite: **160 passed, 1 skipped** (user-reported, 2026-12-22).


## M28.38 — Atomic broker execution identity snapshot

- [x] Add a repository operation that reads the task and selected attempt in one joined database statement.
- [x] Require the broker context factory to use that atomic snapshot API rather than independently reading task and attempt collections.
- [x] Require the selected attempt to be RUNNING, current, and backed by a confirmed native dispatch record.
- [x] Fail closed on repository snapshot errors and missing/stale task or attempt state.
- [x] Add factory regression coverage for atomic snapshot use and rejection of queued, terminal, or ambiguous attempts.
- [x] Update broker architecture and roadmap.
- **Boundary:** This closes an inconsistent-read gap in execution identity binding. It does not make authorization and dispatch atomic with the later broker operation, authenticate an IPC peer, or replace the bridge's required immediate pre-operation revalidation.
- **Verification:** Windows focused broker/context/dispatcher/protocol/GitHub/audit/resolver suite: **160 passed, 1 skipped** (user-reported, 2026-12-22).


## M28.39 — Trusted broker invocation composition

- [x] Add an immutable in-process invocation service that composes the persisted execution-context factory with the immutable operation dispatcher.
- [x] Require every invocation to obtain one atomic task/attempt snapshot before dispatch.
- [x] Treat task and attempt identifiers only as selectors; keep execution, project, requester, role, and harness identity sourced from trusted composition and persisted state.
- [x] Map stale, missing, inactive, or ambiguous execution state to a stable safe response without invoking the operation handler.
- [x] Add tests for successful binding, rejected selectors, inactive attempts, immutability, and validated request requirements.
- [x] Document the service's trust assumptions and explicit non-IPC boundary.
- **Boundary:** In-process composition only. This service does not authenticate a process, create a Windows pipe, or prove harness isolation. Only a future authenticated orchestrator-side bridge may call it. No harness registration or managed credential delivery is enabled.
- **Verification:** Windows focused broker/service/context/dispatcher/protocol/GitHub/audit/resolver suite: **165 passed, 1 skipped** (user-reported, 2026-12-22).

## M28.40 — Windows broker process-isolation design

- [x] Inspect the actual Windows worker launch, Task Scheduler identity, and native harness subprocess topology.
- [x] Record that the worker and native harnesses currently share the interactive user's token; a user-SID-only named-pipe ACL cannot distinguish them.
- [x] Explicitly reject pipe-name secrecy, caller-supplied PIDs/identity, process names, command lines, and same-user ACLs as sufficient peer authentication.
- [x] Define a per-execution AppContainer package identity, worker-owned Job Object, suspended-process assignment, non-breakaway policy, token inspection, and execution-scoped pipe ACL as the preferred Windows design candidate.
- [x] Define a dedicated low-privilege Windows account/service identity as fallback if AppContainer compatibility is insufficient.
- [x] Preserve the no-listener/no-harness-registration/no-managed-credential-delivery gate until the Windows security and compatibility spike passes.
- [x] Update the broker architecture and roadmap with the process-isolation decision and its limitations.
- **Boundary:** Design only. No Windows token manipulation, Job Object, pipe listener, IPC bridge, harness tool, or credential exposure is implemented. The AppContainer design remains a candidate pending target-machine validation.
- **Verification:** Documentation and repository-topology review only; no Windows runtime security claim or test result is asserted.

## M28.41 — Windows AppContainer and Job Object compatibility probe

- [x] Add an opt-in, standard-library-only Windows diagnostic that creates a unique temporary AppContainer profile with no capabilities.
- [x] Launch only the harmless Windows `whoami.exe` probe process suspended with `PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES`.
- [x] Configure a Job Object with kill-on-job-close and no breakaway flags; assign the process before resuming it.
- [x] Inspect the actual process token and verify AppContainer state and exact package-SID equality with the profile created for this run.
- [x] Verify Job Object membership, process completion, exit status, and temporary-profile cleanup; emit structured JSON and fail nonzero on any failed check.
- [x] Document the diagnostic command, scope, cleanup requirements, and explicit limits; update the broker architecture and roadmap.
- **Boundary:** Diagnostic only. It does not launch a harness, grant capabilities, test helper processes or named-pipe ACLs, create a broker listener, register harness tools, or enable managed credential delivery.
- **Verification:** Target Windows run passed all checks: suspended AppContainer creation, pre-resume assignment and membership in the expected Job Object, kill-on-close/no-breakaway configuration, actual AppContainer token state, exact package-SID equality, successful `whoami.exe` exit, and temporary profile cleanup (`passed: true`, no errors; user-reported 2026-12-22). Earlier runs exposed and resolved token-information buffer sizing and the unnecessary `whoami.exe /all` access requirement. This validates only the primitive launch/token/job sequence; AppContainer harness compatibility and pipe ACL isolation remain unproven.



## M28.42 — Windows named-pipe AppContainer peer-isolation probe

- [x] Add an opt-in Windows diagnostic that creates a uniquely named local named pipe with a protected DACL granting the current user SID and one temporary AppContainer package SID.
- [x] Compile a minimal temporary pipe client and grant that package SID read/execute access only to its temporary directory.
- [x] Launch the AppContainer client suspended, assign it to a kill-on-job-close Job Object, then resume it.
- [x] Verify a successful AppContainer pipe connection on the target Windows machine.
- [x] Verify the server-observed client PID, actual AppContainer token/package SID, and membership in the expected Job Object.
- [x] Connect a separate same-user non-AppContainer process and verify the trusted server rejects and disconnects it before parsing or dispatching any request. Its initial pipe open is expected to succeed under the user-SID ACE.
- [x] Bound waits, terminate test processes, close handles, and remove the temporary client directory and AppContainer profile on all cleanup paths.
- [x] Document the diagnostic command, prerequisites, cleanup behavior, scope, and limitations.
- **Implementation:** `scripts/windows_named_pipe_acl_probe.py`. Requires Windows PowerShell 5.1 and `icacls.exe`; no third-party Python dependencies.
- **Boundary:** Peer-identity diagnostic only. No production listener, task binding, operation dispatch, harness compatibility approval, or managed credential delivery.
- **Target-machine verification:** Passed. AppContainer client connected; server-observed PID matched the launched process; actual token was AppContainer; token package SID exactly matched the temporary profile/pipe ACL; process belonged to the expected Job Object. A separate same-user process connected at the pipe layer, was verified as non-AppContainer with no package SID and outside the expected Job Object, then was disconnected before request dispatch. Both clients exited cleanly; temporary profile and client files were removed. User-provided probe output reported `passed: true` with no errors.
- **Historical diagnosis:** Package-SID-only DACL returned WinError 5. The `LOCAL\\` namespace experiment returned WinError 2 in this full-trust-server-to-AppContainer-client topology. The working probe uses the ordinary local pipe path and the dual-principal user-SID/package-SID DACL; peer authentication is performed by server-side token and Job Object checks, not by assuming the DACL rejects all same-user processes.

## M28.43 — Real-harness AppContainer compatibility gate

- [x] Record M28.42 target-machine evidence and distinguish the verified IPC peer-identity primitive from production broker IPC.
- [x] Inventory the existing Hermes, Oh My Pi, and shared process-adapter launch contracts and identify the unverified dependencies: command shim/runtime, user configuration, project working directory, environment, network, and helper processes.
- [x] Define a fail-closed compatibility sequence that starts with a no-credential version/diagnostic command in a disposable AppContainer and kill-on-close Job Object.
- [x] Record command identities, versions, binary metadata, Authenticode status, and installation ACLs: Hermes is a native, unsigned 115,311-byte launcher at `%LOCALAPPDATA%\\hermes\\bin\\hermes.exe` (Agent 1.0.2, Git install, Python 3.14.9); OMP is a native, validly signed 336,769,792-byte executable at `%LOCALAPPDATA%\\omp\\omp.exe` (19.8.6.0; signer Stencil Labs, Inc.). Both executable paths and parent directories grant RX to `CodexSandboxUsers`, not to the disposable AppContainer package SID. Hermes `hermes.exe` has a protected DACL granting full access only to its owner, SYSTEM, and Administrators. Hermes and OMP installation directories grant inherited RX to `CodexSandboxUsers`; this principal is not evidence of AppContainer access. Hermes is a Git/Python/Node source installation with a broad runtime tree; actual runtime dependencies and helper behavior remain unverified.
- [x] Add an opt-in real-harness AppContainer diagnostic for Hermes and OMP: separate disposable zero-capability profiles, minimal explicit environment, suspended launch assigned to kill-on-close Job Objects before resume, actual package-token verification, exit status, sampled Job process IDs/images, and profile cleanup. It invokes only `--version`; it does not inherit user environment variables or credentials and makes no ACL changes.
- [x] Run the initial diagnostic on the target Windows machine and record the result: both Hermes and OMP failed at `CreateProcessW` with WinError 203 before process creation; both disposable profiles were deleted. This was traced to a malformed diagnostic environment block (embedded-NUL truncation in `ctypes.create_unicode_buffer(initial_string)`), not a harness access-denied result.
- [x] Correct environment-block construction using sorted explicit UTF-16 code units and add a regression test for all three variables plus the double-NUL terminator.
- [x] Re-run the corrected diagnostic at commit `7246958`: both harnesses still failed at `CreateProcessW` with WinError 203; profiles were deleted. The corrected UTF-16 environment block is present locally, so the cause remains unresolved.
- [x] Add a Windows-owned `System32\\whoami.exe` control launch using the same AppContainer attribute and Job Object policy.
- [x] Record that the full control also fails with WinError 203, proving the failure is shared and occurs before process creation.
- [x] Add staged controls that reproduce the passing primitive launch inputs, then add the explicit environment block, then the explicit working directory; skip harness launches unless the full control succeeds.
- [x] Run staged controls on the target Windows machine: `control_baseline` passed with token and Job verification; `control_environment` failed with WinError 203; the full control failed too. This isolates the failure to the explicit environment block.
- [x] Replace raw `c_uint16` storage with a native `ctypes.c_wchar` array populated character-by-character, and strengthen the regression test to assert two-byte wchar storage and the exact double-NUL-terminated block.
- [x] Re-run after the native-wchar correction: baseline still passed, but the explicit environment control continued to fail with WinError 203; this candidate correction did not resolve the failure.
- [x] Add independent controls for an explicit empty environment block, a single `SYSTEMROOT` entry, and the complete three-variable block, all without an explicit working directory; retain the full control with working directory as the final stage.
- [x] Run the environment decomposition: the empty, single-entry, and three-variable blocks all fail with WinError 203, while inherited environment succeeds. This rules out individual variable values and the working directory.
- [x] Identify the missing AppContainer environment contract from Microsoft documentation: explicit child environments replace inheritance, while AppContainer processes require profile-specific `LOCALAPPDATA` and redirected `TEMP`/`TMP` values.
- [x] Update the diagnostic to obtain the profile folder via `GetAppContainerFolderPath` and build a minimal environment containing `LOCALAPPDATA`, `TEMP`, `TMP`, `PATH`, `SYSTEMROOT`, and `WINDIR`; keep the already-resolved empty/single-entry cases in unit tests rather than repeating noisy runtime controls.
- [x] Run the profile-aware environment diagnostic on the target Windows machine: inherited baseline, profile-aware explicit environment, and full control with explicit working directory all passed; each verified the AppContainer package SID and Job Object membership, exited successfully, and deleted its profile.
- [x] Re-run the harness diagnostic: OMP 19.8.6 launched in its zero-capability AppContainer, verified token and Job membership, emitted its version, and exited 0. Hermes launched with verified token and Job membership but exited 1 with a console launcher error, `Fatal error in launcher: Failed to open executable`. Both profiles were deleted. The short sample observed only each harness parent; no claim about longer-running helper behavior is made. No ACLs or capabilities were changed.
- [x] Compare Hermes outside AppContainer: the same `%LOCALAPPDATA%\\hermes\\bin\\hermes.exe --version` reports Hermes Agent 1.0.2, Git install, Python 3.14.9, and OpenAI SDK 2.54.0, exiting 0. The installation works in the normal user context; the AppContainer-only exit 1 remains unresolved.
- [x] Close the Hermes AppContainer investigation without further ACL or tracing experiments. The read-only static inspection confirms the x64 launcher, referenced Python 3.14.9 interpreter, and Python entry-point file exist; it does not explain the launcher failure. Target-machine evidence remains: OMP 19.8.6 `--version` succeeds in a zero-capability AppContainer; Hermes Agent 1.0.2 starts with the expected AppContainer token and Job Object membership but exits 1 with `Fatal error in launcher: Failed to open executable`. Hermes works outside AppContainer. The narrowly scoped runtime ACL experiment allowed bundled Python to run but did not fix the Hermes launcher; all temporary grants used by the bounded experiment were removed. The user inspected the Hermes ancestor directory and found no explicit ACE for the temporary package SID. Do not repeat ACL grants, ancestor traversal changes, Process Monitor requests, or compatibility diagnostics for this issue.
- [x] Record the compatibility decision: OMP is **conditionally compatible for the verified version-command launch only**; normal task execution, filesystem/project access, networking, MCP/tools, helper-process behavior, and production broker mediation remain unverified. Hermes is **not AppContainer-compatible on current evidence** and must not be launched inside this boundary.
- [x] Select the next security direction: retain AppContainer as the candidate boundary for harnesses that pass their own complete compatibility gate; evaluate a separate dedicated low-privilege Windows account/service identity for Hermes. Do not weaken the boundary or enable production IPC/harness registration/managed credential delivery for an unsupported harness.
- [ ] Design and validate the dedicated low-privilege Windows identity/service boundary for unsupported harnesses. Keep the broker disabled until orchestrator mediation, peer authentication, process-tree containment, operation authorization, output redaction, cancellation/recovery, and representative end-to-end tests pass.
- **Architecture:** `docs/architecture/TRUSTED_CREDENTIAL_OPERATION_BROKER.md` §6.8.
- **Current adapter baseline:** `integrations/process_adapter.py` uses ordinary `subprocess.Popen`; Hermes and Oh My Pi adapters are one-shot command wrappers. No AppContainer launch integration is enabled.
- **Security gate:** No production listener, harness credential channel, or managed credential delivery until the applicable process boundary and end-to-end gates are verified.


## M28.44 — Windows restricted-token harness boundary feasibility

- [x] Close M28.43 and record the Hermes AppContainer rejection; do not repeat its ACL, tracing, or compatibility diagnostics.
- [x] Define a Windows restricted-primary-token fallback candidate: disable the trusted worker service SID in the harness token, add a per-execution restricting SID, keep the broker pipe ACL exclusive to the worker service SID, and grant project access only to the restricting SID.
- [x] Specify fail-closed process creation: create suspended, verify the actual process token, assign to a kill-on-close Job Object before resume, and reject ordinary-launch fallback.
- [x] Document token/access-check requirements, same-user negative tests, cleanup boundaries, and production enablement gates in `docs/architecture/WINDOWS_RESTRICTED_TOKEN_HARNESS_BOUNDARY.md`.
- [x] Inspect the current worker deployment: `WindowsTaskScheduler` launches `frank worker run --persistent` under the current user's interactive logon token. It does not create a Windows service SID; worker IDs and task names are not security principals.
- [x] Record the required trusted-host prerequisite: a dedicated SCM service under a least-privilege virtual service account with an enabled service SID. Preserve Task Scheduler as a lower-trust mode and do not silently convert it.
- [x] Specify SCM lifecycle integration with the existing `ApplicationRuntime`, `WorkerService`, and `WorkerHost`, plus service installation and identity-verification gates, in `docs/architecture/WINDOWS_WORKER_SERVICE_IDENTITY.md`.
- [x] Select and implement the in-process pywin32 SCM lifecycle host as the optional `windows-service` extra. It delegates to the existing `ApplicationRuntime`, `WorkerService`, and `WorkerHost`; its strict versioned config uses explicit machine-wide paths and the SCM stop callback only signals graceful drain.
- [x] Implement the side-effect-free machine-wide provisioning layout/manifest in `integrations/windows_service_provisioning.py`, with explicit virtual-account/ACL/credential intent and rejection of unsafe roots. No directories, ACLs, credentials, or services are changed.
- [ ] Implement the administrator-approved service installer and machine-wide provisioning: virtual service account, enabled service SID, protected configuration/policy, service-accessible credential provisioning, project registry/resource roots, approved harness binaries and narrowly scoped checkout access. Do not install until this profile/credential migration gate is complete.
- [x] Add `scripts/windows_worker_token_identity.py`, a read-only current-process token report covering user SID, enabled/deny-only groups, restricted SIDs, integrity SID, service SIDs, and privileges. It makes no process, ACL, account, or service changes.
- [x] Run the token diagnostic once in the current Task Scheduler/interactive worker context (2026-12-22): no service SIDs, no restricted SIDs, Medium integrity, and Administrators deny-only. This confirms the expected interactive-token deployment; do not repeat until an SCM service exists.
- [ ] Implement one opt-in, no-credential Windows primitive probe for restricted-token semantics, broker-pipe denial, restricting-SID filesystem access, and Job Object membership. Use only disposable resources; do not modify persistent user/repository/harness ACLs.
- [ ] Run the primitive probe on the target Windows machine. Reject the candidate if the broker pipe or user-SID-only test resource is accessible to the restricted harness.
- [ ] Only after the primitive passes, test a harmless real-harness version command under the restricted token. This does not enable production broker IPC or credential delivery.
- **Architecture:** `docs/architecture/TRUSTED_CREDENTIAL_OPERATION_BROKER.md` §6.9.
- **Security gate:** Production broker IPC, harness operation registration, and managed credential delivery remain disabled until the full end-to-end enablement gates pass.


- **SCM host test evidence:** Focused SCM configuration/host, worker-host, and worker-service suites: **35 passed, 1 skipped in 1.65s** (user-reported, 2026-12-22). This is unit-level lifecycle/configuration evidence only; no SCM installation or service-token claim is made.

**M28.45 — Windows service provisioning layout: first slice verified.** The user-reported focused run `pytest tests/test_windows_service_provisioning.py tests/test_windows_scm_service.py -q` completed with 13 passed and 2 skipped. This verifies the side-effect-free machine-wide layout contract and existing SCM host regressions only. No directories or ACLs were provisioned, and no SCM service was installed or started. The next implementation gate is a separately authorized, fail-closed privileged installer with ACL read-back, virtual-account/service-SID configuration, recovery settings, and transaction-safe rollback; do not enable broker IPC or managed credential delivery as part of provisioning.

**M28.46 — Windows provisioning plan: implementation slice complete; machine installer blocked.** `WindowsServiceProvisioningPlan` now defines parent-before-child machine directory creation order and protected per-directory ACL intent: SYSTEM, Administrators, and the virtual service account; full control for private data and service read/execute for installed binaries; no interactive-user or harness-writable grant. The plan remains side-effect-free and explicitly disables service installation. The actual installer is blocked on a verified pywin32 service packaging/registration contract, ACL apply/read-back backend, SCM service SID and recovery configuration, durable rollback journal, and service-profile/credential provisioning. No claim of live Windows ACL or SCM verification is made.

**M28.46 verification update (user-reported, 2026-12-22):** `pytest tests/test_windows_service_provisioning.py tests/test_windows_scm_service.py -q` completed with **14 passed, 2 skipped in 0.62s**. Confirms the side-effect-free provisioning plan and SCM regression unit tests only; no live Windows ACL, SCM installation, service identity, or rollback verification.

**M28.47 — Protected Windows DACL compiler and apply/read-back boundary.** Added `integrations/windows_acl.py` to compile the two approved ACL rights profiles into protected directory DACL SDDL and apply them through a narrow injected adapter. The operation is restricted to transaction-created, existing, non-reparse directories; it snapshots the prior DACL, verifies exact read-back, and attempts verified restoration on failure. Mocked tests cover descriptor contents, rights separation, path eligibility, read-back mismatch, and rollback failure. **Not yet a live Windows backend:** concrete pywin32 SID/security-descriptor integration, durable transaction ownership/journaling, SCM setup, and target-machine validation remain outstanding. No ACLs were changed on the user's machine; service installation and broker/credential delivery remain disabled.

**M28.47 verification (user-reported, 2026-12-22):** `pytest tests/test_windows_acl.py tests/test_windows_service_provisioning.py tests/test_windows_scm_service.py -q` — **24 passed, 2 skipped in 1.08s**. This verifies the injected/mock ACL boundary and existing provisioning/SCM unit tests. It does not verify concrete Windows API calls, live ACL changes, transaction journaling, SCM installation, or service identity on the target machine.

**M28.48 — Concrete pywin32 ACL adapter added; mutation remains disabled.** Added a lazily imported Windows adapter for account-to-SID resolution, directory/reparse attribute inspection, DACL-to-SDDL reads, and protected-DACL SDDL writes. Its mutation gate defaults off. The adapter currently uses path-based SetFileSecurity, so a path re-resolution/TOCTOU window remains; it is not approved for live provisioning. Next security gate: handle-anchored ACL operations with durable transaction ownership/journaling and Windows target-machine verification. Mock tests are not Windows API verification. Service SID lookup must fail closed if the virtual account is not yet resolvable.


**M28.49 — Handle-anchored ACL contract and transaction receipts (prototype).** Added `integrations/windows_acl_handles.py` and focused tests. The ACL backend opens a directory once and uses that handle for identity/reparse checks plus DACL snapshot, write, read-back, and restoration. It requires a transaction-bound creation receipt matching the open handle's volume/file identity; receipts are invalidated when the in-process transaction completes. This removes path re-resolution from the backend contract, but the current authority is process-local and the adapter is an interface only. **Not production-ready:** concrete pywin32 handle security APIs, durable ACL-protected journal/recovery, and target-Windows verification remain required. The path-based pywin32 adapter remains mutation-disabled; no live ACL or SCM changes were made.

**M28.49 verification (user-reported, 2026-12-22):** `pytest tests/test_windows_acl_handles.py tests/test_windows_acl_pywin32.py tests/test_windows_acl.py tests/test_windows_service_provisioning.py tests/test_windows_scm_service.py -q` — **37 passed, 2 skipped in 0.82s**. The rollback test now injects the mismatch specifically on post-write read-back and verifies prior-DACL restoration. This confirms the mocked handle boundary only; concrete pywin32 handle operations, durable journaling/recovery, and live Windows ACL mutation remain unverified and disabled.


**M28.50 — Concrete pywin32 handle ACL adapter implemented (verification pending).** Added `integrations/windows_acl_pywin32_handles.py`: opens directories with backup semantics and open-reparse-point flags; reads type, reparse state, volume serial and file index from the handle; uses `GetSecurityInfo` / `SetSecurityInfo` for DACL snapshot and protected-DACL writes on that same handle; rejects NULL DACLs; owns handle closure. Mutation remains disabled by default. Added mocked API tests and an opt-in read-only Windows integration test (`FRANKENSTEIN_RUN_WINDOWS_ACL_READ_TESTS=1`). The no-follow flag protects only the final path component; intermediate ancestor traversal is still path-based and not anchored to a trusted parent handle. **Not production-ready:** transaction receipts are still process-local, durable ACL-protected journaling/recovery is absent, trusted-parent ancestry is unresolved, and real Windows API verification is pending. No live ACL/SCM changes.


**M28.50 focused verification (user-reported, 2026-12-22):** `pytest tests/test_windows_acl_pywin32_handles.py tests/test_windows_acl_handles.py tests/test_windows_acl_pywin32.py tests/test_windows_acl.py tests/test_windows_service_provisioning.py tests/test_windows_scm_service.py -q` — **44 passed, 3 skipped in 0.84s**. Mocked handle adapter and related ACL/provisioning/SCM unit tests pass. The opt-in Windows read-only integration test has not yet been reported as run; real Windows API behavior, trusted-parent ancestry, durable journaling/recovery, and live ACL mutation remain unverified and disabled.


**M28.51 — Trusted-parent traversal contract implemented (verification pending).** The handle ACL backend now opens each path component relative to a previously validated parent handle, rejects reparse/non-directory components, holds the parent through child validation, and uses only the final handle for ACL operations. Relative paths fail closed. The concrete pywin32 adapter intentionally rejects root-relative opens until a native Windows implementation is added; no path-based fallback is allowed. **Not production-ready:** native root-relative open support and Windows API verification remain outstanding, as do durable transaction journaling/recovery and live ACL mutation. No ACL/SCM changes.


**M28.52 — Native Windows parent-relative directory opens implemented (verification pending).** Added `integrations/windows_nt_relative_open.py` using `NtCreateFile` for both the fully qualified local drive root and each descendant relative to its validated parent handle via `OBJECT_ATTRIBUTES.RootDirectory`. Child opens require directory-file semantics and `FILE_OPEN_REPARSE_POINT`, and reject unsafe component names. The implementation fails closed for UNC/device roots and does not fall back to full-path opens. Added injected native-call tests and an opt-in read-only Windows multi-component traversal/DACL test. **Not production-ready:** actual Windows execution is pending; durable ACL-protected transaction journaling/recovery and stronger transaction authority remain required. ACL mutation remains disabled; no ACL/SCM changes.


**M28.52 verification correction:** The first focused Windows run exposed two test issues (the embedded-NUL validator compared against the four-character escape spelling, and the NTSTATUS test expected a different sanitized error string); both are corrected. The two opt-in real-Windows ACL tests now skip when the optional `windows-service` extra (`pywin32`) is not installed. To execute those real Windows reads, install with `python -m pip install -e ".[windows-service,dev]"` and set `FRANKENSTEIN_RUN_WINDOWS_ACL_READ_TESTS=1`. No ACL mutation is enabled.


**M28.52 Windows API constant correction:** The target-machine opt-in run showed that pywin32's `win32con` module does not expose `FILE_READ_ATTRIBUTES`. The access mask is now defined from the Windows SDK value `0x00000080` in the native opener and used directly by the pywin32 handle adapter. Regression coverage deliberately omits the optional symbol from the fake `win32con` object. This corrects the API constant dependency; the read-only target-machine tests must be rerun before marking native traversal verified.


M28.52 native root-open correction: Target Windows testing showed that the attempted NT object-manager spelling for a drive root was rejected. The concrete adapter now opens only a validated local drive root through Win32 CreateFile with directory/reparse-safe flags, then uses native parent-relative NtCreateFile for descendants. Reparse-point attribute detection uses the SDK bit value directly because pywin32 does not export it consistently. Target-machine verification remains pending.


## M28.53 — Durable provisioning journal and conservative recovery planning

Added \`integrations/windows_provisioning_journal.py\`, an append-only JSONL transaction journal with per-transaction sequence numbers, duplicate-key rejection, a SHA-256 event chain, an inter-process lock, file flush/fsync, and fail-closed handling of incomplete or corrupt records. Resource intent records retain the previous and desired state so a future trusted installer can recover without guessing. Commit is accepted only after every intended resource has a verified applied state; rollback closure is accepted only after every intended resource has a recorded restoration.

The recovery planner is deliberately non-mutating. It compares caller-supplied observed resource state against the journaled previous and desired values and returns one of: restore previous value, already at previous value, missing observation/manual reconciliation, or unexpected state/manual reconciliation. It never applies an ACL, creates a directory, changes SCM state, or runs recovery automatically.

**Security limitation:** this is a durable integrity-checked journal primitive, not yet an ACL-protected privileged journal store. Its directory must already exist and be secured by the future trusted installer; Windows ACL provisioning/verification for the journal directory is not implemented. Do not use it to authorize privileged recovery or enable ACL mutation. Target-machine M28.52 traversal/DACL-read verification also remains pending.

Focused tests: \`tests/test_windows_provisioning_journal.py\` covers hash-chain integrity, incomplete tails, state transitions, compare-before-restore planning, and symlink rejection.


**M28.54 — Read-only Windows provisioning-store security preflight implemented (verification pending).** Added `WindowsProvisioningStoreGuard`, which uses the trusted-parent handle walk to reject reparse/non-directory targets, checks the final directory identity around a handle-based DACL read, and requires exact equality with the reviewed protected full-control allow-list. Added tests for exact policy acceptance, unlisted-principal DACL rejection, reparse/non-directory rejection, identity changes, and invalid policy/path inputs. The guard does not mutate anything. **Important boundary:** the journal still performs lock and JSONL file I/O by pathname; this directory preflight does not eliminate the verification-to-open race, validate file ACLs, or authenticate the journal. It is not authorization for privileged recovery. Handle-relative journal/lock file I/O and Windows target-machine verification remain outstanding; ACL mutation and service installation remain disabled.


**M28.54 target-Windows correction:** The opt-in trusted-parent traversal test exposed an access-denied failure when opening `C:\\Users`: the native opener requested READ_CONTROL and WRITE_DAC on every ancestor. Intermediate components now receive only FILE_READ_ATTRIBUTES, FILE_TRAVERSE, and SYNCHRONIZE; the final directory retains the DACL access required by the handle ACL backend. Added regression coverage for the exact intermediate access mask and single-backslash component rejection. Re-run the opt-in Windows suite before treating traversal as verified.


**M28.54 API compatibility correction:** The least-privilege traversal change initially made the new `final` keyword mandatory on direct adapter calls, breaking existing callers/tests. The concrete adapter now defaults direct child opens to final-target access; the anchored walker explicitly marks intermediate components as traversal-only. Added a regression test for the default. This preserves existing direct-call behavior while retaining least-privilege ancestor traversal.


## M28.55 — Retained verified provisioning-store handle

WindowsProvisioningStoreGuard.open_verified() now returns a
process-local WindowsProvisioningStoreLease that retains the exact
directory handle whose ancestry, identity, and protected DACL were checked.
The lease exposes that handle as the required parent anchor for subsequent
relative operations, and supports deterministic context-manager/idempotent
close behavior. The existing verify() API remains compatible and returns
the prior immutable attestation while closing its temporary handle.

This is an intermediate race-reduction boundary, **not yet a secure journal
store**. No journal or lock-file I/O is routed through the retained handle in
this milestone; callers must not reopen the attestation path and claim the
lease protects that operation. The next slice must add no-follow,
parent-relative file opens for the journal and lock, stable file identity and
file DACL checks, then bind the journal's read/append/locking implementation
to those handles. Hash chaining remains integrity detection, not
authentication. No ACL, SCM, journal, or credential mutation is enabled.


## M28.56 — Native parent-relative file-open primitive

The native relative opener now supports opening an existing file child against
a retained parent directory handle. It uses NtCreateFile with FILE_OPEN,
FILE_NON_DIRECTORY_FILE, FILE_OPEN_REPARSE_POINT, and synchronous handle
semantics. It requires an explicit positive desired-access mask and rejects
unsafe multi-component names, dot components, drive syntax, trailing
dot/space, and NUL. The pywin32 handle adapter wraps the returned handle and
exposes file identity, regular-file/reparse metadata, and DACL reads through
that same handle.

This is the native file-open and inspection primitive only. The provisioning
journal and lock implementation have **not** been migrated to it yet; they
still use path-based file opens. The file handle wrapper does not yet provide
the durable append/locking stream abstraction, and protected file-DACL
equality must be enforced by the journal-store layer before use. No journal
mutation, ACL mutation, SCM operation, or automatic recovery is enabled.


## M28.57 — Verified parent-relative provisioning store files
The store lease now opens only the existing `provisioning.lock` and
`provisioning.jsonl` files relative to its retained verified directory
handle. It rejects other names, missing files, directories, and reparse points;
reads each file DACL through its open handle and requires exact protected
file-ACE equality with the reviewed policy; and verifies stable volume/file
identity around inspection. Both file handles remain owned by the lease and
are closed before the directory handle.

**Scope boundary:** no file creation, journal integration, native locking,
handle-based read/append, ACL mutation, SCM operation, or automatic recovery.
The existing journal remains path-based and must not be used for privileged
provisioning. Next: implement durable lock/read/append operations on these
handles and migrate the Windows journal path with no pathname fallback.


## M28.58 — Handle-bound Windows provisioning journal I/O (verified)

- [x] Open the lock and journal with role-specific least-privilege data access through the retained verified directory handle.
- [x] Keep the original verified file handles in the lease; expose only short-lived descriptors duplicated from those handles.
- [x] Route Windows byte-range locking, journal reads, append-only writes, and durable flushes through those descriptors. Fail closed if the journal is constructed without a verified store lease; no Windows pathname fallback or file creation.
- [x] Preserve the POSIX journal implementation.
- [x] Add tests for role-specific access masks, lease-only descriptors, missing lease rejection, and duplicated-handle descriptor creation.
- [x] Run the focused Windows provisioning-store, journal, native relative-open, pywin32 handle, ACL, service provisioning, and SCM suites on the target Windows machine, including the opt-in real-handle read test (**112 passed, 3 skipped**).
- **Security boundary:** hash chaining remains integrity detection, not authentication. No ACL mutation, SCM installation, privileged recovery, or automatic rollback is enabled.
- **Architecture:** docs/architecture/WINDOWS_WORKER_SERVICE_IDENTITY.md.


## M28.59 — Verified journal session ownership (verified)

- [x] Add a verified-store journal factory that obtains the retained lease from the guard and requires the requested, policy, and attested directory paths to agree.
- [x] Make the factory-created journal own the lease and close it deterministically through `close()` or context-manager exit.
- [x] Close the acquired lease on attestation mismatch or journal-construction failure; reject operations after session closure.
- [x] Add regression tests for ownership, idempotent close, mismatch cleanup, and construction-failure cleanup.
- [x] Run focused Windows provisioning-store, journal, native relative-open, pywin32 handle, ACL, service provisioning, and SCM suites on the target Windows machine (**115 passed, 3 skipped**).
- **Security boundary:** this milestone only binds session lifecycle to the verified lease. Recovery remains read-only; no ACL mutation, SCM installation, privileged recovery, or automatic rollback is enabled.
- **Architecture:** docs/architecture/WINDOWS_WORKER_SERVICE_IDENTITY.md.


## M28.60 — Plan-bound read-only provisioning transaction session (verified)

The reviewed provisioning plan now opens a dedicated journal session through
the verified store guard. The journal directory must be absolute and
lexically separate from every managed data and binary directory; overlapping
or ancestor locations are rejected before the guard is called. The facade
exposes only validated event reads, read-only recovery planning, and
deterministic close/context-manager lifecycle. It deliberately does not
expose journal append or resource mutation operations.

This is an integration boundary, not an installer or transaction executor.
The journal store must already exist and pass the exact protected directory
and file DACL checks. The hash chain is not authentication. No directories,
ACLs, credentials, SCM configuration, or services are created or changed.
Recovery remains advisory and read-only; no automatic rollback or privileged
recovery is enabled. Target-Windows verification: **119 passed, 3 skipped** in the focused provisioning-store, journal, native relative-open, pywin32 handle, ACL, service provisioning, and SCM suites. The opt-in real-handle test was enabled.


## M28.61 — Read-only provisioning recovery coordinator

Added a recovery coordinator that consumes only a verified provisioning
transaction session. The journal now returns validated events and derived
recovery actions from one lock-held snapshot, avoiding a read/assessment
split across two independently changing journal states. The coordinator
produces a structured report with transaction status and per-resource
previous/desired/observed values, apply/verification/restoration evidence,
and conservative status classifications.

Missing observations, intents without durable apply records, and unexpected
observed values remain manual-reconciliation outcomes. A value still equal
to the recorded desired state is only marked as a proposed restore candidate;
the coordinator does not restore it. Reports explicitly state that automatic
recovery was not performed and mutation is not authorized. No ACL, filesystem,
credential, or SCM operation is performed. Target-Windows verification: focused provisioning-store, journal, recovery coordinator, native relative-open, pywin32 handle, ACL, service provisioning, and SCM suites passed with **124 passed, 3 skipped** (user-reported, 2026-12-22). The opt-in real-handle test was enabled.


## M28.62 — Identity-bound provisioning recovery evidence

Recovery observations now use an explicit immutable observation record containing
the resource ID, stable resource identity, observed value, and evidence-source
label. The coordinator requires a reviewed expected-identity mapping and checks
each observation against it. Only identity-matched values are passed into the
journal's compare-before-restore planner; mismatches are withheld and reported
as manual reconciliation. Reports retain expected/observed identities,
evidence-source labels, and the identity-match result.

This is a binding/consistency check over caller-supplied evidence, not a native
resource inspection or cryptographic attestation. The expected identity mapping
must come from a separately reviewed inventory, and callers remain responsible
for obtaining evidence from the correct handle or SCM query. No automatic
recovery or resource mutation is enabled. Target-Windows verification: 126 passed, 3 skipped in 1.78s (user-reported 2026-12-22).


## M28.63 — Native handle-bound directory resource observation

Added a read-only directory ACL observation source. It traverses the target from
a local volume root using parent-relative, no-follow opens, then opens the
final directory with READ_CONTROL and metadata/traversal rights but without
WRITE_DAC. The source verifies directory/non-reparse metadata, samples the
volume serial and file index from the open handle before and after reading the
DACL through that same handle, and rejects identity changes. It emits the
standard recovery observation with a deterministic Windows volume/file
identity and a fixed evidence-source label. All handles are closed on success
and failure.

This slice observes directory DACL state only; it does not inspect SCM
configuration or arbitrary files. The expected identity must still be
independently reviewed and supplied to the recovery coordinator. A native
handle observation is stronger evidence of the object actually opened, but
does not authenticate the expected-identity inventory or authorize mutation.
No WRITE_DAC access is requested by the observation path; no ACL, filesystem,
credential, or SCM mutation or automatic rollback is introduced. Target-Windows
verification: **130 passed, 3 skipped in 1.83s** (target-Windows, user-reported 2026-12-22).


## M28.64 — Coordinator-owned native directory observations

The recovery coordinator can now be configured with a concrete
`WindowsDirectoryAclObservationSource` and use `assess_directories()`.
That entry point accepts only a mapping of journal resource IDs to
`pathlib.Path` targets. It invokes the configured collector itself and feeds
the resulting handle-derived identity, DACL, and fixed evidence-source label
through the existing expected-identity comparison and read-only recovery
snapshot. It does not accept caller-created observation records on this path.
The lower-level `assess(observations)` remains available for explicit
caller-asserted/test evidence and retains its weaker trust semantics.

This is an integration boundary, not cryptographic attestation: Python callers
that control construction can still supply an adapter to the collector, and
the expected identity inventory remains separately reviewed input. The native
entry point rejects lookalike source objects and requires the concrete
collector type. No automatic recovery, ACL/filesystem mutation, credential
operation, or SCM change is introduced. Target-Windows verification (user-reported, 2026-12-22): **133 passed, 3 skipped in 1.91s**. The focused provisioning-store, journal, recovery coordinator, native relative-open, pywin32 handle, ACL, service provisioning, and SCM suites passed with the opt-in real-handle read test enabled. This verifies the coordinator-owned native directory observation path and associated read-only recovery behavior; it does not authorize automatic rollback or live ACL/SCM mutation.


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

Target-Windows verification: focused suite passed — 133 passed, 3 skipped (2026-12-22). This verifies journal-bound native directory observation and the legacy journal compatibility path covered by the suite.

## M29 — Worker-to-native-harness end-to-end execution

**Both Hermes and OMP paths verified on target Windows machine (2026-12-22).**

An opt-in test now joins the existing live PostgreSQL worker path to the actual
Hermes or Oh My Pi process adapter. It reuses ApplicationRuntime,
HarnessWorker, WorkerService, the durable authorization policy, and
HarnessExecutionCoordinator; it does not create a second worker loop.

The test provisions a random disposable PostgreSQL schema, inserts a
harmless bounded marker task, launches the selected installed harness with
managed credential delivery disabled, polls through WorkerService, and
requires the completed attempt and marker-bearing result to be retrieved
from PostgreSQL. Native process logs are directed to the test temporary
directory. Hermes receives a 420-second default completion window because
its configured provider may take several minutes; OMP receives 660 seconds to accommodate the configured Qwen provider's 5–9 minute response time, with headroom for startup and persistence.
`FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS` overrides either timeout within
1–1800 seconds. A timeout requests native cancellation and waits for terminal
reconciliation before failing. The test is doubly opt-in and does not run in
the ordinary suite.

Target-machine verification: the opt-in Hermes run passed on Windows on
2026-12-22 (`1 passed, 10 deselected` in 422.96 seconds); the OMP run also
passed (`1 passed, 10 deselected` in 165.13 seconds). Both confirm successful
native execution, terminal task/attempt completion, persisted execution
results, expected marker validation, and cleanup for the exercised paths.
This evidence does not verify production IPC mediation, helper-process policy,
or cross-task native session reuse.

Run on the target Windows machine after pulling:

```powershell
$env:FRANKENSTEIN_POSTGRES_INTEGRATION = "1"
$env:FRANKENSTEIN_REAL_HARNESS_INTEGRATION = "1"
$env:FRANKENSTEIN_REAL_HARNESS = "hermes" # or "omp"
.\.venv\Scripts\python.exe -m pytest -q tests\test_live_postgres_worker_integration.py -k real_harness
Remove-Item Env:FRANKENSTEIN_POSTGRES_INTEGRATION
Remove-Item Env:FRANKENSTEIN_REAL_HARNESS_INTEGRATION
Remove-Item Env:FRANKENSTEIN_REAL_HARNESS
```

**Exit criterion: met for Hermes and OMP.** Both target-Windows runs completed
real worker-dispatched tasks and retrieved persisted results through the normal
application repository boundary.

**Deferred:** M28.66 plan-to-journal resource binding and the privileged SCM
installer. Revisit only if M29 exposes a concrete dependency or before enabling
the trusted credential broker.


## M30 — Native harness session continuity

M30 begins by switching the Hermes adapter from legacy `-z` execution to
`hermes chat -q ... --format stream-json`. It can resume an explicitly
supplied native session with `--resume SESSION_ID` and extracts the session
identity from structured `system` / `result` JSONL events. The OMP adapter
now creates or validates a lowercase UUID and passes it with
`--session-id=UUID` on every print-mode invocation. The process supervisor
returns native session identity in execution/result metadata, and the
execution coordinator persists a Hermes session ID when the terminal result
reveals it. Neither adapter keeps an interactive CLI process alive.

The adapter protocol is backed by a durable opt-in PostgreSQL affinity
store (migration 007; migration 008 upgrades the project identifier column
to text for schemas that already applied the original migration). Its
SHA-256 scope identity includes the caller-supplied affinity key and project,
checkout, harness, model, and role. Reservations are exclusive and
idempotent for the same worker/task/attempt.

The task request factory accepts an optional `native_session_affinity_key`
constructor setting. When set, worker dispatch reserves the affinity,
injects an existing native session ID, and persists only the scope digest
with dispatch metadata. The worker records the resulting native session ID
and releases the reservation only after terminal confirmation. Ambiguous
dispatch and terminal completion without a session ID remain quarantined.
Worker recovery requires the same stable worker ID that owns the reservation.

The store now includes an explicit administrative reconciliation API.
An operator must compare against the observed session ID, choose reuse only
after independently verifying the native session, or discard it, and supply
an identity and reason. Migration 009 persists this audit evidence. Live PostgreSQL tests cover reconciliation, sequential cross-task session
injection, and restart-safe affinity ownership. Actual multi-turn Hermes/OMP
continuity has now passed on the Windows target for both harnesses. Native
process reattachment after a worker-process restart remains unsupported by
the current subprocess adapters and is a separate implementation gap. Tasks
without an explicit affinity key retain the existing one-shot behavior.

### M30 real multi-task continuity test (verified on Windows, 2026-12-22)

Added a separate opt-in target-Windows integration test that submits two
independent PostgreSQL-backed tasks through one WorkerService instance with
the same explicit native-session affinity key, harness, model, and role. The
first turn asks the native conversation to retain a random token; the second
task asks the same conversation to recall it. The test checks both persisted
attempts/results, verifies that the second dispatch received the first
attempt's native session ID, and requires the second result to contain the
token. It supports Hermes and OMP and defaults the model selector to
`Qwen4`; set `FRANKENSTEIN_REAL_HARNESS_MODEL` when the installed harness
uses a different model identifier.

This is a real two-turn conversation test, unlike the existing fast
PostgreSQL-backed worker test that simulates the first session ID. It is
separately gated by `FRANKENSTEIN_REAL_HARNESS_SESSION_INTEGRATION=1`
so ordinary single-task verification does not unexpectedly double its
runtime. It passed on the Windows target for both harnesses:
- Hermes: 1 passed in 487.90 seconds.
- OMP: 1 passed in 32.34 seconds.

Both runs verified the persisted native session ID was injected into the
second task and that the second turn recalled the random token. This proves
sequential cross-task conversation continuity, not worker-process restart
reattachment.

Run one harness at a time on the Windows target after pulling:

```powershell
$env:FRANKENSTEIN_POSTGRES_INTEGRATION = "1"
$env:FRANKENSTEIN_REAL_HARNESS_SESSION_INTEGRATION = "1"
$env:FRANKENSTEIN_REAL_HARNESS = "hermes" # run again with "omp"
$env:FRANKENSTEIN_REAL_HARNESS_MODEL = "Qwen4"
..venv\Scripts\python.exe -m pytest -q tests\test_live_postgres_worker_integration.py -k real_harness_session
Remove-Item Env:FRANKENSTEIN_POSTGRES_INTEGRATION
Remove-Item Env:FRANKENSTEIN_REAL_HARNESS_SESSION_INTEGRATION
Remove-Item Env:FRANKENSTEIN_REAL_HARNESS
Remove-Item Env:FRANKENSTEIN_REAL_HARNESS_MODEL
```

The per-turn timeout uses the existing
`FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS` setting (420 seconds for Hermes,
660 for OMP by default); the test allows two turns plus cleanup headroom.

### Worker-process restart boundary

The durable affinity store now has a live PostgreSQL test that models a
replacement worker object and repository after process restart. The same
stable worker ID and same task/attempt can idempotently reacquire its own
reservation and persisted native session ID. A different task is rejected
while that reservation remains active, even under the same worker ID. This
guards against accidental concurrent reuse and confirms that the reservation
is database-owned rather than held only in worker memory.

This is **not** native process reattachment. `ProcessHarnessAdapter`
intentionally declares no `LIVE_PROCESS_REATTACHMENT` capability because
its process handle and output reader are in-memory. A replacement worker using
that adapter must fail closed rather than claim it can safely poll or reattach
to a process it cannot identify and supervise. The reservation remains held
for explicit reconciliation; it is not silently released or assigned to
another task. An explicitly configured provider may declare and implement the
capability independently; that optional provider path is documented in
`EXECUTION_PROVIDER_BOUNDARY.md`.


## M31 — Durable Windows native-process supervision

**Frozen; optional experimental provider, not a product requirement.**

The M31 implementation is retained as an opt-in Windows execution provider,
but it is not part of the default local execution path and must not block
ordinary Frankenstein use. The shared worker and harness adapters now use a
platform-neutral provider boundary. Do not expand M31 or require its acceptance
tests unless a concrete local requirement demonstrates that native process
execution is insufficient.

M30 verified native session continuity across sequential tasks, but the
Hermes/OMP process handles, output-reader threads, and redactor state remain
owned by the worker process. A replacement worker cannot safely reconstruct
them. PID-only attachment or direct durable stdout redirection would create
process-identity and secret-redaction vulnerabilities.

The original M31 design is retained as a historical record in
`docs/architecture/WINDOWS_DURABLE_PROCESS_SUPERVISION.md`. The implemented
bootstrap, trust, output, acknowledgement, and reconnect contracts are
specified in `docs/architecture/WINDOWS_SUPERVISOR_BOOTSTRAP.md` and the
provider-boundary documents. The supervisor owns its native child, process
handles, bounded redacted output, and cancellation; the worker reconnects only
through the authenticated execution-scoped provider. Durable records exclude
prompts, raw arguments, environment values, credentials, reconnect
capabilities, and unredacted output.

This is deliberately not a persistent Frankenstein worker, boot-start
daemon, or Windows service. The supervisor is launched only for an active
native execution and exits after terminal acknowledgement and bounded cleanup.
A missing supervisor, identity mismatch, corrupt record, redaction failure,
or ambiguous child state remains quarantined for explicit reconciliation.
Supervisor restart is not assumed to be recoverable.

M31.1 has begun with a strict, platform-neutral version-1 manifest
contract in `integrations/windows_process_supervision.py` and focused
validation tests in `tests/test_windows_process_supervision.py`. This first
slice validates exact fields, duplicate JSON keys, bounded size, process
identity fields, executable path shape, relative spool path containment, and
explicit states. It is not yet protected storage or native process
supervision; no adapter recovery capability is enabled.

A second M31.1 slice adds a strict worker-to-supervisor IPC request
contract. The request allowlist is limited to status, bounded incremental
output reads, cancellation, and terminal acknowledgement. It enforces a
versioned envelope, UUID request ID, execution-scoped 256-bit URL-safe
capability, 1 MiB message cap, 256 KiB output-read cap, exact fields, and
duplicate-key rejection. The reconnect capability is present only in the
transient IPC request and remains absent from the durable manifest. Focused
round-trip and negative tests cover these bounds and operation constraints.
Current-user DPAPI helpers now protect and unprotect exactly 32-byte
reconnect capabilities, using the execution ID as optional entropy. They fail
closed on invalid inputs and DPAPI errors; injected-backend tests cover
round-trip, execution mismatch, and malformed blobs. This protects capability
bytes but does not yet provide restrictive file/directory DACLs, atomic
protected storage, or supervision-root validation. It remains a protocol
primitive, not named-pipe authentication or process reattachment.

The storage work now adds a native parent-relative create-new file primitive
to the existing handle ACL adapter. It uses `NtCreateFile(FILE_CREATE)`,
does not follow reparse points, refuses existing names, and holds the new
file exclusively while the creator owns its handle; the file inherits the
verified parent DACL. This is not yet the capability store: DPAPI blob
write/flush/read-back, inherited file-DACL verification, and crash-incomplete
file handling remain outstanding. No path-based file creation is used.

Implementation gates:
- **M31.1:** strict manifest/IPC contracts, DPAPI-protected reconnect
  capability, protected path validation, and handle-derived Windows process
  identity primitives with negative tests.
- **M31.2:** on-demand supervisor host, named-pipe authorization, durable
  redacted output capture, and worker-exit/supervisor-exit lifecycle tests.
- **M31.3:** route Hermes and OMP process polling, output, and cancellation
  through the supervisor without changing native session semantics.
- **M31.4 (optional):** target-Windows provider restart acceptance. Hermes
  passed the native worker-kill/replacement test. OMP launch, completion,
  output persistence, and terminal acknowledgement passed, but its restart
  scenario was not exercised. OMP restart acceptance is deferred and is not
  a release gate.

The ordinary native process adapters remain the default. The detached
supervisor provider is explicit opt-in. No Linux implementation or test scope
is introduced by this experimental Windows provider.


The DPAPI capability-store slice is implemented: an existing verified
directory handle is revalidated, the execution-scoped protected blob is
created with native parent-relative create-new semantics, written and flushed,
then reopened and checked for file identity, regular/non-reparse status,
exact expected file DACL, and byte-for-byte read-back. Load repeats the
security checks before DPAPI unprotection. Root provisioning and DACL
compilation remain caller responsibilities; interrupted files are retained
and block overwrite. Portable tests do not replace target-Windows DPAPI and
native ACL inheritance verification. Live-process reattachment remains
disabled.


A native integration review corrected the pywin32 `CryptProtectData` call
signature and tightened the fake backend so it cannot mask argument-order
errors. Native Windows DPAPI round-trip verification remains outstanding.


M31.1 native verification now covers the real DPAPI round-trip and the
concrete handle-backed capability-store path, including observed inherited
file-DACL equality. The focused target-Windows suite passed with **124 passed,
4 skipped** (user-reported, 2026-12-22). Production supervision-root
provisioning and its restrictive DACL policy remain a separate gate. Handle-
derived process identity primitives are still outstanding before M31.1 can
close.

### M31.1 — Handle-bound Windows process identity primitive

Added `WindowsProcessIdentityInspector`. It opens a process using
`PROCESS_QUERY_LIMITED_INFORMATION`, reads creation FILETIME and image path
from the retained process handle, and obtains executable volume/file identity
through a no-follow file handle. It rejects reparse-point images and verifies
PID, creation time, normalized image path, volume serial, and file index
against the durable expected identity. It performs no process control.

Portable tests cover PID reuse (creation-time mismatch), changed image path,
changed volume/file identity, reparse-point rejection, invalid PIDs, and
handle closure. A native target-Windows test inspects the current process and
checks both positive verification and a deliberately mismatched creation time.
The primitive does not yet authenticate manifests or named-pipe clients and
does not enable process reattachment.


**M31.1 target-Windows verification update (2026-12-22):** The focused Windows process-supervision, native process-identity, handle-relative file, ACL-handle, and process-adapter suite passed on the target machine: **137 passed, 4 skipped**. This verifies the native process identity inspector alongside the previously verified DPAPI capability store and handle-relative file operations. Protected supervision-root provisioning, authenticated named-pipe IPC, the on-demand supervisor host, and worker-kill/restart acceptance remain open. Hermes and OMP do not advertise live-process reattachment.


**M31.1 directory-creation verification update (2026-12-22):** The focused Windows suite passed with **147 passed, 4 skipped** (user-reported) after adding native parent-handle-relative create-new directory support. The new WindowsSupervisionRootProvisioner creates one child beneath a caller-held parent handle, validates parent and child identities/types, applies the reviewed protected allow-list DACL on the created handle, and requires exact DACL read-back before returning a lease. Fake-adapter tests cover success and fail-closed paths; an opt-in native Windows integration test is available. This does not yet establish a production root path/ACL policy or crash-safe provisioning transaction. A failed protection attempt leaves the newly created directory in place and untrusted; it is never silently reused or repaired. Authenticated named-pipe IPC, supervisor hosting, redacted capture, and worker-restart acceptance remain open.


**M31.1 protected-DACL verification update (2026-12-22):** The focused ACL,
supervision-root, and pywin32 handle tests passed with **42 passed, 5 skipped**
(user-reported). Windows formats equivalent security descriptors using
well-known SID aliases and may emit the auto-inherited descriptor-control
marker. Verification now canonicalizes only those presentation differences;
it still requires a protected DACL and an exact ordered ACE allow-list,
including principal SIDs, rights, and inheritance flags. Negative tests reject
unprotected DACLs, extra principals, altered rights, and changed inheritance.
The opt-in native root-provisioning test was skipped in this run and remains
the next target-Windows gate. No live-process reattachment capability is
enabled.


**M31.1 native supervision-root verification update (2026-12-22):**
The opt-in target-Windows supervision-root integration test passed with
**7 passed** (user-reported). This verifies native parent-handle-relative
create-new directory creation, protected DACL application, identity/type
checks, and semantic DACL read-back using the actual Windows security
descriptor representation. Together with the earlier native DPAPI capability
store and process identity checks, the M31.1 primitive-level target-Windows
verification gates are now covered. This does not establish a production
root location/principal policy, crash-safe provisioning journal, authenticated
named-pipe IPC, supervisor host, or worker restart. Live-process reattachment
remains disabled.


### M31.2 — First authenticated IPC transport slice

Added `integrations/windows_supervisor_ipc.py` with a one-connection
Windows named-pipe server/client transport. The server creates a first-instance
local pipe with remote-client rejection, a protected DACL granting the
execution's current user SID, and an explicit medium-integrity mandatory
label. It uses message mode and a strict 1 MiB framed-message ceiling.
The kernel-reported client PID is retained; the client user SID is obtained
from the impersonated named-pipe client thread token (not by reopening a PID),
then compared to the expected user SID. Before dispatch, the server parses the
strict versioned `SupervisorRequest`, checks the execution ID, and compares
the execution-scoped reconnect capability in constant time. Only the existing
allow-listed operations can reach the handler.

Portable tests cover successful dispatch, wrong user SID, wrong execution,
wrong capability, duplicate JSON keys, endpoint validation, client namespace,
and handle cleanup. An opt-in native Windows round-trip test exercises the
actual named-pipe ACL, client impersonation token, bounded framing, and
request/response path. The opt-in native Windows round-trip test has now passed with **15 passed** (user-reported, 2026-12-22), exercising the actual pipe ACL, client impersonation token, bounded framing, and request/response exchange. During verification, the server sequence was corrected to read the client's first message before calling `ImpersonateNamedPipeClient` (Windows error 1368); it now flushes the response before disconnecting. The test also reports server-thread exceptions rather than masking them as client disconnects. Run the focused portable suite with:

```powershell
.\\.venv\\Scripts\\python.exe -m pytest -q tests\\test_windows_supervisor_ipc.py tests\\test_windows_process_supervision.py
$env:FRANKENSTEIN_RUN_WINDOWS_SUPERVISOR_IPC_TESTS = "1"
.\\.venv\\Scripts\\python.exe -m pytest -q tests\\test_windows_supervisor_ipc.py
Remove-Item Env:FRANKENSTEIN_RUN_WINDOWS_SUPERVISOR_IPC_TESTS
```

The transport now also exposes `WindowsSupervisorPipeService`, which
recreates the same execution-scoped pipe for successive authenticated worker
connections. It remains available across worker disconnects and exits only
after the caller confirms durable terminal acknowledgement. Portable tests
cover status/output/terminal-ack reconnect cycles and callback validation.
The next M31.2 capture primitive is now present in
`integrations/windows_supervisor_capture.py`: it requires a preconfigured
streaming redactor, writes only redacted UTF-8 records, fsyncs each sequenced
record, bounds total output and each read response, and fails closed on
redaction, encoding, write, read, or quota errors. Tests cover secret values
split across input chunks, sequence-based bounded reads, non-empty spool
rejection, invalid UTF-8, and quota exhaustion. The caller remains responsible
for creating the spool beneath the verified root and discarding it after any
capture failure. It intentionally does not reconstruct spool state after
supervisor-process restart, persist acknowledgements, or prove complete secret
registration. The detached host, native child ownership, and restart
acceptance remain outstanding.

This is a transport primitive, not the on-demand supervisor host. It does
not yet load the capability from the DPAPI store, launch/detach a supervisor,
own a child process, implement redacted output capture or cancellation, or
survive worker exit. M31.2 remains in progress; no adapter advertises live
process reattachment.


**M31.2 control-plane composition (implementation, verification pending):**
Added `WindowsSupervisorControlPlane` to compose authenticated IPC requests
with the redacted output spool and a narrow child-process backend. It serves
status, bounded sequence-based output, cancellation, and terminal
acknowledgement. Acknowledgement requires child exit plus finalized successful
capture; after acknowledgement the control plane rejects further requests.
This is the in-process runtime intended to run inside the on-demand supervisor,
not the supervisor launcher itself. Protected launch/bootstrap, native child
ownership, manifest persistence, pipe-reader lifecycle, and worker
kill/reconnect acceptance remain open. No live-process reattachment capability
is enabled. Focused tests are committed but user verification is pending.


**M31.2 bounded output pump (implementation, verification pending):**
Added a concurrent stdout/stderr drain with a bounded queue and one spool
writer, preserving a single streaming-redactor caller and bounding transient
raw-output memory. Pipe-read, redaction, or spool failure invalidates capture
and invokes child cancellation. The caller still owns the process, streams,
and spool; this is not process launch, supervisor hosting, or restart recovery.
Focused tests are committed; target-Windows verification is pending.


M31.2 now includes a native child-process ownership primitive in `integrations/windows_supervisor_child.py`. It retains the `Popen` process handle in the supervisor, exposes distinct output pipes, and performs cancellation through the owned process object rather than reopening a PID. The primitive does not yet contain descendants, launch the supervisor host, persist the complete manifest, or enable restart reattachment. Focused fake-process tests cover lifecycle and cancellation; target-Windows verification is pending.


M31.2 adds `WindowsSupervisorExecutionRuntime`, which composes child-handle monitoring, concurrent redacted output draining, and authenticated worker reconnect service. It does not yet implement detached host bootstrap, protected manifest persistence/recovery, or durable database acknowledgement coupling. Target-Windows worker-kill/reconnect acceptance remains outstanding.


M31.2 adds a manifest factory that inspects supervisor and child process identities and records only process metadata plus an argv digest (never raw prompts or arguments). Atomic durable manifest persistence and recovery are still outstanding.


M31 IPC hardening now permits a worker to reconnect after disconnecting before its initial request is received. Failures after request receipt remain fail-closed and quarantined; this is not process-restart recovery.


M31 adds create-once durable manifest storage relative to the verified supervision-root handle, with DACL, file identity, bounded content, schema and execution-key read-back checks. Lifecycle journaling, enumeration/recovery scanning, spool recovery and detached bootstrap remain outstanding.

Manifest snapshots are now authenticated with HMAC-SHA256 using the execution-scoped reconnect capability; load verifies authentication before parsing. This is integrity detection, not same-user process isolation. Transition journal and restart recovery remain outstanding.


**M31.2 authenticated-manifest verification (2026-12-22):** User-reported focused target-Windows suite result: **114 passed, 1 skipped**. The authenticated create-once manifest store is now verified alongside the existing supervision primitives. The HMAC is checked before the manifest is parsed; a wrong execution capability is rejected. This is integrity detection, not same-user process isolation. The next M31.2 gate is an append-only authenticated lifecycle journal and recovery validation; no live-process reattachment capability is enabled.


M31.2 implementation now includes an authenticated append-only lifecycle journal. Every transition is a separate create-new record, HMAC-authenticated with the execution capability and linked to its predecessor by digest. The recovery verifier checks a contiguous sequence through a caller-provided durable high-water mark and rejects missing records, tampering, wrong capabilities, and invalid state transitions. Directory enumeration, autonomous discovery of trailing records, and supervisor restart recovery are not yet implemented. Focused tests are committed; user verification is pending.


**M31.2 authenticated lifecycle journal verified (2026-12-22):** User-reported focused suite: **118 passed, 1 skipped**. The append-only authenticated journal and hash-chain verifier are verified with the broader M31 supervision primitives. Missing records, invalid transitions, tampering, and incorrect capabilities fail closed. This does not yet verify autonomous recovery or detect uncommitted trailing records without a trusted high-water mark.


**M31.2 handle-anchored journal discovery verified (2026-12-22):** The focused M31 supervision suite passed with **176 passed, 1 skipped** (user-reported). Native enumeration uses NtQueryDirectoryFile on the retained root handle; the root lease includes directory-list access. Discovery validates execution-scoped filenames, contiguous sequence numbers, record authentication, and the complete predecessor hash chain. Missing sequence numbers, malformed matching entries, partial/tampered records, and invalid transitions fail closed. Append now verifies the entire existing prefix before extending it, so a plausible final record cannot hide a missing or corrupt earlier link. **Native Windows enumeration verification completed:** User subsequently enabled the supervision-root opt-in test and reported **177 passed, 1 skipped** for the focused M31 supervision suite. This adds the real Windows handle-based directory-enumeration check to the verified journal-discovery path. A discovered valid tail still requires reconciliation with durable task/attempt state; this is not autonomous supervisor recovery.

**M31.2 completed-output spool recovery (implementation, verification pending):** The redacted output spool now writes a fixed terminal footer containing the final record sequence, payload byte count, and SHA-256 digest of the complete header and record stream. `RedactedOutputSpool.open_completed()` reopens a finalized spool, validates contiguous record framing, bounded lengths, counters, UTF-8 across record boundaries, and the digest, then rebuilds the sequence index for read-only output retrieval. It rejects missing/truncated footers, partial records, oversized payloads, and tampering. Recovery is intentionally read-only: an incomplete spool cannot resume because the streaming redactor's in-memory state is not reconstructable. The caller must still open the file through the verified root handle and reconcile the footer/journal with durable task and attempt state. **User verification completed (2026-12-22):** The focused capture/output/control/runtime suite passed with **24 passed in 1.17s**. This includes completed-spool recovery, UTF-8 split across record boundaries, read-only behavior, and corruption rejection. This verifies read-only recovery of completed spools only; incomplete captures remain unrecoverable and durable task/attempt reconciliation is still outstanding.



**M31.2 completed-output spool recovery verification (2026-12-22):** The focused Windows supervisor capture, output-pump, control-plane, and runtime suite passed with **24 passed in 1.17s** (user-reported). Completed spool files now carry a durable terminal footer with sequence/payload counters and a SHA-256 digest; recovery validates record framing, payload UTF-8 across record boundaries, counters, and integrity before rebuilding a read-only output index. Incomplete or corrupt spools fail closed, and recovered spools cannot resume capture because the original redactor state is not durable. This verifies completed-output read recovery only; durable worker acknowledgement and reconciliation with PostgreSQL task/attempt state remain open. Detached supervisor bootstrap and M31.3 adapter integration are not started.


**M31.2 durable terminal-acknowledgement boundary (implementation pending verification, 2026-12-22):** The supervisor control plane no longer treats an in-memory boolean as sufficient to acknowledge a completed execution. It now requires a host-supplied persistence callback, and the callback must explicitly return `True` before the control plane marks the execution acknowledged or allows the IPC service to exit. Missing callbacks, unconfirmed persistence, and persistence errors fail closed; failures leave the acknowledgement retryable. The callback must be bound by the eventual host to an idempotent durable journal write performed only after the worker has committed the terminal task/attempt result. This change defines and tests the persistence boundary but does not yet wire it to the authenticated journal or PostgreSQL transaction. Journal/DB reconciliation, detached bootstrap, and adapter integration remain open.


**M31.2 durable terminal-acknowledgement boundary verification (2026-12-22):** The focused supervisor capture, output, control, runtime, and process-supervision suite passed with **89 passed in 1.13s** (user-reported). This includes the fail-closed callback requirements: no acknowledgement without a persistence callback, no acknowledgement when persistence raises, and no acknowledgement unless the callback explicitly confirms durable persistence. The callback is still an integration seam; authenticated journal append and PostgreSQL task/attempt reconciliation have not yet been connected.


**M31.2 PostgreSQL supervisor reconciliation ledger verification (2026-12-22):** User-reported focused suite: **35 passed in 0.96s** across the reconciliation store/callback, completed-spool recovery, capture, control plane, and runtime tests. The test redactor double was corrected to honor the spool's text-returning streaming-redactor contract; production capture behavior was unchanged. This verifies the database-store contract against deterministic fakes and the callback's finalized-capture/terminal-journal preconditions. A live PostgreSQL migration/transaction test and complete journal-to-database composition remain outstanding.



**M31.2 authenticated journal digest bridge verification (2026-12-22):** User-reported focused regression suite: **99 passed in 1.34s**. This covers journal-chain discovery/digest verification, PostgreSQL reconciliation store and callback, completed spool recovery, control plane, and runtime regression tests. The digest bridge is verified; end-to-end restart composition is the next slice.


**M31.2 completed-supervisor restart reconciliation composition verification (2026-12-22):** User-reported focused regression suite: **101 passed in 1.46s**. This verifies the new orchestration function's successful journal discovery, completed-spool recovery, digest retrieval, and acknowledgement callback path, plus rejection of a nonterminal journal tail, alongside journal, capture, control, and runtime regressions. The composition is verified against deterministic test doubles; a live PostgreSQL-backed restart test and real detached-supervisor restart acceptance remain outstanding.


**M31.2 trusted-root spool opening and manifest-bound recovery verification (2026-12-22):** User-reported focused Windows supervisor regression suite: **108 passed in 1.59s**. This includes the trusted-root spool-store tests, authenticated-manifest/task/attempt binding tests, completed spool recovery, journal reconciliation, control acknowledgement, and runtime regressions. The first run exposed only an overly strict test-message expectation; the manifest validator already rejected the escaping path before spool access, and the assertion was corrected. No production behavior change was required for that failure. Live PostgreSQL-backed restart verification and detached-supervisor restart acceptance remain outstanding.


**M31.2 trusted-root spool opening and manifest-bound recovery (implementation, verification pending):** Added `WindowsSupervisorSpoolStore`, which traverses the authenticated manifest's relative output path from a retained supervision-root handle, rejects reparse points and non-directory path components, checks inherited directory and leaf-file DACLs, opens the leaf parent-relative, and validates the completed spool using a genuinely read-only file descriptor. It also checks the recovered capture sequence against the authenticated manifest. `RedactedOutputSpool.open_completed()` now accepts read-only streams and exposes `close()` for deterministic handle lifetime. Added `reconcile_completed_supervisor_from_root()` to load the HMAC-authenticated manifest, verify its execution/task/attempt binding, open the spool through the trusted spool store, authenticate the journal, and persist the PostgreSQL acknowledgement. Tests cover nested relative spool opening, DACL/path/state/sequence rejection, manifest binding, and root-store composition. Focused verification is pending.


**M31.2 credential-policy wiring correction (implementation, verification pending):** The first live PostgreSQL acknowledgement test failed before opening a database connection: `create_local_database_runtime()` rejected the new purpose `supervisor.terminal_ack` in its explicit operation allowlist. Added this exact operation to the bootstrap allowlist and all four credential-policy layers (user, project, task, harness), preserving the existing system requester/project/task/harness constraints. No authorization bypass or broader wildcard was introduced. Re-run the focused live test to verify policy authorization and the actual PostgreSQL transaction together.


**M31.2 live PostgreSQL acknowledgement integration verification (2026-12-22):** User-reported opt-in test passed: **1 passed in 1.82s** with `FRANKENSTEIN_POSTGRES_INTEGRATION=1`. This verifies the real authorized connection path, migration-backed ledger insert, idempotent duplicate acknowledgement, conflicting-digest rejection, and single-row persistence against the disposable PostgreSQL schema. The initial failure exposed a missing explicit operation grant; the operation was added to the bootstrap allowlist and all four credential-policy layers, then the test passed. This validates the acknowledgement database boundary, not yet a full detached-supervisor or worker-restart lifecycle.


**M31.2 live PostgreSQL acknowledgement integration test (implementation, verification pending):** Added an opt-in test to the existing isolated-schema PostgreSQL integration harness. It inserts a terminal task and succeeded attempt carrying the execution ID, verifies that the real `PostgresSupervisorReconciliationStore` accepts an identical acknowledgement idempotently, rejects a conflicting journal digest, and leaves exactly one ledger row. The test is gated by `FRANKENSTEIN_POSTGRES_INTEGRATION=1`; it creates and drops only a fresh random schema. Run it separately before broader live worker integration.


**M31.2 completed-supervisor restart reconciliation composition (implementation, verification pending):** Added `reconcile_completed_supervisor_execution()` to connect the existing recovery primitives in a single fail-closed operation. It discovers and authenticates the complete execution-scoped journal through the trusted journal store, requires the discovered tail to be terminal, reopens and validates the completed redacted spool read-only, obtains the exact envelope digest from `record_digest()`, and invokes the idempotent PostgreSQL acknowledgement callback. The database store still independently locks and verifies the current terminal task/attempt and persisted harness execution ID. The returned result exposes the recovered read-only capture for bounded output reads. The caller must supply the spool stream already opened through the verified supervision-root handle and must have completed the normal worker terminal transaction first. This does not reopen incomplete captures, launch or reattach a native process, or provide detached supervisor bootstrap. Composition tests cover the successful recovery/ack path and rejection of a nonterminal journal tail. Focused verification is pending.


**M31.2 authenticated journal digest bridge (implementation, verification pending):** Added `WindowsSupervisorJournalStore.record_digest()` to return the SHA-256 digest of the exact authenticated envelope used by the journal hash chain and reconciliation ledger. It re-verifies the entire prefix through the requested sequence before returning the digest, then rereads and compares the target record to detect a change during verification. Tests cover the returned envelope digest and rejection when an earlier chain record is missing. This closes the journal-store API gap needed by the PostgreSQL acknowledgement callback; the host must still obtain this digest from the store rather than calculate or supply an unverified payload hash. Focused verification is pending.

**M31.2 PostgreSQL supervisor reconciliation ledger (implementation pending verification, 2026-12-22):** Added migration `010_supervisor_reconciliation.sql` and `PostgresSupervisorReconciliationStore`. The store locks the task/current attempt, requires both records to be terminal, verifies that the attempt's persisted `harness_execution_id` matches the supervisor execution, and inserts an idempotent durable binding for task, attempt, authenticated journal tail sequence/digest, and captured-output sequence. Conflicting execution/attempt bindings fail closed. This is the database persistence primitive for the control-plane acknowledgement callback; it is not yet composed with journal discovery, spool recovery, worker finalization, or detached supervisor startup. Targeted tests are pending user verification.


**M31.2 immutable-manifest recovery invariant (implementation, verification pending, 2026-12-22):** The manifest is create-once and is persisted before native child launch; its state and capture sequence are therefore initial execution metadata, not mutable terminal state. Completed recovery now derives terminal state exclusively from the authenticated append-only journal and derives the final capture sequence from the validated spool footer. Root recovery still requires exact execution/task/attempt binding from the authenticated manifest, a terminal authenticated journal tail, a valid completed spool, and the idempotent PostgreSQL acknowledgement. This corrects two incompatible assumptions in the earlier recovery path (requiring a terminal immutable manifest and comparing the final spool sequence with the manifest's initial sequence). The PostgreSQL ledger records the final sequence together with the authenticated journal envelope digest. Focused Windows regression verification is pending.


**M31.2 immutable-manifest recovery verification (2026-12-22):** User-reported focused Windows supervisor regression suite passed with **108 passed in 1.35s**. This verifies that completed recovery accepts the immutable pre-launch manifest, takes terminal state from the authenticated journal, and obtains the final output sequence from the validated spool footer, while retaining manifest task/attempt binding and PostgreSQL acknowledgement checks.


**M31.2 immutable initial-manifest invariant (implementation, verification pending):** Root reconciliation now requires the authenticated create-once manifest to remain in its original starting state with initial capture sequence zero. Terminal state and final capture sequence are sourced only from the authenticated journal and validated completed spool footer, respectively. This rejects manifests that appear to have been rewritten after launch before opening the spool or writing a database acknowledgement. A focused regression test covers the rejection; verification is pending.

**M31.2 immutable initial-manifest invariant verification (2026-12-22):** User-reported focused Windows supervisor regression suite passed with **109 passed in 1.37s**. This verifies rejection of a rewritten manifest checkpoint before spool opening or database acknowledgement, alongside the trusted-root spool, completed-capture, journal reconciliation, control, runtime, and process-supervision regressions. The initial run exposed a stale test fixture with `capture_sequence=1`; the fixture was corrected to the required immutable initial value of zero. Detached-supervisor bootstrap and real worker-restart acceptance remain outstanding.


**M31.2 detached supervisor bootstrap design (2026-12-22; implementation not started):** Added `docs/architecture/WINDOWS_SUPERVISOR_BOOTSTRAP.md` to resolve the launch-ordering conflict: the immutable manifest needs a real child PID/creation identity, but that manifest must be durable before the child executes. The required design creates the native child suspended, assigns it to a kill-on-close Job Object, persists the manifest and initial authenticated journal record, starts capture/IPC, and only then resumes the child. A one-shot inherited bootstrap channel carries ephemeral launch data without placing secrets in command lines or durable files. The document defines crash cases and acceptance gates. Existing `Popen` process-group launch is explicitly insufficient; native suspended creation/Job Object ownership, detached bootstrap transport, lifecycle composition, and real restart acceptance remain unimplemented.

**M31.2 suspended native child primitive (implementation, target-Windows verification pending; 2026-12-22):** Added `integrations/windows_supervisor_suspended_child.py`. The native backend creates a child with `CREATE_SUSPENDED`, uses `STARTUPINFOEX` with an explicit inherited-handle allow-list for redirected stdout/stderr and NUL stdin, assigns the still-suspended process to a Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, and retains process, primary-thread, and job handles. Execution begins only after an explicit `resume()` call; `close()` closes the job first and confirms process exit before releasing handles. Assignment/resume failures terminate the child and fail closed. Deterministic tests cover ordering, single-resume semantics, failure cleanup, and job-close ordering. Opt-in native Windows tests prove no child output before resume and termination when the job handle closes. This is an isolated primitive only: no detached bootstrap, manifest/journal/spool lifecycle composition, or worker restart acceptance is claimed. Target-machine verification is pending.

**M31.2 suspended native child primitive verification (2026-12-22):** User-reported target-Windows test suite passed with **6 passed in 0.85s**. This includes the native suspended-start check (no output before explicit resume) and kill-on-close Job Object check, as well as deterministic lifecycle/failure-cleanup tests. The primitive is verified on the target machine; detached bootstrap transport, manifest/journal/spool/runtime composition, and worker-restart acceptance remain outstanding.


**M31.2 suspended-child runtime launch barrier (implementation, verification pending; 2026-12-22):** The suspended child now implements the runtime's `cancel()` contract through its retained process handle. `WindowsSupervisorExecutionRuntime` accepts an optional `on_started` hook and invokes it only after the redacted output pump and authenticated reconnect service have started, but before child-exit polling. The bootstrap host can use this barrier to resume the suspended child and append the authenticated `running` journal transition, after having persisted the immutable manifest and `starting` record before runtime entry. If the hook fails, the runtime cancels the child and fails closed. Focused ordering and failure-cancellation tests are added; user verification is pending. This is not yet a complete lifecycle factory or detached bootstrap transport.


**M31.2 suspended-child runtime launch barrier verification (2026-12-22):** User-reported combined Windows test run passed with **13 passed in 1.04s** for `tests/test_windows_supervisor_runtime.py` and `tests/test_windows_supervisor_suspended_child.py`. This verifies the launch-barrier ordering/failure-cancellation behavior alongside the suspended-child lifecycle tests. The full lifecycle factory, one-shot detached bootstrap transport, and worker-restart acceptance remain outstanding.


**M31.2 composed Windows execution lifecycle (implementation, verification pending; 2026-12-22):** Added `integrations/windows_supervisor_lifecycle.py` with `WindowsSupervisorExecutionLifecycle.from_trusted_root(...)`. The host builds capability/manifest/journal/spool stores from one attested root lease; persists a DPAPI-protected 256-bit capability; creates the native child suspended; creates a DACL-verified output spool and redaction-first capture; persists the immutable process/task/attempt manifest and initial `starting` journal record; then starts output capture and authenticated named-pipe IPC before resuming the child and appending `running`. The terminal callback verifies child exit and finalized capture, appends/reuses the authenticated terminal journal tail, and persists the idempotent PostgreSQL reconciliation acknowledgement. Failures attempt an `uncertain` transition and never acknowledge incomplete capture. Added focused tests for ordering and manifest-persistence failure. User verification is pending. This composes the in-process lifecycle only; detached bootstrap transport, endpoint handoff, and live worker-restart acceptance remain outstanding.

**M31.2 composed Windows execution lifecycle verification (2026-12-22):** User-reported focused target-Windows regression suite passed with **38 passed in 1.37s** across `tests/test_windows_supervisor_lifecycle.py`, `tests/test_windows_supervisor_runtime.py`, `tests/test_windows_supervisor_suspended_child.py`, `tests/test_windows_supervisor_reconciliation.py`, and `tests/test_windows_supervisor_spool.py`. This verifies the in-process lifecycle composition and its suspended-child launch barrier, runtime, recovery, and spool dependencies. Detached one-shot bootstrap transport, endpoint handoff, and real worker-restart acceptance remain outstanding.

**M31.2 detached bootstrap protocol contract (implementation, verification pending; 2026-12-22):** Added `integrations/windows_supervisor_bootstrap.py` with a versioned one-shot launch request and nonce-bound ready acknowledgement. The request schema validates canonical task/attempt/nonce identities, parent PID, harness/worker/root selectors, absolute Windows working directory, bounded command/environment/output quota, and redaction profile/material. Parsing rejects duplicate JSON keys, unknown/missing fields, non-finite values, invalid UTF-8, and oversized frames. The payload is explicitly ephemeral and must be transported only over the inherited channel, never logged or persisted. Focused tests are added. The restricted inherited-handle transport, detached process launcher, launcher-side OS parent-PID verification (the child trusts the one-shot request delivered over its restricted inherited pipe handles), and durable-ready wiring remain unimplemented; no detached startup claim is made.

**M31.2 detached bootstrap protocol verification (2026-12-22):** User-reported target-Windows focused suite passed with **9 passed in 0.43s** for `tests/test_windows_supervisor_bootstrap.py`. The strict request/ready message contract is verified. This does not verify inherited-handle transport, detached process launch, peer PID verification, or durable-ready wiring.


**M31.2 bounded inherited-pipe bootstrap transport (implementation, verification pending; 2026-12-22):** Added `integrations/windows_supervisor_bootstrap_transport.py` with separate parent/supervisor endpoints over two anonymous pipes. The parent can send one bounded request and receive one nonce-bound readiness response; the supervisor can receive the request and send readiness. Four-byte length-prefixed frames enforce the 1 MiB request / 4 KiB response limits, partial I/O is handled explicitly, premature EOF and repeated or wrong-direction operations fail closed, and close is idempotent. The native backend creates inheritable pipe handles then clears inheritance on both parent-side handles, leaving only the supervisor-side pair eligible for an explicit `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`. Deterministic partial-I/O tests cover the transport contract. This is a transport primitive only: no restricted-handle process launcher, parent-process identity verification, durable lifecycle host in the detached process, or real restart acceptance is implemented yet. User verification is pending.


**M31.2 restricted-handle detached supervisor launcher (implementation, verification pending; 2026-12-22):** Added `integrations/windows_supervisor_process_launcher.py`. The Windows backend launches a separate no-console process through `CreateProcessW` + `STARTUPINFOEX` and an explicit `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` containing only the supervisor-side request-read and readiness-write pipe handles. Parent-side pipe ends are non-inheritable and the launcher closes its copies of child-side handles after launch. The bootstrap payload stays on the bounded pipe; only numeric handle values are passed through reserved environment variables. The launcher validates absolute executable/working paths, binds the request parent PID to the current process, and independently checks the new process's OS-reported inherited parent PID through `NtQueryInformationProcess`. The parent launch object accepts only a nonce-matched readiness response whose PID equals the created process PID; a process not confirmed ready is terminated when the launch is abandoned. Deterministic tests cover handle allow-listing, payload separation, parent identity mismatch, and cleanup. User verification and native Windows process-creation verification are pending. A supervisor entrypoint, durable detached lifecycle startup, and bounded readiness timeout are still required; this is not yet a working detached supervisor integration.


**M31.2 supervisor-side bootstrap entrypoint and readiness barrier (implementation, verification pending; 2026-12-22):** Added `integrations/windows_supervisor_entrypoint.py`. It consumes the reserved inherited-handle environment values, removes them, clears inheritance on both handles, verifies the current process's OS-reported parent PID against the bootstrap request, and invokes only an explicitly supplied lifecycle factory. The nonce-bound ready message is emitted from the lifecycle's readiness callback, never merely on process start. Lifecycle/runtime ordering now persists capability, immutable manifest and initial journal; starts output capture; waits for the named-pipe endpoint to be created successfully; emits readiness; and only then resumes the suspended harness child and persists `running`. The pipe service exposes a readiness event after `CreateNamedPipeW`. Parent-side readiness handling now has a bounded 30-second default timeout (maximum 300 seconds), detects early supervisor exit, validates nonce/PID, and terminates unconfirmed processes. Added fake-backend tests for entrypoint parent validation, readiness ordering, and fail-closed behavior. User verification and native detached-process verification are pending. The application composition root that supplies trusted root/DB/redactor dependencies and the worker handoff are still outstanding; M31.2 is not complete.


**M31.2 detached launcher native smoke verification (2026-12-22):** User-reported opt-in target-Windows test passed with **1 passed, 5 deselected in 0.92s** for `tests/test_windows_supervisor_process_launcher.py -k opt_in_native`. The test exercised native `CreateProcessW` with the explicit inherited-handle allow-list, one-shot inherited-pipe request/readiness exchange, and OS parent-PID validation. The test launches the base Python executable directly and supplies the active venv's `site-packages` through `PYTHONPATH`, avoiding a Python launcher/redirector child that would invalidate the ready-PID identity check. This verifies the launcher/entrypoint transport smoke path with a fake lifecycle host; it does not verify the real trusted-root/PostgreSQL/redactor composition, worker handoff, or worker-restart recovery. Full focused regression suite remains pending.


**M31.2 detached bootstrap focused regression verification (2026-12-22):** User-reported target-Windows regression suite passed with **58 passed, 2 skipped in 1.27s** across bootstrap request validation, inherited-pipe transport, detached process launcher, supervisor entrypoint, runtime, lifecycle, authenticated IPC, and control-plane tests. Together with the opt-in native launcher smoke (**1 passed, 5 deselected in 0.92s**), this verifies the protocol/transport/launcher/entrypoint primitives and their focused regressions. It does not yet verify a production composition root using the actual trusted-root, PostgreSQL, and redaction dependencies, worker handoff, or worker-restart recovery; M31.2 remains open.

**M31.3 worker-side supervisor IPC client (implementation added; verification pending):** Added `integrations/windows_supervisor_client.py` for reconnectable, execution-scoped status, bounded output reads, cancellation, and terminal acknowledgement. It validates duplicate-free exact response schemas, response types, base64 output, and sequence/byte bounds. The client deliberately has no native process-launch or PID-control surface. This is a transport primitive, not yet Hermes/OMP adapter routing: DPAPI capability/manifest recovery, output-stream bridging, post-persistence acknowledgement ordering, and worker-restart acceptance remain open.


**M31.2 trusted supervision-root reopen primitive (native verification complete; 2026-12-22):** Added `WindowsSupervisorRootProvisioner.open_existing()`. A detached supervisor can now reopen an already-provisioned root relative to a caller-held trusted parent handle, but only when the parent identity, canonical root path/name, attested root file identity, and protected directory DACL all match trusted installer-supplied attestation. It never creates, repairs, or derives trust from the candidate directory; failures close the candidate handle. Tests cover successful reuse and identity/DACL mismatch, and the opt-in native root test now exercises handle-relative reopen. This closes the root-lease acquisition primitive. Durable DPAPI attestation storage and detached composition have since been implemented; the opt-in native root suite passed **13 passed in 0.54s**. Concrete installed trust configuration, real execution wiring, worker handoff, and restart acceptance remain outstanding.


**M31.2 supervision-root reopen unit verification (2026-12-22):** User-reported focused Windows suite passed with **35 passed in 1.02s** across root provisioning/reopen, lifecycle, PostgreSQL reconciliation, and spool recovery. The run did not set `FRANKENSTEIN_RUN_WINDOWS_SUPERVISION_ROOT_TESTS=1`, so this confirms the portable/unit reopen coverage, not the opt-in native root-reopen path. The user subsequently enabled `FRANKENSTEIN_RUN_WINDOWS_SUPERVISION_ROOT_TESTS=1`; `tests/test_windows_process_supervision_root.py` passed **13 passed in 0.54s**, closing the native root/attestation file-handle verification gate.


**M31.2 durable trusted-root attestation store (native verification complete; 2026-12-22):** Added `WindowsSupervisionRootAttestationStore`. It stores the root path, volume/file identity, and protected directory/file DACL expectations in a bounded, create-new file located in the trusted parent directory (not inside the attested root). The parent handle identity and protected DACL are checked before/after access; the attestation file must be a regular non-reparse file with the configured protected DACL; its payload is DPAPI-protected with entropy bound to the requested root path and verified by durable read-back. Load strictly validates the versioned payload and rejects duplicate fields, path mismatch, DPAPI failure, or changed parent identity. User-reported target-Windows unit suite passed **11 passed, 2 skipped in 0.53s**. The opt-in native root tests were skipped in that initial run. They were subsequently enabled and the complete root suite passed **13 passed in 0.54s**, verifying native root/attestation file-handle behavior. The installer/configuration authority must retain the trusted parent identity/DACL and attestation-file DACL inputs; this store does not discover trust from the candidate root.

**M31.2 detached production composition root (focused verification complete; native root primitives verified; full composition native verification pending; 2026-12-22):** Added `integrations/windows_supervisor_composition.py`. `WindowsSupervisorRootTrust` is an installer-owned configuration record binding a root selector to an absolute trusted-parent path, expected parent file identity, protected parent DACL, root path, and attestation-file DACL. `configured_lifecycle_factory()` resolves only deployment-owned root trust, database runtime, current-user SID, and an allow-listed redactor factory; the bootstrap payload cannot supply or override these trust anchors. `build_detached_supervisor_host()` opens and verifies the configured parent handle, loads the DPAPI attestation relative to that handle, reopens the root relative to the same handle using the attested identity/DACL, obtains the working-directory identity from a separately opened non-reparse directory handle, and composes the existing lifecycle. The returned host retains parent/root handles through the full run and closes them afterward. Added focused tests for trust-record path constraints, dependency resolution, and unknown-root rejection. User-reported target-Windows suite passed **16 passed, 2 skipped in 0.74s** across composition, root attestation, and lifecycle tests. The separate opt-in root suite subsequently passed **13 passed in 0.54s**, verifying native root/attestation primitives. The composition's end-to-end native DPAPI/file-handle path still requires integration verification. Added `run_configured_supervisor_bootstrap()` as the executable-facing bridge: it builds the deployment-owned factory and passes it to `run_supervisor_bootstrap()`, preserving the entrypoint's inherited-handle, framing, and nonce-bound readiness behavior. A bridge delegation test was added. User-reported target-Windows verification passed **17 passed in 0.56s** across composition, entrypoint, and bootstrap tests. Added `integrations/windows_supervisor_deployment.py` as the installed deployment-provider layer. It strictly parses versioned root-trust records, loads them only from a retained config-directory/file handle after installer-supplied identity and protected-DACL checks, binds `config_root` to the verified containing directory, creates the existing credential-authorized PostgreSQL runtime, obtains the current process token user SID, and builds a redactor from ephemeral bootstrap material. Added focused parser/provider tests. User-reported target-Windows verification passed **30 tests in 0.65s** across deployment configuration/providers, trusted composition, entrypoint, and bootstrap tests. The installer must still provision the config file and its identity/DACL anchors, invoke `run_installed_supervisor_bootstrap()` from a packaged supervisor executable, and integrate worker handoff/restart acceptance.


**M31.3 durable supervisor output handoff (implementation added; verification pending):** Added `integrations/windows_supervisor_output_handoff.py`. The handoff polls authenticated status, reads bounded sequence batches, calls an adapter-owned synchronous persistence callback, and advances its cursor only when that callback returns exactly `True`. It withholds terminal acknowledgement unless the supervisor reports terminal state and the output batch confirms finalized capture; persistence failures and uncertain execution fail closed. Focused tests cover persistence ordering, cursor safety, finalization, and uncertain state. This is a reusable handoff primitive, not yet wired into Hermes/OMP `ProcessHarnessAdapter` or worker task/attempt persistence; restart recovery acceptance remains open.


**M31.3 harness-facing bridge (implementation added; verification pending):** Added `integrations/windows_supervisor_adapter.py` and focused tests. `DetachedSupervisorAdapterBridge` maps the existing harness start/poll/cancel contract onto an injected trusted launch provider, uses the authenticated supervisor client and persist-before-ack output handoff, and keeps cancellation remote. It rejects prepared credentials unless a future explicit deployment credential/redaction provider is supplied, and does not advertise restart recovery. HermesAdapter and OmpAdapter now expose an explicit opt-in constructor boundary for this bridge. When both a detached launch provider and persistence factory are supplied, each adapter preserves its existing native command builder and delegates start, poll, and cancel to the bridge; OMP's native UUID session ID is prepared before launch. With neither provider configured, the existing process-local adapter path remains unchanged. Focused wiring tests cover Hermes resume arguments, OMP session IDs, command construction, and delegation. The deployment-specific provider must still construct the bootstrap request/environment, launch the packaged supervisor, perform readiness, and retrieve the capability from the trusted DPAPI store. Prepared credentials remain rejected, durable task/attempt result commit ordering is not yet implemented, and restart recovery is not advertised.


**Private capability handoff (implementation added; verification pending):** The nonce-bound readiness frame now carries the 32-byte execution capability over the same restricted inherited anonymous-pipe channel. The supervisor exposes it only at the readiness barrier after durable setup; the parent launcher retains the verified response and can construct `WindowsSupervisorExecutionClient` directly from it. The capability is not added to argv, environment variables, manifest, journal, or disk outside the existing DPAPI-protected capability store. This closes the missing launch-result secret handoff, but does not itself build the complete deployment-specific request/environment provider or wire Hermes/OMP into the worker registry.


**Worker launch-result completion (implementation added; verification pending):** `complete_detached_supervisor_launch()` now performs the one-shot request send, bounded readiness wait, nonce/PID-verified response consumption, and one-time client construction. `DetachedSupervisorLaunch.from_verified_ready()` retains the native launch handle for cleanup after terminal acknowledgement. Readiness validates execution/endpoint IDs in the same lowercase 32-character UUID-hex format emitted by the lifecycle, and hides capability bytes from object representations. Concrete deployment request creation, credential/redaction provider integration, and worker registry selection remain outstanding.

**M31.3 private capability handoff and worker launch-result verification (2026-12-22):** User-reported target-Windows focused regression suite passed **68 passed, 1 skipped in 1.38s** with `FRANKENSTEIN_RUN_WINDOWS_SUPERVISOR_BOOTSTRAP_TESTS=1`. The run covered bootstrap request/ready framing, restricted-handle launcher, entrypoint, adapter bridge, output handoff, authenticated client, and IPC. The one skipped test is the environment-gated native smoke case; this run's output shows one skip, so it does not establish a fresh native `CreateProcessW` smoke pass. The capability handoff and launch-result path are now user-verified. A follow-up hardening change makes adapter startup terminate and close a detached supervisor if persistence/handoff setup fails after launch; its new regression test is pending user verification. Hermes/OMP worker-registry integration, explicit credential/redaction transfer, durable task/attempt result commit ordering, and worker-restart acceptance remain outstanding.


**M31.3 Hermes/OMP adapter bridge wiring (implementation added; target-Windows verification pending, 2026-12-22):** The existing `HermesAdapter` and `OmpAdapter` now accept an explicit detached launch provider and persistence factory as an all-or-nothing opt-in. Their native command builders remain authoritative, Hermes resume behavior and terminal stream-based session-ID extraction are retained, OMP prepares and forwards its native UUID session ID, and both delegate start/poll/cancel to `DetachedSupervisorAdapterBridge`. Without both providers, existing process-local execution is unchanged. New tests cover command construction, OMP session identity, configuration validation, and bridge delegation. This does not yet provide the installed launch/request provider, credential/redaction material transfer, durable task/attempt result transaction, or restart recovery.


**M31.3 deployment-owned detached launch provider (implementation added; target-Windows verification pending, 2026-12-23):** Added `integrations/windows_supervisor_launch_provider.py`. The provider binds a harness ID, worker ID, configured root selector, supervisor executable/working directory, and trusted deployment configuration at construction. For each adapter invocation it validates the selected harness/root, builds a bounded one-shot `SupervisorBootstrapRequest` from task/attempt identity, native command, verified working directory, minimal or deployment-supplied child environment, output quota, and ephemeral redaction material; it then invokes the restricted-handle process launcher and completes nonce/PID-verified readiness plus single-use capability transfer. Hermes and OMP can consume it through their existing explicit `detached_launch` constructor parameter. Prepared credential deliveries are still rejected: the child environment provider is an explicit redaction/environment hook, not yet a credential-broker authorization implementation. Worker-registry composition, durable task/attempt result transaction, and native installed deployment acceptance remain open. Focused provider tests cover request construction, harness/root binding, environment copying, and handshake delegation; user verification is pending.


**M31.3 explicit worker registry composition (implementation added; target-Windows verification pending, 2026-12-23):** Added `integrations/windows_supervisor_registry.py` with `build_windows_supervisor_harness_registry()`. This opt-in composition retains the normal Codex adapter while constructing Hermes and OMP with separately supplied detached launch providers and durable output-persistence factories. Provider harness binding is checked when available; missing providers or mismatched harness binding fail closed. The default registry remains unchanged and process-local. This is an explicit registry factory, not automatic worker installation: the application composition root must supply trusted deployment-bound providers and persistence callbacks. Credential-broker transfer, atomic task/attempt terminal result commit, native installed acceptance, and restart recovery remain outstanding.


**M31.3 worker-owned terminal acknowledgement ordering (implementation added; target-Windows verification pending, 2026-12-23):** Detached supervisor output draining now returns a terminal harness result without acknowledging the supervisor. The normal HarnessExecutionCoordinator.poll() path persists the terminal attempt and bounded redacted result; the existing worker-owned finalize_execution() / task-control path then finalizes task state using its established lease semantics (normal terminal completion releases the lease; a pause handoff retains it). Only after that transaction succeeds does HarnessWorker call HarnessExecutionCoordinator.acknowledge_terminal(). The coordinator verifies that the matching current attempt is terminal and that the task is finalized (completed, failed, cancelled, or waiting after a control handoff) before delegating to Hermes/OMP. If acknowledgement fails after the task lease has been released, the worker retains an in-memory pending-ack marker and retries without attempting to renew the released lease. This uses the existing orchestration completion semantics rather than an independent task-finalization callback. Cross-process pending-ack recovery remains part of M31.4; the output batch store and execution-result persistence must remain idempotent. Prepared credential transfer and native installed deployment acceptance remain open.


**M31.4 durable terminal-ACK intent outbox (verified, 2026-12-23):** Added migration 011 and `PostgresSupervisorAckOutbox`. Before the worker finalizes a detached terminal execution (or completes its terminal task-control handoff), it records a durable pending intent containing only task/attempt/execution identity, harness ID, configured root ID, endpoint ID, and supervisor PID. The store verifies that the attempt is still the task's current terminal attempt and that the detached reconnect identity is complete; it stores no capability or credential material. Successful remote acknowledgement marks the outbox row acknowledged. The user-reported focused regression suite passed **179 passed, 2 skipped in 2.64s**. This closes the worker-crash window between task finalization and in-memory acknowledgement retry, and exposes a bounded pending-row query for the recovery consumer. The restart-time consumer is now implemented in the next M31.4 slice; target-Windows worker-kill/restart acceptance remains outstanding.

**M31.4 trusted live reconnect foundation (verified, 2026-12-23):** Added `SupervisorLiveExecutionIdentity`, `ReconnectedSupervisorExecution`, and `WindowsSupervisorLiveReconnectProvider` alongside terminal ACK recovery. The provider reloads the current running task/attempt identity from PostgreSQL (or an explicitly injected identity loader), resolves only deployment-configured root trust, verifies the parent and attestation, reloads the execution-bound DPAPI capability and HMAC-authenticated manifest, checks the supervisor PID creation time, and confirms the authenticated IPC endpoint is still `running` or `output_draining`. The user-reported focused regression suite passed **56 tests in 0.89s** across live/terminal ACK recovery, ACK outbox, client, output handoff, adapter, and deployment. It never launches a process. Subsequent M31.4 slices now wire this provider into Hermes/OMP adapters only when explicitly configured; the adapters then advertise `LIVE_PROCESS_REATTACHMENT` and require the durable output cursor/reader before restoration. Component verification of the full worker-startup path is pending, as is target-Windows worker-kill/replacement acceptance.


**M31.4 durable output cursor and adapter restoration (verified, 2026-12-23):** Migration 012 and `PostgresSupervisorOutputStore` persist redacted output batches and their capture sequence atomically, with per-execution transaction serialization, digest verification, idempotent identical replay, backward-sequence rejection, and a bounded total-output quota. The detached adapter bridge now restores its cursor and accumulated output from persistence and exposes `restore(request, reconnected)` to rebuild a running in-memory record around the authenticated live client without launching a process. Added focused output-store and adapter-restoration tests. The user-reported focused regression suite passed **61 tests in 0.99s**. The subsequent worker-startup slice now wires running-task discovery, reconnect, and adapter restoration before readiness when explicitly enabled; that slice is awaiting its focused regression run. Target-Windows worker-kill/replacement acceptance remains outstanding, so this implementation is not yet accepted for production restart recovery.
**M31.4 worker startup live-reconnect wiring (implementation added; verification pending, 2026-12-23):** Added optional per-harness reconnect providers to detached Hermes/OMP bridges and the explicit Windows supervisor registry. The deployment factory `create_installed_supervisor_live_reconnect_provider()` builds the authenticated provider from verified deployment trust and the installed DB runtime. A bridge advertises `LIVE_PROCESS_REATTACHMENT` only when that provider is configured, and restoration rejects persistence callbacks that do not expose both a committed `next_sequence` and `output_bytes()` reader. `HarnessExecutionCoordinator.restore_existing()` validates the current running attempt and binds the reconstructed request to its persisted execution ID. `HarnessWorker.recover_next_execution()` rebuilds the task request from current context, restores the adapter record, and only then polls; it never invokes adapter `start()`. `WorkerService(recover_before_ready=True)` performs bounded recovery after the terminal-ACK startup callback and before setting readiness; failures leave the service unready and preserve recovery evidence. `ApplicationRuntime.create_worker_service()` exposes the explicit option. Added regression coverage for provider wiring, durable cursor requirements, coordinator identity checks, worker restore-before-poll ordering, and service readiness ordering. The user-reported focused regression suite passed **121 passed in 1.86s** across output storage/handoff, adapter restoration, live and terminal ACK recovery, deployment/registry composition, execution lifecycle, worker recovery, and worker-service startup ordering. This verifies the component-level startup wiring. A follow-up review found that the PostgreSQL recoverable-candidate selector and lease-acquisition validation still restricted recovery to Codex, and the worker's generic identity gate still expected in-process metadata. The correction now extends both non-locking candidate discovery and transactional lease acquisition to accept only running Hermes/OMP attempts marked `detached_windows_supervisor` with a well-formed trusted root/endpoint/PID identity (and an OMP native session ID). Expired-lease classification also preserves these supervisor-owned executions for retry. The worker validates the detached identity separately from legacy Codex process/manifest/session fields; process-local Hermes/OMP remains ineligible, and terminal reconciliation remains Codex-only. Regression coverage was added to `tests/test_terminal_recovery_claim.py`, `tests/test_worker_recovery.py`, and the opt-in live PostgreSQL suite. The focused recovery regression suite passed: **75 passed in 0.96s** (2026-12-23). The detached supervisor recovery identity path is now verified at the worker/coordinator unit level. The first opt-in live PostgreSQL run exposed a migration-runner defect: semicolons in full-line SQL comments were split into executable fragments. `core/orchestrator/migrations.py` now strips full-line comments before statement splitting, preserving migration file contents/checksums, with regression tests in `tests/test_migrations.py`. The user-reported opt-in live PostgreSQL selector/lease regression then passed **2 passed, 14 deselected in 1.97s**, confirming both Hermes and OMP detached executions are discoverable through the production query and reclaimable through the lease path. The diagnostic identified unescaped regex quantifiers inside Python f-strings; both the endpoint and PID patterns are now escaped in the candidate-discovery and transactional-claim SQL. The migration-runner comment-splitting correction is exercised by the live migration setup; the dedicated parser regression suite should still be run in the broader regression pass. The user-reported combined regression command then passed **91 passed, 2 skipped in 11.82s** across migrations, terminal recovery claims, worker recovery/service, native-session affinity, execution lifecycle, and live PostgreSQL worker integration. The concurrent-claim regression also passed independently (**1 passed, 15 deselected in 1.68s**), confirming exactly one worker acquires the ready-task lease. This closes the current code-level regression pass for the startup live-reconnect wiring and recovery eligibility changes. The two skips remain as reported; this does not replace target-Windows worker-kill/replacement acceptance with real Hermes and OMP executions. Target-Windows worker-kill/replacement acceptance with real Hermes and OMP executions remains outstanding; live reattachment is still opt-in and must not be enabled by default.

**M31.4 installed detached-registry application composition (verified, 2026-12-23):** User-reported focused regression suite: **65 passed in 1.78s** across application composition, registry, launch provider, deployment, ACK recovery/outbox, and worker service tests. This verifies the injected registry reaches the application execution coordinator and the explicit startup recovery wiring remains covered. It does not establish live worker-kill/restart behavior or native supervisor reattachment acceptance. `create_application()` now accepts an explicit `HarnessRegistry`, uses it for the `HarnessExecutionCoordinator`, and retains the ordinary default when omitted. This allows the opt-in `build_windows_supervisor_harness_registry()` to reach the real application runtime instead of remaining an isolated helper. Regression tests cover injected registry identity and rejection of invalid registry values. The installed composition recipe is documented alongside explicit startup recovery. Still requires user-run tests and target-Windows process-restart acceptance.

**M31.4 application worker-factory recovery wiring (verified, 2026-12-23):** `ApplicationRuntime.create_worker_service()` now accepts and forwards the explicit `startup_recovery` callback to `WorkerService`. This closes the application-factory integration gap without changing default worker startup. A regression test verifies that the callback reaches the service unchanged. The user-reported combined regression suite passed **190 passed, 3 skipped in 2.23s**, covering this wiring alongside the recovery, deployment, worker-service, supervisor, and adapter slices. This is composition/component verification, not target-Windows worker-kill/restart acceptance.

**M31.4 restart-time terminal-ACK recovery (component regression verified, 2026-12-23):** Added `integrations/windows_supervisor_ack_recovery.py`. The recovery consumer enumerates pending outbox records, rechecks the task's current attempt and finalized state, resolves only deployment-configured root trust, reopens the root through the retained-parent/attestation checks, loads the DPAPI capability and HMAC-authenticated manifest, verifies task/attempt/harness/endpoint/PID bindings, checks the live supervisor PID creation time to reject PID reuse, and sends the authenticated idempotent ACK. It never launches a new harness or supervisor. Per-record failures leave the outbox row pending. `WorkerService` now accepts an explicit startup-recovery callback and does not become ready until that callback completes; a startup exception leaves it unready and retryable. Added `create_installed_supervisor_ack_recovery()` to deployment composition. It builds the recovery consumer using the installed local database runtime and verified deployment configuration; the caller passes `recovery.recover_pending` to `WorkerService(startup_recovery=...)`. Default worker startup remains unchanged unless this explicit composition is selected. A deployment-factory regression test verifies the database root and injected recovery dependencies. The outbox also revalidates terminal task/attempt identity before recovery ACK. Tests cover successful reconnect, PID-reuse rejection, trusted-handle cleanup, terminal-state revalidation, and startup readiness ordering. The user-reported combined regression suite passed **190 passed, 3 skipped in 2.23s**. The three skips remain opt-in checks and do not establish real process-restart behavior. The target-Windows M31.4 acceptance test must still kill/restart the worker while real Hermes and OMP executions are supervised, prove the replacement worker ACKs the existing supervisor without redispatch, and cover cancellation and negative identity cases before live reattachment is enabled by default.

**M31.4 live reconnect negative-identity hardening (implementation added; verification pending, 2026-12-23):** Added parameterized rejection coverage for authenticated manifest mismatches across execution ID, endpoint ID, supervisor PID, task ID, attempt ID, and harness ID. Each case asserts that reconnect fails before process inspection or authenticated IPC client construction. Added a PID-reuse case that supplies a different OS process creation time and asserts that no IPC client is created. These tests harden the live reconnect trust boundary; they do not substitute for the remaining target-Windows worker-kill/replacement acceptance with real Hermes and OMP processes. Run `tests/test_windows_supervisor_ack_recovery.py` before proceeding to the native acceptance exercise.

**M31.4 live reconnect identity-negative regression (verified, 2026-12-23):** The user-reported `tests/test_windows_supervisor_ack_recovery.py` run passed **11 passed in 0.49s**. Added six authenticated-manifest mismatch cases (execution ID, endpoint ID, supervisor PID, task ID, attempt ID, and harness ID) that assert rejection before process inspection/IPC client construction, plus a PID-reuse case that rejects a different OS process creation time before client construction. Updated `docs/architecture/INDEPENDENT_WORKER_SERVICE.md` to remove the obsolete claim that Hermes/OMP only use process-local adapters. At that point the CLI still lacked installed composition; the subsequent implementation entry below closes that integration gap. The target-Windows worker-kill/replacement acceptance with real Hermes and OMP, cancellation, output continuity, and terminal ACK remains outstanding. Do not enable live reattachment by default.

**M31.4 installed worker CLI composition (implementation added; verification pending, 2026-12-23):** Added `integrations/windows_supervisor_worker_composition.py` to compose Hermes and OMP detached launch providers, PostgreSQL durable output stores, a shared authenticated live-reconnect provider, and terminal-ACK startup recovery against the same verified deployment, `DatabaseRuntime`, worker ID, and root. The supervisor process now runs `integrations.windows_supervisor_entrypoint` as an executable module; its `main()` independently reloads deployment trust using the same installer-supplied directory identity/DACL and file-DACL anchors, then calls `run_installed_supervisor_bootstrap()` with the database config root. The ephemeral bootstrap request/capability remains on the inherited one-shot pipe. `create_application()` now accepts a database-bound `harness_registry_factory`, invoked after the DB runtime is composed and before the execution coordinator is built. `frank worker run` accepts an opt-in deployment config path, selected root ID, and installer-supplied directory identity/DACL plus config-file DACL anchors; it loads the config only through `load_trusted_deployment_config()`, injects the detached registry, and enables ACK recovery plus bounded live recovery before readiness. `frank worker install` accepts the same trust tuple and persists it in the Task Scheduler action arguments, so the scheduled worker is composed identically after logon/watchdog start. Partial trust configuration is rejected; omitting the tuple preserves the default process-local registry. Prepared credentials remain rejected by the detached launch provider pending a dedicated authorized transfer/redaction provider. Added tests for shared DB/deployment composition, CLI trust argument validation/serialization, and scheduled-task argument persistence. Verification pending user-run CLI, composition, scheduler, registry, application, and worker-service regression tests. Target-Windows worker-kill/replacement acceptance with real Hermes and OMP remains mandatory before default enablement.

**M31.4 installed worker CLI and supervisor composition (component regression verified, 2026-12-23):** The user-reported focused regression suite passed **168 passed in 2.37s** across CLI, Windows Task Scheduler, installed worker composition, executable supervisor entrypoint, registry/deployment, ACK recovery, durable output store, adapter restoration, execution lifecycle, worker recovery/service, and capability application. This verifies that the explicit installed CLI path carries the verified deployment trust anchors into the scheduled worker, composes Hermes/OMP detached launch plus durable output and reconnect providers against the application database, runs terminal-ACK and bounded live recovery before readiness, and starts the supervisor through its executable entrypoint. The existing Codex adapter's native recovery capabilities remain unchanged. This is component-level verification only: target-Windows worker-kill/replacement acceptance with real Hermes and OMP executions, including no-redispatch, output continuity, cancellation, and terminal acknowledgement, remains outstanding. Live reattachment remains opt-in and must not be enabled by default.

**M31.4 cancellation after live reattachment (component regression verified, 2026-12-23):** The user-reported focused regression passed **68 passed in 0.86s** across supervisor adapter, worker recovery/service, and execution lifecycle integration. This verifies the restored adapter uses the existing authenticated supervisor for cancellation, reports a cancelled terminal result, and retains output continuity across restoration. This remains component-level verification; target-Windows worker-kill/replacement acceptance with real Hermes and OMP executions is still required. Added a regression that restores an adapter record around an already-authenticated supervisor client and durable output cursor, sends cancellation through that existing supervisor endpoint, then verifies terminal status is reported as cancelled while pre-restart and post-cancel output remain continuous. The test explicitly fails if restoration attempts a new launch. This covers the adapter cancellation boundary; worker-level task-control delivery and target-Windows cancellation during a real replacement-worker run remain part of native acceptance.

**M31.4 native worker-process crash/replacement acceptance harness (implementation added; target-Windows verification pending, 2026-12-23):** Added an opt-in process-level integration harness. A first worker subprocess dispatches a real Hermes or OMP execution through the installed detached-supervisor composition; the parent waits for durable output, forcibly terminates only the worker process, waits for its lease to expire, and starts a replacement worker with pre-readiness recovery enabled. Acceptance requires exactly one recovered session, unchanged attempt and supervisor PID/endpoint/root identity, no new attempt or redispatch, preservation of the durable pre-crash output prefix, successful real harness completion with a unique output marker, and an acknowledged terminal-ACK outbox row. The helper process and run procedure are documented in `WINDOWS_SUPERVISOR_BOOTSTRAP.md`. This is deliberately opt-in and requires Windows, live PostgreSQL, installed Hermes/OMP, and installer-verified deployment trust anchors. It has not yet been run on the target machine; no native restart acceptance is claimed until both harnesses pass. The installed PostgreSQL credential boundary explicitly permits `supervisor.output_persist`, `supervisor.output_recover`, and `supervisor.live_reconnect` in the local operation allowlist and all four credential-policy layers. Review of the process-level path found and fixed the missing live-reconnect lookup permission before target-machine execution; focused policy coverage now includes all three operations. The acceptance worker now uses a temporary isolated harness workspace and has a stop-file shutdown path that asks surviving worker processes to drain active sessions during cleanup; a portable helper-compilation/cleanup regression was added. The user-reported regression after the live-reconnect permission and cleanup hardening passed **35 passed in 0.88s** across output store, installed worker composition, deployment, ACK recovery, and restart-helper structural checks. This remains component verification only; native Windows worker-process restart acceptance is still outstanding. This is component verification only; it does not exercise an actual worker process restart. Operator cancellation during reattachment remains a separate native acceptance case.

**M31.4 first-time per-user supervisor deployment provisioning (implementation added; native Windows verification pending, 2026-12-23):** Added `integrations/windows_supervisor_provisioning.py` and the explicit `frank worker provision-supervisor --root-id ...` command. The create-once workflow opens the existing per-user Frankenstein data root using handle-anchored traversal, creates a dedicated `supervisor` directory, applies and verifies a protected allow-list DACL for SYSTEM, Administrators, and the current interactive account, creates the execution root through `WindowsSupervisionRootProvisioner`, persists the DPAPI root attestation, writes a protected deployment JSON, and reloads it through the same trusted deployment reader used by worker startup. The command emits the exact six installer trust arguments required by `worker install` and `worker run`; it never guesses trust anchors or adopts an existing supervisor directory. A failed partial bootstrap is deliberately left for operator inspection rather than path-based cleanup. Added CLI parsing and portable structural tests, and documented the operator workflow. The user-reported portable regression suite passed **91 passed, 6 skipped in 1.48s** across CLI, root attestation, deployment loading, provisioning structure, and Windows handle-adapter tests. This verifies portable contracts only; the first native Windows provisioning run must still validate pywin32 handle ACL writes, DPAPI attestation, and deployment read-back before restart acceptance can proceed. The user then successfully ran `frank.exe worker provision-supervisor --root-id frankenstein-worker-01` on Windows. The command completed and reported the deployment config and execution root; because the provisioning function only returns after protected-handle ACL application/read-back, DPAPI attestation storage, and trusted deployment-config reload/equality verification, this is the first native provisioning success. The end-to-end real worker-process restart acceptance test remains pending.


**M31.4 detached supervisor interpreter/handle-inheritance correction (component regression verified, 2026-12-23):** The first native acceptance attempt showed the worker remained healthy but detached dispatch failed before supervisor registration. The diagnostic identified the Windows virtual-environment `python.exe` redirector as the launch boundary: it can create a second interpreter process that does not own the restricted inherited bootstrap handles. The installed composition now launches the base interpreter corresponding to the worker environment and explicitly supplies the venv `Lib/site-packages` plus package working directory through `PYTHONPATH`. The focused launch/composition/process-launcher/bootstrap-transport regression passed **14 passed, 1 skipped in 0.78s** (user-reported). This verifies the component correction; the native Hermes worker-kill/replacement acceptance must be rerun to establish successful supervisor startup and dispatch. OMP acceptance remains outstanding, and live reattachment remains opt-in.


**M31.4 bootstrap-pipe failure diagnostics (component regression verified, 2026-12-23):** The subsequent native Hermes attempt reached the same early failure boundary, with the durable dispatch diagnostic now identifying `BrokenPipeError` / `[WinError 109] WriteFile(bootstrap pipe) failed`. This proves the child closed its inherited request-pipe read end before consuming the bootstrap frame; it still did not register a supervisor or launch Hermes, so no worker crash/replacement occurred. The process launcher now checks whether the child has exited when request transmission fails and, when available, reports its native Windows process exit code instead of hiding the startup failure behind the pipe error. A regression covers the broken-pipe/exit-code path. The user-reported process-launcher suite passed **6 passed, 1 skipped in 0.48s**. Next step is to rerun native Hermes acceptance and use the child exit code to isolate the remaining startup failure. The provisioned per-user supervisor deployment is create-once and must not be reprovisioned.

The launcher diagnostic now waits up to 1.5 seconds on the retained native process handle after a broken request-pipe write. The focused launcher regression was run on Windows and passed: **7 passed, 1 skipped in 0.47s** (2026-12-23). It reports the child exit code if termination completes during that bounded window, or explicitly reports that the child remained alive. This addresses the race between `ERROR_BROKEN_PIPE` and process-object signalling; the wait does not change launch or cleanup behavior.


**M31.4 pre-bootstrap child failure reporting (implementation added; verification pending, 2026-12-23):** The next native Hermes attempt established that the detached supervisor exits with code 1 before consuming the bootstrap request, while the worker remains healthy and no harness is launched. The entrypoint now attempts to send a bounded error type and sanitized one-line detail over the already-inherited readiness pipe when argument/trust-config setup fails before request consumption. The parent reads this diagnostic only after its retained process handle confirms child exit; no traceback, bootstrap payload, environment values, or credentials are transmitted. Regression coverage was added for the transport, launcher propagation, and entrypoint failure hook. This is diagnostic instrumentation only; the process-level restart acceptance remains blocked at initial detached dispatch until the user-run focused regression and subsequent native acceptance identify and clear the startup failure. The existing create-once deployment must not be reprovisioned.

**M31.4 pre-bootstrap child failure reporting (component regression verified, 2026-12-23):** The user-reported Windows regression passed **14 passed, 1 skipped in 0.53s** across the installed entrypoint and native process launcher, following the broader bootstrap transport/entrypoint/launcher run of **18 passed, 1 skipped in 1.37s**. Review found that the entrypoint removed the inherited pipe-handle environment values before its pre-bootstrap exception handler ran; the handler therefore could not reliably send the sanitized startup diagnostic. The entrypoint now retains a private copy solely for the bounded failure report, while the operational environment values are still removed before request processing. The regression asserts that the preserved values are supplied to the diagnostic hook. Native Hermes dispatch/restart acceptance remains outstanding; the next run should reveal the child-side startup exception instead of only exit code 1. Do not reprovision the existing create-once deployment.

**M31 detached supervisor Python environment bootstrap (component regression verified, 2026-12-23):** User-reported regression passed **17 passed, 1 skipped in 0.81s** across the new `windows_supervisor_python_bootstrap` module, installed worker composition, entrypoint, and native process launcher. The bootstrap now initializes the worker virtual environment's `Lib/site-packages` with `site.addsitedir()` in the base-interpreter child before importing the installed supervisor entrypoint. This processes pywin32 `.pth` setup that plain `PYTHONPATH` does not, addressing the native acceptance diagnostic `Install the optional windows-service dependencies for Windows ACL support`. The real Hermes/OMP worker-kill/replacement acceptance remains outstanding.

**M31.4 Hermes first-output acceptance deadline correction (implementation added; verification pending, 2026-12-23):** Standalone Hermes verification against the configured Unsloth/Qwen4 endpoint succeeded with exit code 0, but took 429.8 seconds before completion and emitted its first visible stream chunk only after approximately 429 seconds. The restart acceptance's previous 90-second durable-output wait therefore rejected a healthy, slow-prefill run before exercising worker termination or replacement. The acceptance test now has a separate `FRANKENSTEIN_SUPERVISOR_FIRST_OUTPUT_TIMEOUT_SECONDS` setting (720 seconds by default for Hermes, 900 for OMP), bounded by the existing overall harness timeout (900 seconds by default). A single absolute overall deadline now covers the acceptance phases, preventing phase-specific waits from accumulating beyond the configured run budget. The operator guide documents the setting. This is a test-deadline correction, not a change to runtime dispatch/reconnect behavior; the native Hermes worker-kill/replacement acceptance must be rerun before claiming success.


**M31.4 terminal-ACK journal discovery diagnostics (component regression verified, 2026-12-23):** The native Hermes worker-restart acceptance now reaches the intended full execution path: Hermes completes, the output marker is durably captured, the replacement worker reattaches to the original supervisor, and the task/attempt finalize successfully. The remaining failure is supervisor terminal ACK persistence. The lifecycle reported the bounded code `journal_discovery_failed`; journal discovery has now been split into directory verification, child-name enumeration, and authenticated record verification, with safe stage codes propagated through lifecycle, control-plane, and client validation. The user-reported focused Windows regression passed **92 passed in 1.15s** across process supervision, lifecycle, control, client, and related tests. This is diagnostic/component verification only: the native acceptance still needs another run to identify the exact failing journal operation and verify durable ACK. Do not treat the completed task or worker reattachment as proof that terminal ACK is complete.

### M31 — detached Windows supervisor restart acceptance (Hermes verified)

**Status: target-Windows Hermes acceptance complete (2026-12-23).** The native
`test_windows_worker_process_restart_reattaches_real_detached_supervisor`
acceptance passed with the installed Hermes/Qwen4 harness (1 passed, 16
deselected; 562.86 seconds). It exercised detached launch, durable output
capture, forced termination of the original worker, replacement-worker startup,
reattachment to the same live supervisor and execution, output continuity,
terminal task/attempt finalization, and durable supervisor terminal ACK. The
replacement did not redispatch or create a second harness execution.

The acceptance exposed a Windows handle-rights defect: trusted directory
handles lacked `FILE_LIST_DIRECTORY` (`0x0001`), preventing
`NtQueryDirectoryFile` from enumerating authenticated journal records during
terminal ACK. Directory-handle access was corrected while retaining explicit
per-file access masks and handle-relative traversal. The focused Windows ACL
handle and NT-relative-open regression suite passed 70 tests in 0.68 seconds.

This verifies the configured Windows Hermes deployment only. OMP restart
acceptance remains outstanding and must be run separately before claiming
equivalent OMP restart behavior. Detached supervision remains explicit
deployment composition; this result does not enable it by default.


**M31.4 native worker-kill/replacement acceptance — both harnesses verified (2026-12-23):** The opt-in target-Windows integration test `test_windows_worker_process_restart_reattaches_real_detached_supervisor` passed with both installed native harnesses against the same create-once, provisioned supervisor deployment: Hermes/Qwen4 **1 passed, 16 deselected in 562.86s**, and OMP/Qwen4 **1 passed, 18 deselected in 163.16s**. Both runs forced termination of the original worker after durable output appeared, started a replacement worker, reattached to the same detached supervisor and native execution, preserved the durable output prefix, completed the task/attempt, and persisted the terminal ACK without creating another attempt or redispatching. No supervisor reprovisioning was performed or required. This closes the M31.4 two-harness worker-process restart acceptance gate on the target Windows machine. Detached supervision remains explicit and opt-in; do not enable it by default. Cancellation-after-reattachment and identity-negative/PID-reuse behavior remain covered by their focused component regression suites and are not claimed as separate native process-restart scenarios.


**Child-task resource reuse boundary:** No dedicated child-task creation or
resource-inheritance service currently exists. A future explicit reuse
workflow must verify the parent's package, install content into the child's
task-ID namespace, and persist the child's own pin; copying a reference alone
cannot satisfy task-store isolation. It must define compensation/retention
behavior if package installation succeeds but child-task persistence fails.
No implicit inheritance or cross-task resolution is introduced.

**Task-resource publication interruption verification (2026-12-23):** The
user-reported focused `test_task_resource_store.py`,
`test_task_resource_retention.py`, `test_resource_service.py`, and
`test_resource_updates.py` run passed **76 tests with 3 skipped in 11.81s**.
A new failure-injection regression forces atomic package publication to fail
and verifies that the published package is absent, the temporary staging
directory is cleaned up, and a subsequent read-only inventory is complete and
empty. Existing inventory checks continue to classify crash-left staging
directories and valid packages without persisted task pins as incomplete or
unreferenced evidence respectively. This verifies the injected publication
exception path; it does not simulate abrupt process termination or coordinate
task-row persistence with package installation. Pruning remains disabled.

**Task retry and parent/child retention verification (2026-12-23):** The
user-reported focused `test_task_resource_retention.py`,
`test_resource_service.py`, `test_resource_updates.py`, and
`test_task_resource_store.py` run passed **75 tests with 3 skipped in
10.92s**. The added regression confirms parent and child task rows contribute
their own persisted resource pins independently to the inventory. Retries are
additional attempts on the same task and retain that task's persisted request
pins; parent linkage does not itself copy or inherit resource packages into a
child. The inventory preserves repository row order and does not infer
lineage-based package sharing. This is read-only inventory evidence; pruning
remains disabled.

**Task-resource retention and terminal-task lifecycle audit (verified, 2026-12-23):** The task repository exposes no task deletion or archival operation; terminal outcomes are represented by task status transitions. The retention reference query enumerates all persisted task rows and selects only task IDs plus request JSON, without filtering on status. A regression asserts the query has no status predicate, so tasks in terminal states continue protecting their pinned task-resource packages. User-reported focused resource regression: **74 passed, 3 skipped in 10.97s**. This establishes current repository behavior; it does not define a future archival/deletion policy or authorize pruning.


**Coordinated task-resource submission (verified, 2026-12-23):** Added
`OrchestrationService.create_task_with_resources(request, resources)` and
wired the application task-resource store into the orchestration service.
The API validates that supplied text content maps exactly to the resource IDs
pinned by the request, authorizes project access before filesystem writes,
installs all checksum-verified packages under the newly allocated task ID,
then persists the task row only after package installation succeeds. The
existing `create_task()` API remains unchanged. User-reported combined
regression across task-resource submission, store, retention, resource service,
application context, and orchestration authorization passed **105 passed,
2 skipped in 6.38s**. Failure-injection coverage verifies that persistence
failure or partial package-install failure leaves already-published packages
identifiable as unreferenced rather than silently deleting them. This is not
an atomic transaction spanning the filesystem and PostgreSQL; no automatic
compensation or pruning is performed. Callers using the legacy
`create_task()` path with task-resource pins remain responsible for ensuring
those packages are already installed.


**M28.48 — fixed GitHub broker service composition (implementation added; verification pending):** Added a narrow composition helper that binds an already trusted `GitHubRepositoryMetadataOperation` to exactly one immutable broker registration and a persisted task/attempt context factory. Added composition regressions for the exact operation allowlist and rejection of arbitrary handler types. This is a reusable deployment composition seam, not automatic project registration discovery: the installed worker still needs trusted project registration, resolver/authorization, audit-storage construction, and an explicit lifecycle factory callback. No credential delivery is enabled by default. Tests are added but intentionally not run pending the user's consolidated regression pass.


**M28.49 — task-scoped GitHub broker callback composition (implementation added; verification pending):** Added a supervisor-compatible callback factory around a deployment-owned task/attempt operation resolver. It validates selectors, converts resolver failures to stable safe errors, rejects missing or wrong handler types, and composes only the fixed GitHub metadata operation. The resolver remains responsible for authoritative project registration lookup; this does not introduce model-controlled selectors or automatic credential delivery. Added tests; not run pending the consolidated regression pass.


**M28.50 — persisted project-bound GitHub operation selection (implementation added; verification pending):** Added a concrete supervisor callback factory backed by the task repository's single-statement task/attempt snapshot. It verifies executing/current/running/dispatch-started state and selects only from an immutable project-ID-to-handler allowlist whose keys must match each handler's trusted project registration. Unregistered projects and stale attempts fail closed before child resume. Credential references, four-layer authorization policies, provider registries, and project audit-storage construction remain application-owned prerequisites; the service independently revalidates execution identity for each request. Tests added; not run pending consolidated regression.


**M28.50 hardening:** Expanded the project-selection regressions to cover dispatch-not-started rejection, repository failure sanitization, and immutability of the configured project allowlist after composition. Invalid persisted project identity is rejected before allowlist lookup. The expanded tests remain unrun by design.


**M28.51 — initialized project-handler composition gate (implementation added; verification pending, 2026-12-23):** Hardened both the fixed GitHub metadata service factory and the immutable project allowlist constructor. A handler must now carry a real immutable `GitHubRepositoryRegistration`, a `CredentialResolver` with an execution lease registry, and project-scoped `CredentialAuditStorage` owned by exactly the registered project. This prevents an uninitialized `GitHubRepositoryMetadataOperation` instance or a handler with mismatched audit ownership from entering the project allowlist and defers no such failure until child execution. Added regressions for direct service composition and project allowlist construction. Tests remain intentionally unrun pending the consolidated regression pass. This validates the operation's structural composition boundary; it does not replace the resolver's four independent authorization policies, project-scoped reference lookup, lifecycle enforcement, or provider registry.


**M28.52 — project credential graph validation (implementation added; verification pending, 2026-12-24):** The broker composition boundary now requires the complete trusted project credential graph before a handler can be registered: all four independent authorization policies, the exact credential reference in the selected project's registry, an explicit provider registration for that reference, an execution lease registry, project-owned lifecycle storage, and project-owned audit storage. This prevents incomplete or cross-project credential dependencies from being deferred until the first model invocation. Added regressions for a missing authorization layer and mismatched lifecycle owner, and replaced structural test doubles with real resolver/policy/registry/lifecycle components. Runtime authorization and lifecycle checks remain in place; broker delivery remains disabled by default. Tests intentionally unrun pending the consolidated regression pass.


**M28.53 — explicit project operation and installed-worker composition (implementation added; verification pending, 2026-12-24):** Added a trusted builder that loads the project credential reference and four-layer authorization policy, narrows the resolver to the one configured project credential, requires an explicit provider, and constructs matching project lifecycle storage, audit storage, and execution lease registry. The project policy must explicitly allow the exact registered credential and fixed GitHub metadata operation. Added an installed Windows deployment factory that builds the local PostgreSQL task repository and binds the immutable project operation allowlist to persisted task/attempt selection. The caller must explicitly pass the callback into `run_installed_supervisor_bootstrap`; the normal installed entrypoint still leaves it unset. Added deployment-builder and installed-factory regressions. Tests remain intentionally unrun; no native AppContainer MCP acceptance is claimed.



**M28.56 — explicit project broker credential lifecycle bootstrap (implementation added; verification pending, 2026-12-24):** Added a separate trusted initialization helper for the fixed project GitHub metadata operation. Composition no longer needs to imply credential activation: the credential remains unusable until a caller supplies a matching project/credential lifecycle request, all four exact-match policy layers permit the `initialize` operation, the configured provider successfully resolves the reference, and the lifecycle manager durably writes the active record behind its audit and transaction barriers. Added regressions for successful explicit initialization, project mismatch, and policy denial. The broker builder itself remains side-effect-free with respect to lifecycle activation; no harness configuration or default credential delivery is enabled. Tests intentionally remain unrun pending the consolidated regression pass.



**M28.57 — explicit project broker credential revocation (implementation added; verification pending, 2026-12-24):** Added a separate trusted revocation helper for the fixed project GitHub metadata operation. It accepts only a lifecycle request matching the registered project and credential, requires all four policy layers to allow `revoke`, and delegates durable state transition plus active-lease invalidation to the existing lifecycle manager. Added a regression covering initialization followed by persistent revocation. Revocation does not modify provider-side secret material and is not exposed as a harness operation. Tests remain intentionally unrun pending the consolidated regression pass.


## M32.1 — Environment Manager contract regression baseline (implementation added; verification pending, 2026-12-24)

- Added `tests/test_environment_manager.py` to establish focused regression coverage for dependency declaration validation, deterministic integration dependency deduplication, service registry ordering, healthy-service reuse, Frankenstein-owned service startup, user-owned service protection, persistent-service shutdown protection, missing adapters, and adapter identity validation.
- This is a test/contract baseline only. It does not claim that dependency installation, service readiness, recovery, ownership discovery, or CLI lifecycle workflows are complete or verified.
- The existing Environment Manager already contains isolated Python dependency installation, integration enablement, and service lifecycle primitives. The next implementation slices must build on these existing services rather than create a parallel manager: complete lifecycle inspection/diagnostics first, then expose stable headless application-service operations before Control API work.
- Tests are intentionally not run pending the user's consolidated regression pass.


## M32.2 — Aggregated managed-service diagnostics (implementation added; verification pending, 2026-12-24)

- Added ServiceManager.diagnose_services() to return a deterministic health result for every registered service. Missing adapters are represented as unknown; exceptions from one adapter are isolated as failed and sanitized to the exception type.
- Updated frank doctor to consume the aggregate and return a non-zero result for unknown, degraded, unhealthy, or failed service states. A single unavailable optional adapter no longer aborts inspection of the remaining services.
- Added regressions for missing-adapter continuation and exception isolation/redaction. Tests remain unrun pending the consolidated regression pass.


## M32.3 — Headless Environment Manager application boundary (implementation added; verification pending, 2026-12-24)

- Added an immutable typed environment diagnostic snapshot covering deduplicated dependencies, integration status, managed-service health, and manager closure state. Dependency/integration inspection errors are isolated and sanitized; the snapshot is read-only.
- Added ApplicationRuntime methods for environment inspection, managed-service listing and inspection, startup, and shutdown. Lifecycle calls return both the adapter operation result and separately observed state; startup requires confirmed readiness/health and shutdown requires a stopped state.
- Hardened ServiceManager adapter postconditions: an adapter cannot report successful install/start/stop unless it reports the corresponding installed/ready/stopped state.
- Added regressions for false-success service adapters. Tests remain unrun pending the consolidated regression pass.


## M32.4 — Standalone Environment Manager CLI (implementation added; verification pending, 2026-12-24)

- Added `frank environment inspect` for read-only dependency, integration, and service diagnostics through the shared ApplicationRuntime snapshot.
- Added `frank environment plan [INTEGRATION...]` as a dry-run installation plan.
- Added explicit `frank environment install [INTEGRATION...]` with optional `--offline` and `--wheelhouse`; activation policy remains unchanged and any failed integration produces a non-zero exit code.
- Added CLI parsing, read-only planning, snapshot delegation, and failed-install exit-code regressions. Tests remain unrun pending the consolidated regression pass.


## M32.5 — Shared application-service ownership and diagnostic hardening (implementation added; verification pending, 2026-12-24)

- Routed CLI service listing/inspection/diagnostics/start/stop and environment planning/installation through ApplicationRuntime when composed; direct manager fallback remains for non-composed utility/test contexts.
- Exported the immutable EnvironmentDiagnosticSnapshot as a public environment contract.
- Sanitized integration runtime inspection exceptions to exception type only, preventing arbitrary adapter exception text from disclosing local paths/configuration in environment diagnostics.
- Added snapshot completeness, diagnostic redaction, and application-boundary delegation regressions. Tests remain unrun pending the consolidated regression pass.


## M32.6 — Bounded non-destructive service recovery (implementation added; verification pending, 2026-12-24)

- Added explicit ServiceManager.recover() with a strict one-to-three attempt bound. Only explicit transient adapter failures are retried while inspection confirms a startable state.
- Exceptions and failed readiness checks stop recovery immediately. No automatic stop, process kill, or restart is performed; user-owned services are refused.
- Exposed recovery through ApplicationRuntime and `frank services recover ID --attempts N`.
- Added transient retry, readiness-failure no-restart, user-owned refusal, and attempt-bound regressions. Tests remain unrun pending the consolidated regression pass.


## M33.1 — Shared Control API contracts and in-process dispatcher (implementation added; verification pending, 2026-12-24)

- Added immutable transport-neutral contracts for commands, results, structured errors, replay-friendly events, and long-running operation snapshots. Payloads accept only finite JSON values and are recursively frozen.
- Added an in-process ControlApi dispatcher over ApplicationRuntime for environment inspection/planning, service listing/inspection/start/stop/recovery, and explicit integration installation.
- Commands reject unexpected fields; mutating operations require an injected authorizer and fail closed when none is configured. Errors are normalized and sanitized without exposing internal exception text.
- No HTTP framework, network listener, persistence store, event broker, or dashboard dependency was introduced. Transport remains deliberately deferred.
- Added contract, dispatch, authorization, validation, and error-sanitization regressions. Tests remain unrun pending the consolidated regression pass.


**M33.1 hardening — command outcome and data minimization (implementation added; verification pending, 2026-12-24):** Control results now reflect failed underlying service operations and partial integration-install failures instead of reporting dispatch success. The response normalizer recursively serializes immutable dataclasses, redacts local runtime paths, and withholds raw adapter diagnostics. Tests were added for typed snapshot serialization, failure propagation, and path/diagnostic redaction; not run pending consolidated regression.


## M33.2 — Durable Control operation and event lifecycle (implementation added; verification pending, 2026-12-24)

- Added PostgreSQL migration 013 for durable operation snapshots and ordered per-operation events.
- Added `PostgresControlStore` with transactional operation creation, constrained state transitions, version checks, event append, progress updates, and paginated replay.
- Event sequence allocation occurs under the parent operation row lock. State changes and lifecycle events commit atomically; terminal operations cannot be mutated or receive later events.
- Store is non-owning and uses the caller-managed `DatabaseRuntime`; it does not apply migrations or create an independent connection pool.
- Added tests for creation, reads, replay, state transitions, progress, optimistic concurrency, failure metadata, and missing/terminal operation handling. Tests remain unrun pending consolidated verification.


**M33.2 follow-on — authorized reconnect reads (implementation added; verification pending, 2026-12-24):** The Control API now optionally composes the durable store and exposes authorized `operations.get` and `operations.events` commands. Event replay is cursor-based and bounded; operation queries fail closed without an injected authorizer or configured store. Regression coverage added; tests remain unrun.


**M33.2 hardening — lifecycle validation (implementation added; verification pending, 2026-12-24):** Progress is preserved across non-progress transitions and success finalizes progress at 100%. Store identifiers and event envelopes are validated before database access; optimistic versions reject booleans and non-positive values. Operation/result contracts reject inconsistent error states. Regression coverage includes replay cursors and terminal-event rejection. Tests remain unrun.


**M33.2 concurrency contract refinement (implementation added; verification pending, 2026-12-24):** Exposed the persisted operation version in the public `ControlOperation` snapshot and included it in store reads and transition results. This lets reconnecting clients supply the actual version to optimistic transition checks rather than relying on a hidden database field. Tests added; not run.


## M33.3 — Durable tracked mutation execution (implementation added; verification pending, 2026-12-24)

- Added opt-in `ControlApi.dispatch_tracked` for authorized mutating commands.
- Persists queued and running states before invoking the existing application service, then persists succeeded/failed terminal state with the normalized result/error.
- Caller-supplied operation IDs prevent duplicate execution: reused IDs are rejected and must be inspected via `operations.get`; they do not replay side effects or disclose prior results.
- The existing direct `dispatch` API remains unchanged for callers that do not opt into durable tracking.
- This is synchronous tracked execution, not a background queue. An interruption after the running transition remains visible as running and is not blindly retried. Domain-specific reconciliation is required before any retry of external side effects.
- Added regression tests for success, failure persistence, duplicate guard, and authorization-before-persistence. Tests remain unrun pending the consolidated pass.


**M33.3 follow-on — operation discovery (implementation added; verification pending, 2026-12-24):** Added bounded PostgreSQL operation listing with optional lifecycle-state filtering and an authorized `operations.list` Control API command. This allows clients to discover queued/running work after reconnecting before inspecting individual snapshots and event streams. Regression coverage added; tests remain unrun.


**M33.2 lifecycle invariant refinement (implementation added; verification pending, 2026-12-24):** Running-state progress events now require an explicit percentage and reject regressions. Successful completion still finalizes progress at 100%. Regression coverage added; tests remain unrun.


## M33.4 — Authenticated Control command identity binding (implementation added; verification pending, 2026-12-24)

- Added `AuthenticatedControlAuthorizer`, adapting the existing trusted `AuthenticatedPrincipalProvider` contract to the Control API callback.
- Verifies authenticated-at/expiry bounds, exact actor-to-subject binding, and rejects sensitive authorization payload fields.
- Delegates command-specific permission to an injected policy callback and fails closed on provider/policy errors.
- Exported the adapter from `core.control`; added regression tests for valid identity, actor spoofing, expired/future assertions, sensitive payloads, and policy failure.
- Production identity-provider and policy composition remain explicit application setup; no implicit identity trust or default allow policy was introduced. Tests remain unrun pending consolidated verification.


## M33.5 — Evidence-gated interrupted-operation reconciliation (implementation added; verification pending, 2026-12-24)

- Added `ControlOperationResolution` and `ControlOperationReconciler` with an injected authoritative domain outcome resolver.
- Reconciliation is permitted only for `running` operations; queued and terminal operations are rejected.
- A resolver must return a conclusive `succeeded` or `failed` outcome plus an evidence reference. Unknown outcomes leave the operation running.
- Terminal transition uses the observed operation version, so concurrent state changes prevent stale reconciliation.
- Evidence reference and observation timestamp are persisted in the same terminal lifecycle event. Event metadata cannot overwrite reserved lifecycle fields.
- Added authorized `operations.reconcile` Control API command; it is unavailable unless an explicit reconciler using the API's same operation store is configured.
- No automatic retry, command replay, or process restart is performed. Added regression tests for confirmed success/failure, unknown outcomes, invalid states/evidence, authorization, and audit-event integrity. Tests remain unrun pending the consolidated verification pass.



## M33.6 — Exact-type operation outcome resolver registry (implementation added; verification pending, 2026-12-24)

- Added `ControlOperationResolverRegistry` as an explicit dispatcher from exact durable `operation_type` values to domain-owned outcome resolvers.
- Rejects duplicate/malformed registrations, missing resolver types, non-`ControlOperation` inputs, and resolver results that are not `ControlOperationResolution` values.
- Unknown operation types remain unresolved; there is no generic success/failure inference or side-effect retry. Exported the registry from `core.control`.
- Added focused registry contract tests for exact dispatch, unknown types, duplicate registration, invalid handlers/results, and explicit failure outcomes. Tests remain unrun pending the consolidated regression pass.
- **Dependency resolved in M33.7:** migration 014 and the allowlisted `request_context` now persist the safe service/integration selectors. Concrete managed-service and inspectable-integration resolvers, plus their explicit Environment Manager composition helper, are implemented in M33.7. Unobservable external integrations intentionally remain unresolved.


## M33.7 — Safe operation request context and managed-service reconciliation (implementation added; verification pending, 2026-12-24)

- Added migration 014 with a JSON-object `request_context` column on durable Control operations.
- Extended `ControlOperation` and `PostgresControlStore` to validate, persist, and return immutable JSON request context.
- `ControlApi.dispatch_tracked` extracts only allowlisted selectors: service identifier for `services.start/stop/recover`; integration identifiers (or `null` for the default set) for `integrations.install`. It does not persist wheelhouse/local paths, credentials, arbitrary command payloads, or installation flags.
- Added `ManagedServiceOutcomeResolver`: start/recover require fresh `health_check` evidence of ready+healthy; stop requires fresh inspection of stopped/not-installed. Known non-target states resolve to explicit failure; transitional/unknown/mismatched observations remain running and unresolved.
- Resolver performs inspection only. It does not replay service commands, retry, restart, or terminate processes. Compose through the exact-type registry for `services.start`, `services.stop`, and `services.recover`.
- Added tests for request-context persistence/redaction, migration ordering, service success/failure/ambiguity, operation mismatch, and identity mismatch. Tests remain unrun pending consolidated verification.
- Integration installation now has a concrete resolver for integrations with authoritative installed-state inspection; external tools without that contract remain unresolved.


**M33.7 follow-on — integration installation outcome resolver (implementation added; verification pending, 2026-12-24):** Added `ManagedIntegrationInstallOutcomeResolver` using fresh `EnvironmentManager.inspect_integration` observations for each explicit or default-install selector. It succeeds only when every selected integration is confirmed installed, fails when any is confirmed not installed, and leaves the operation unresolved if any status is unknown/unobservable, the selector set is empty, or identity mismatches. The evidence reference hashes the exact ordered selector/status observations. External integrations without an authoritative installed-state check remain intentionally unresolved. Added tests; not run pending consolidated verification.

**M33.7 composition follow-on (implementation added; verification pending):** Added `create_environment_operation_resolver_registry(environment_manager)` to wire the concrete service and integration resolvers to their exact operation types in one explicit composition step. The caller still owns durable store/reconciler/API composition; no automatic background recovery is enabled. Added a composition regression test; not run.

## M33.8 — Reconnect and single-flight operation recovery (implementation added; verification pending, 2026-12-24)

- Added authorized `operations.reconnect`, returning the latest operation snapshot, bounded events after the caller's exclusive sequence cursor, the next cursor, and a `has_more` hint. Existing get/list/events remain available.
- Added a non-blocking PostgreSQL session advisory lock keyed by operation ID and shared by tracked dispatch and recovery. It spans the original command handler or authoritative outcome inspection plus terminal write, preventing reconciliation of an active command and concurrent duplicate dispatch, without holding a database transaction open during external work.
- Reconciliation re-reads the operation only after acquiring the lock, then retains the expected-version terminal transition as a final stale-write guard. Lock contention returns an operation conflict; if the original process dies, PostgreSQL releases its session lock while the durable operation remains running and becomes eligible for explicit reconciliation. Unknown outcomes release the lock and leave the operation running.
- Added tests for reconnect authorization/cursors, lock acquisition/contention/release, and concurrent single-flight reconciliation. Tests remain unrun pending consolidated verification.


## M33.9 — Crash-window closure and reconnect pagination (implementation added; verification pending, 2026-12-24)

- Replaced the two-transaction queued-then-running dispatch preamble with `PostgresControlStore.create_running_operation`. It inserts the running snapshot and both queued/running lifecycle events atomically before invoking the external command handler. A crash before commit leaves no operation and no side effect; a crash after commit leaves a recoverable running operation.
- Added a simulated terminal-persistence-loss acceptance test: the command side effect occurs once, terminal persistence fails, the durable operation remains running, and explicit authoritative reconciliation completes it without replaying the side effect.
- Corrected reconnect pagination to fetch one lookahead event, so `has_more` is accurate even when a final page is exactly full. Added multi-page and final-page tests.
- Fixed a missing import in the resolver-registry tests discovered during source review. Tests remain unrun pending consolidated verification.


## M33.10 — Snapshot-consistent reconnect and pre-side-effect persistence guard (implementation added; verification pending, 2026-12-24)

- Added `PostgresControlStore.reconnect_operation` to read the operation snapshot and a bounded event page in one read-only PostgreSQL repeatable-read transaction. Reconnect no longer combines independently timed snapshot and event queries.
- Reconnect reads one lookahead event within the same snapshot, then returns only the requested page and an exact continuation flag.
- Added tests for snapshot/event reconnect reads, final-page pagination, and refusal to begin a service side effect when the atomic running-record transaction cannot commit.
- Verification remains deferred to the consolidated test pass.


## M33.11 — Advisory-lock transaction boundary hardening (implementation added; verification pending, 2026-12-24)

- Session-level PostgreSQL advisory-lock acquisition and release each run in a short transaction that is explicitly committed before external work and after unlock. This ensures the lock spans execution/recovery without leaving a long-lived database transaction open.
- Added coverage that acquisition is committed before entering the critical section, release is committed on normal exit, and the lock is still released when the handler raises.
- Tests remain unrun pending consolidated verification.


## M33.12 — Live PostgreSQL recovery acceptance coverage (implementation added; verification pending, 2026-12-24)

- Added opt-in `tests/test_live_postgres_control_operations.py` using the existing Windows local PostgreSQL integration setup and a fresh disposable schema per module.
- Covers atomic running-snapshot/event persistence and reconnect replay against real PostgreSQL; forces the second lifecycle event insert to fail and verifies the operation row plus first event both roll back; verifies advisory-lock contention across independent PostgreSQL sessions, operation-key isolation, and release/reacquisition.
- Tests are not run. The suite remains opt-in under `FRANKENSTEIN_POSTGRES_INTEGRATION=1` and will be included in the consolidated verification pass.


## M33.13 — Control store credential-boundary integration (implementation added; verification pending, 2026-12-24)

- Source review found that the new Control store connection purposes were not yet included in the local database runtime's strict operation allowlist or the four-layer credential authorization policy. This would block the real PostgreSQL Control workflow despite unit-level store coverage.
- Added the nine exact Control connection purposes to `_ALLOWED_OPERATIONS` and the user, project, task, and harness policy layers, scoped to the existing local Frankenstein identities and `pg0` profile.
- Added tests requiring complete runtime allowlist and credential-policy coverage. No broad database permission or arbitrary SQL capability was added. Tests remain unrun.


## M33.14 — Reconnect cursor integrity (implementation added; verification pending, 2026-12-24)

- Reconnect now checks the supplied exclusive cursor against the latest durable event sequence inside the same repeatable-read transaction as the operation snapshot and event page.
- A cursor ahead of the stream is rejected as an invalid request instead of silently returning an empty page with a cursor that could strand the client beyond future events.
- Added unit and live PostgreSQL acceptance assertions for future-cursor rejection. Tests remain unrun.


### M33.15 — Operation creation and lock-key invariants (implementation added; verification pending)

- New durable operation creation now requires version 1; atomic queued-to-running creation returns version 2. This prevents caller-supplied versions from disagreeing with the persisted database default.
- Advisory-lock keys now include the validated database schema as well as the operation ID, avoiding accidental cross-schema contention in isolated test schemas sharing one PostgreSQL database.
- Added tests for initial-version validation and schema-scoped lock identity. Tests remain unrun.


## M33.16 — PostgreSQL crash-release and lifecycle atomicity acceptance (implementation added; verification pending, 2026-12-24)

- Enforced version 1 on the input snapshot for `create_running_operation`, matching queued-only creation. The persisted running row is always version 2.
- Added live PostgreSQL coverage proving that closing the lock-owning session releases its advisory lock, so a replacement worker can acquire it.
- Added live PostgreSQL coverage proving a terminal snapshot update rolls back when its corresponding lifecycle event insert fails; the operation remains running at its previous version and can subsequently complete with a fresh event ID.
- Tests remain unrun pending consolidated verification.


## M33.17 — Strict event replay lookup and cursor semantics (implementation added; verification pending, 2026-12-24)

- Standalone `operations.events` storage now raises `ControlOperationNotFound` for unknown operation IDs instead of returning an indistinguishable empty event page.
- Event replay verifies the cursor is not ahead of the latest durable sequence. The existence check, latest-sequence check, and page read share one read-only repeatable-read snapshot.
- Added unit and live PostgreSQL acceptance coverage for unknown operations and future cursors in standalone event replay.
- Tests remain unrun pending consolidated verification.


## M33.18 — Lifecycle event provenance enforcement (implementation added; verification pending, 2026-12-24)

- Generic `append_event` now rejects all reserved lifecycle event types. Queued/running/progress/terminal events can only be persisted through the transaction methods that update or create the corresponding operation snapshot.
- This prevents an event-only write from claiming success, failure, cancellation, or progress while leaving the operation snapshot unchanged.
- Added parameterized unit and live PostgreSQL acceptance coverage for all six reserved lifecycle event types. Tests remain unrun.


## M33.19 — Advisory-lock cleanup exception preservation (implementation added; verification pending, 2026-12-24)

- Refined the exclusive-lock context so an exception from the command or resolver remains the primary failure if unlock SQL or its commit also fails.
- On cleanup failure during an active exception, leaving the connection scope closes the owning PostgreSQL session and releases its session-level lock. On normal exit, cleanup failures remain visible to the caller.
- Added a regression test simulating both handler and unlock failure. Tests remain unrun.


## M33.20 — Exact-boundary reconnect pagination regression (implementation added; verification pending, 2026-12-24)

- Added explicit API coverage for a final reconnect page containing exactly the requested number of events. The lookahead event is absent, so `has_more` must remain false even though the returned page is full.
- This complements coverage for a page with additional events and a partial final page. Tests remain unrun.


## M33.21 — Event replay API not-found contract (implementation added; verification pending, 2026-12-24)

- Added API-level coverage confirming an unknown operation requested through `operations.events` returns the stable `not_found` control error rather than a successful empty event page.
- The storage-level missing-operation behavior and live PostgreSQL acceptance coverage were added in M33.17. Tests remain unrun.


## M33.22 — Empty tracked integration target rejection (implementation added; verification pending, 2026-12-24)

- Tracked integration installation now rejects an explicit empty selector list before acquiring the operation lock or persisting an operation. Omitted selectors continue to mean the Environment Manager default-install set; an empty list is a no-op and cannot produce a meaningful recovery target.
- Added API regression coverage that no durable operation is created for an empty tracked target set. Tests remain unrun.


## M33.23 — Stable default integration target snapshots (implementation added; verification pending, 2026-12-24)

- Tracked integration installation now resolves the Environment Manager's default-install catalog before dispatch and persists the exact identifier list in `request_context`. Recovery no longer re-derives a potentially changed default set after a crash.
- Explicit empty selector lists are rejected before operation creation; omitted selectors remain the default-install request.
- Added API coverage proving the dispatched target set and persisted context match the submission-time catalog, plus resolver coverage proving later registry defaults do not replace persisted selectors. Tests remain unrun.


## M33.24 — Authorization before tracked selector resolution (implementation added; verification pending, 2026-12-24)

- Reordered tracked dispatch so authorization completes before request-context construction, including reading the default integration catalog. Unauthorized callers cannot trigger domain registry inspection or infer its availability from validation outcomes.
- Added a regression test that denies an integration-install command and asserts the registry is never inspected. Tests remain unrun.


- **M33.25 — Strict Control JSON payload normalization (implementation added; verification pending, 2026-12-24):** Reject non-string JSON object keys and naive datetimes; normalize aware datetimes to UTC. Regression coverage added; verification remains deferred.


- **M33.26 — Control contract timestamp and progress validation (implementation added; verification pending, 2026-12-24):** Require genuine timezone offsets on command/result/event/operation timestamps and finite progress percentages. Regression coverage added; not run.


- **M33.27 — Immutable reconciliation evidence snapshots (implementation added; verification pending, 2026-12-24):** Validate and freeze reconciliation results using the shared Control JSON contract; require a genuine timezone offset for observation timestamps. Regression coverage added; not run.


- **M33.28 — Store-level finite progress enforcement (implementation added; verification pending, 2026-12-24):** Reject NaN and infinite progress at the PostgreSQL store boundary before database access. Regression coverage added; not run.


- **M33.29 — Operation snapshot timestamp predicate alignment (implementation added; verification pending, 2026-12-24):** Route `ControlOperation.submitted_at` through the shared genuine-awareness predicate, closing the source/test mismatch for custom `tzinfo` implementations with no UTC offset. Tests remain unrun.


- **M33.30 — Control operation result/state invariant (implementation added; verification pending, 2026-12-24):** Restrict non-empty operation result data to succeeded snapshots, matching store transitions and reconciliation semantics. Added regression coverage for queued, running, failed, and cancelled states; tests remain unrun.


- **M33.31 — Store boundary result-state validation (implementation added; verification pending, 2026-12-24):** Reject non-empty results for failed transitions before database access, matching the operation snapshot contract. Added pre-persistence regression coverage; tests remain unrun.


- **M33.32 — Pre-connection result JSON validation (implementation added; verification pending, 2026-12-24):** Normalize and serialize transition result data before database access; reject non-string keys and non-finite numbers at the boundary. Added no-connection regression coverage; tests remain unrun.

### M33.33 — Returned event payload normalization (implementation added; verification pending, 2026-12-24)

The append_event method now returns the same recursively normalized JSON snapshot that it persists. Aware datetimes are represented as UTC ISO-8601 strings in both the database payload and immutable ControlEvent, including nested values. Added a regression case for returned-versus-persisted payload equality. Tests remain unrun.

### M33.34 — Database-enforced operation result invariant (implementation added; verification pending, 2026-12-24)

Migration 015 adds a database CHECK constraint requiring object-shaped operation results and an empty result for every state other than succeeded. Added migration-order and constraint regression coverage. Tests remain unrun.

### M33.35 — Generic filesystem path redaction (implementation added; verification pending, 2026-12-24)

The Control API now redacts all pathlib Path values, not only values under known path-field names. Added regression coverage for arbitrary and nested path-bearing fields. Tests remain unrun.

### M33.36 — Pre-connection request-context serialization (implementation added; verification pending, 2026-12-24)

Operation creation now serializes request_context before opening a database connection in both queued and atomic-running paths. Regression coverage asserts invalid JSON values fail without opening a connection. Tests remain unrun.

### M33.37 — Successful-operation completion invariant (implementation added; verification pending, 2026-12-24)

Succeeded operation snapshots now require progress_percent=100, and migration 016 enforces the same invariant in PostgreSQL, including rejecting NULL. Added contract and migration regression coverage. Tests remain unrun.

### M33.38 — Cross-platform pure-path redaction (implementation added; verification pending, 2026-12-24)

Expanded filesystem-path redaction to pathlib.PurePath so both POSIX and Windows pure path values are redacted consistently. Added coverage for concrete and pure path types. Tests remain unrun.

### M33.39 — Overflow-safe progress validation (implementation added; verification pending, 2026-12-24)

Progress validation now rejects out-of-range integers before float finiteness checks and avoids converting arbitrary-size integers to float. Added regression coverage for oversized integers, NaN, and infinities at both contract and store boundaries. Tests remain unrun.

### M33.40 — Immutable event append input snapshot (implementation added; verification pending, 2026-12-24)

Event append now snapshots and normalizes caller-owned payload data before connection acquisition, preventing mutation between validation and persistence. Added a regression test that changes the original mapping during connection acquisition and verifies the validated snapshot is used. Tests remain unrun.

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


### Control Plane interface scope decision — 2026-12-24

HTTP/network transport and the optional dashboard are deferred. They are not blockers or acceptance criteria for the current Control Plane milestone. Continue with the transport-neutral shared API, CLI integration, and explicit production composition of trusted identity plus command authorization. The CLI remains the complete standalone operator interface; later HTTP/dashboard work must reuse the same contracts and services.


### M33.51 — recursive sensitive-result redaction

Implemented recursive redaction at the Control API output boundary. Credential-bearing keys use the shared authorization sensitive-key denylist and normalized case/hyphen/underscore matching. Redaction applies through nested mappings and arrays before results are returned or persisted by tracked dispatch. Null values remain null; non-null secret values become `[redacted]`. Regression coverage added. Tests remain pending consolidated verification. HTTP transport and dashboard remain deferred; CLI and production identity/policy composition remain active scope.


### M33.52 — centralized namespaced sensitive-field detection

Implemented `is_sensitive_field_name` in the authorization policy module and reused it for Control API output redaction. Detection covers namespaced API keys, passwords, OAuth tokens, client secrets, private keys, connection strings, authorization fields, and environment/credential components across dotted, hyphenated, and underscored names. Authorization input validation and API output redaction now share the same rule. Regression tests added in authorization and Control API suites. Verification remains pending.


### M33.53 — scope-consistent CLI-first architecture

Updated the Control Plane architecture to make the CLI the only current operator interface and explicitly defer HTTP transport and the dashboard. Future interfaces must reuse the shared Control API. No network listener or browser work is in scope.


### M33.54 — common session-token and process-environment aliases

Expanded namespaced credential detection to cover session/id/bearer/JWT tokens and process environment aliases, with regression coverage. Operational metrics remain excluded from redaction. Tests remain pending consolidated verification.


### M33.55 — Explicit Control policy and principal freshness

- Added a reusable explicit command allowlist constrained by trusted principal issuer/provider provenance and optional exact subject restrictions.
- Added a five-minute default maximum authentication age; stale assertions fail closed.
- No commands are implicitly granted. A production composition root must still provide a trusted principal provider and explicitly configured policy.
- Tests added; consolidated verification pending.


### M33.56 — Windows process-token identity adapter

- Added a Windows-only current-process TokenUser SID provider isolated from transport and orchestration logic.
- Provider assertions are short-lived (60 seconds by default, hard maximum five minutes) and identify the process security principal; they do not claim interactive re-authentication.
- Native token handles and allocated SID strings are released on failure and success paths.
- Injected-resolver tests added; Windows-native API verification remains pending.


### M33.57 — CLI durable Control operation workflows

- Added frank control operations list/get/events/reconnect/cancel/reconcile, all routed through the transport-neutral Control API.
- Wired the Windows process-token principal provider, explicit trusted issuer/provider policy, PostgreSQL operation store, and environment-backed evidence resolver registry.
- Cancellation and reconciliation require explicit --confirm and are allowlisted only for that invocation. The store/reconciler retain their queued-only cancellation and evidence-only recovery boundaries.
- Added parser and explicit-confirmation regression coverage. Verification pending.


M33.57 follow-up: added dispatch-level CLI tests verifying the trusted actor is bound to reconnect requests and cancellation is accepted through the explicit confirmed-command policy. Corrected the native Windows API module bindings for process-token acquisition and TokenUser inspection (Advapi32).


M33.56 follow-up: added a mocked Win32 boundary regression verifying Advapi32 TokenUser calls and cleanup of the process token handle and allocated SID string. Actual Windows execution remains pending.


M33.57 follow-up: added the Control command family to interactive help and converted Windows process-token acquisition failures into an explicit fail-closed CLI error.


M33.56 follow-up: identity-provider regressions now cover non-Windows rejection and process-token handle cleanup when TokenUser retrieval fails.


M33.57 follow-up: CLI dispatch tests now cover missing PostgreSQL configuration and native process-token acquisition failure, both rejected before any Control operation is dispatched.


### M33.58 — Strict Windows SID validation

- Validate canonical SID components, identifier-authority and subauthority numeric bounds, and maximum subauthority count at both native extraction and provider boundaries.
- Added malformed/overflowing SID regressions. Verification pending.


### M33.59 — Immutable Control command policy

- Converted ControlCommandPolicy into a frozen, slotted policy value.
- Snapshot all allowlist inputs into frozensets; later caller collection changes and runtime reassignment cannot alter the policy.
- Added regression coverage for both input isolation and frozen attributes. Verification pending.


### M33.60 — Control CLI operator documentation

- Added `docs/CONTROL_CLI_OPERATIONS.md` with prerequisites, exact command syntax, pagination/reconnect semantics, cancellation and reconciliation boundaries, supported resolver types, identity semantics, and redaction behavior.
- Linked the guide from README. Documentation-only; verification remains pending with the consolidated pass.


### M33.61 — Fail-closed native identity cleanup

- Treat LocalFree and CloseHandle failures as identity-resolution failures rather than returning a principal after incomplete cleanup.
- Preserve the original failure while attempting token-handle cleanup.
- Added mocked regressions for SID allocation and process-token close failures. Verification pending.


### M33.62 — Validate process-token handle acquisition

- Require both OpenProcessToken success and a non-null returned handle before querying TokenUser.
- Added a regression proving a null handle fails closed without further native calls. Verification pending.


M33.63 — Corrected CLI help to distinguish queued-only cancellation from evidence-based reconciliation of running operations.


### M33.64 — Defensive cleanup after failed Windows token acquisition

- If OpenProcessToken returns failure with a non-null output handle, attempt CloseHandle before returning the captured native error.
- Preserve the primary acquisition failure if cleanup also fails; do not query or trust a token after failed acquisition.
- Add regression coverage for partial native output and ensure no later token APIs are called. Verification pending.


### M33.65 — Close alternate path-key redaction spellings

- Normalize dotted and hyphenated key separators before checking Control API path redaction fields.
- Preserve original key names while redacting the values, including nested path-bearing fields.
- Add regression coverage for environment, data, interpreter, executable, and wheelhouse path aliases. Verification pending.


### M33.66 — Broaden local filesystem path redaction

- Recursively redact values attached to generic path, cwd, working-directory, *_path, *_directory, and *_dir field names after separator normalization.
- Preserve unrelated descriptive metadata and existing explicit path-field protections. Verification pending.


### M33.67 — Reject authority-only TokenUser SID values

- Require at least one SID subauthority before accepting a value as the current process user identity.
- Add regression coverage for authority-only values while preserving valid account SIDs. Verification pending.


### M33.68 — Redact exact directory aliases

- Treat exact `directory` and `dir` result keys as path-bearing fields and redact their string values recursively.
- Cover both aliases in tests while preserving count/metadata fields. Verification pending.


### M33.69 — Enforce a five-minute principal freshness ceiling

- Reject non-positive and greater-than-five-minute `max_authentication_age` settings in the shared Control authorizer.
- Preserve independent expiry and future-timestamp checks; allow stricter caller-configured windows. Verification pending.


### M33.70 — Reject DEL in evidence references

- Reject ASCII DEL (0x7F) in reconciliation evidence references to keep audit metadata free of terminal/log control characters.
- Add a focused invalid-reference regression. Verification pending.


### M33.71 — Make the authenticated Control authorizer immutable

- Freeze the trusted principal provider, authorization policy callback, and maximum authentication-age configuration after initialization.
- Add mutation-rejection regression coverage. Verification pending.


### M33.72 — Validate the TokenUser sizing probe result

- Require the documented insufficient-buffer result from the initial TokenUser sizing call before allocating or reading the buffer.
- Add coverage for unexpected success and verify cleanup. Verification pending.


### M33.73 — Make the Windows process-token provider immutable

- Freeze the SID resolver and assertion lifetime once the process-token identity provider is constructed.
- Add regression coverage for attempts to replace the identity source or extend its lifetime. Verification pending.


### M33.74 — Make reconciliation dependencies immutable

- Freeze the operation store and authoritative outcome resolver on each configured reconciler instance.
- Add regression coverage preventing runtime replacement of either dependency. Verification pending.


### M33.75 — Reject Unicode control and format characters in Control identifiers

- Reject Unicode Cc/Cf characters in trusted Control policy identifiers and reconciliation evidence references, including C1 and bidi-format characters.
- Add focused regressions; verification remains pending.


### M33.76 — Apply Unicode-safe validation to principal and actor contracts

- Extend shared authenticated-principal/approver identity validation to reject Unicode Cc/Cf controls across all identity metadata.
- Reject those characters in ControlCommand actor values before dispatch.
- Add regressions; verification remains pending.


### M33.77 — Freeze reconciliation resolver composition

- Freeze service/integration domain-manager references after resolver construction.
- Freeze resolver registry routing when it is installed into a ControlOperationReconciler, while retaining explicit registration during composition.
- Add mutation-rejection regressions; verification remains pending.


### M33.78 — Seal frozen recovery resolver registry state

- Enforce canonical operation identifiers in resolver registration.
- Prevent direct registry attribute replacement after freeze, in addition to blocking registration and mapping mutation.
- Add mutation and identifier regressions; verification remains pending.


### M33.79 — Seal Control API authorization and handler configuration

- Freeze ControlApi's application, authorizer, operation store, and reconciler references after composition.
- Expose command routing through an immutable mapping to prevent post-construction handler substitution.
- Add mutation-rejection regressions; verification remains pending.


### M33.80 — Normalize Control CLI identity acquisition failures

- Convert all ordinary Windows process-token identity acquisition exceptions into a concise fail-closed CLI denial.
- Keep exception details out of terminal output and prevent dispatch.
- Add native and malformed-identity regressions; verification remains pending.


### M33.81 — Make resolver registry freeze unconditional

- Always snapshot resolver registrations into an immutable mapping during freeze, regardless of the current internal flag value.
- Add regression for premature flag mutation; verification remains pending.


### M33.82 — Align Control tests with immutable composition

- Construct ControlApi with its final application dependency in concurrency tests instead of mutating configuration afterward.
- Keep parameterized CLI identity regressions correctly imported; verification remains pending.


### M33.83 — Close shared Control API and CLI implementation scope

- Completed the transport-neutral Control API, PostgreSQL-backed operation/event lifecycle, tracked mutation execution, authenticated Windows process identity and explicit policy, evidence-gated reconciliation, reconnect/cancellation, and standalone CLI integration.
- Closed the shared API and CLI implementation boundary. HTTP and dashboard were postponed to the interface stage rather than cancelled.
- Consolidated regression verification remains pending.


### M33.84 — Initial authenticated local HTTP transport and dashboard

- Added an explicitly started HTTP server that binds only to IPv4 loopback (127.0.0.1); wildcard and LAN binds are rejected.
- Added deployment-provided bearer-token authentication with immutable configuration. Request actors are derived from the authenticated listener configuration and independently checked by the shared Windows process-token authorizer and command allowlist.
- Added a bounded JSON command endpoint with strict content type, duplicate-key rejection, a 1 MiB body ceiling, and generic non-sensitive error responses.
- Added a self-contained local dashboard for operation list/detail/event inspection, queued cancellation, managed-service listing, and environment inspection. The token is held in page memory and is not persisted in browser storage.
- Added `frank control serve` with explicit environment-token configuration and no automatic listener startup. The current CLI identity composition remains Windows-only.
- Updated README, Control Plane architecture, and operator documentation. Tests were added but not run; consolidated verification remains pending.
- M33.86 adds bounded SSE replay with Last-Event-ID, in-memory bearer-token rotation, safe unopened-server context cleanup, and read-only task/project/worker status views through the shared Control API. Consequential approval actions remain intentionally unavailable until the dashboard can retrieve and display authoritative approval evidence; Windows acceptance and consolidated verification remain pending.


### M34.1 — Workflow evaluation workload and metric foundation

- Add immutable, privacy-classified workload metadata with stable IDs, versioning, explicit acceptance criteria, evaluation method, and environment constraints; keep raw project prompts/context out of this metadata contract.
- Add immutable per-run task outcome and resource metrics for execution mode, model/harness identity, tokens, latency, cost, compute, tool use, retries/rework, approvals, user intervention, acceptance criteria, and quality score. Unknown measurements remain explicitly unknown.
- Add variant aggregation that includes resource consumption from failed, partial, and cancelled runs. Tokens/cost per successful task are withheld unless all included runs have complete measurements for that resource.
- Add validation regressions for malformed identifiers, control/format characters, invalid outcome/measurement values, incomplete metric coverage, and failed-work accounting.
- Update the evaluation specification and platform status to distinguish implemented contracts from the still-missing experiment runner, durable evaluation store, benchmark datasets, automated evaluator, regression detection, and routing feedback.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.2 — Reproducible and bounded experiment definitions

- Add an immutable experiment contract capturing objective, hypothesis, baseline and comparison variants, one declared variable, control conditions, workload IDs, metric names, and rollback strategy.
- Require an explicit positive run budget and optional finite cost/time budgets; reject duplicate or contradictory variants and incomplete experimental controls.
- Keep experiment definitions metadata-only. They do not store prompts, credentials, raw project context, or outputs and do not launch work.
- Add validation regressions for missing controls, invalid budgets, duplicate variants, baseline collisions, and invalid timestamps.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.3 — Paired workflow variant comparison

- Add a generic baseline-versus-comparison report for task success, quality score, tokens, duration, and cost.
- Pair only unique `(workload_id, task_id)` identities across variants; duplicate or unmatched records remain explicitly unmatched and make the comparison non-comparable.
- Calculate each metric delta only from paired samples that contain both measurements; preserve independent sample counts for every metric.
- Include failed-run resource consumption in variant summaries and comparisons; do not imply quality improvement from an unpaired sample.
- Add regressions for paired deltas, missing metrics, duplicate workload/task identities, unmatched samples, and identical variant rejection.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.4 — Pin workload and variant configuration provenance

- Record exact workload ID plus dataset version pairs in experiment definitions and per-run metrics so comparisons cannot silently pair different dataset revisions.
- Require one lowercase SHA-256 configuration fingerprint for the baseline and every comparison variant; reject missing, extra, duplicate, or malformed fingerprints.
- Pair comparison samples by workload ID, dataset version, and task ID; version mismatches remain unmatched.
- Add regressions for dataset-version mismatches and exact variant fingerprint coverage.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.5 — Explicit experiment success and regression gates

- Require each experiment to define non-empty success criteria and regression criteria alongside its hypothesis, controls, budget, and rollback strategy.
- Keep criteria human-readable metadata at this stage; do not imply automated promotion or regression detection before an evaluator exists.
- Add regressions rejecting missing success or regression gates.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.6 — Versioned Versioned baseline workload metadata

- Added dataset version `2026-12-24.v1` with metadata-only workloads for architecture review, regression triage, targeted implementation, test analysis, documentation synchronization, and Control operator workflows.
- Each workload defines expected outcomes, acceptance criteria, evaluation method, privacy classification, difficulty, and environment constraints.
- The dataset intentionally contains no raw prompts, repository context, reference answers, or fabricated benchmark measurements.
- Added dataset contract regression coverage and documented the boundary between workload metadata and executable benchmark fixtures.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.7 — Bounded paired experiment execution

- Added an injected-executor runner that schedules baseline and comparison variants with stable paired task identities and unique run IDs.
- Require the supplied workload definitions to match the experiment's pinned ID/version set exactly; reject schedules exceeding max_runs.
- Validate every returned metric record against the scheduled task, run, workload version, and variant.
- Stop before launching more work when declared cost/duration measurements are missing or when measured budgets are exceeded. No implicit retries or production routing feedback.
- Return in-memory metrics and paired comparison evidence when both variants have samples.
- Added runner regression tests and documented that in-flight task cancellation and durable result persistence remain separate work.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.8 — Durable experiment and task-metric persistence

- Added migration 017 for immutable experiment definitions and per-run task metric records, with foreign-key ownership, outcome checks, JSON-object constraints, and retrieval indexes.
- Added non-owning `PostgresEvaluationStore` for create/get/list experiments, validated sample recording, sample retrieval, and persisted paired comparisons.
- Enforced exact experiment variant and workload-version membership, per-experiment unique run IDs, and the declared max_runs budget under an experiment-row lock.
- Persist only structured experiment metadata and metrics; raw prompts, private project context, credentials, and generated output are excluded.
- Added store boundary regression tests. Tests remain unrun pending the consolidated verification pass.
- Executable benchmark fixtures, actual baseline capture, automated quality evaluation, regression detection, promotion, and routing feedback remain outstanding.


### M34.9 — Durable evaluation service composition

- Added `EvaluationService` to compose experiment definitions, the bounded runner, and PostgreSQL persistence behind an application boundary.
- Persist each completed sample immediately after validating that executor-returned task/run/workload/version/variant identity matches the scheduled run.
- Check the remaining experiment run budget before launching a balanced schedule; the store independently enforces max_runs under a database row lock.
- Expose programmatic create/get/list, run, and persisted comparison operations. No automatic retries, routing feedback, or quality judgments are introduced.
- Added service composition tests for successful persistence, remaining-budget rejection, and mismatched executor results.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.10 — Evaluation experiment CLI

- Added `frank evaluation experiments create|list|get|samples|compare` over the PostgreSQL evaluation store.
- Added strict JSON definition loading: reject duplicate keys, unknown fields, malformed collection shapes, invalid timestamps, and contract violations.
- Kept CLI inspection and comparison read-only; creating an experiment persists metadata only and does not execute tasks.
- Added parser and definition-loading regression tests and documented migration 017 prerequisites.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M33.85 — Transport-neutral confirmation for consequential Control commands

- Added an explicit `confirmed` flag to the shared ControlCommand contract.
- Enforce confirmation in ControlApi before authorization for managed service mutations, integration installation, queued operation cancellation, and evidence-gated reconciliation.
- Bind CLI `--confirm` into the command and carry the explicit confirmation field through HTTP envelopes; the dashboard sends it only after its user confirmation prompt.
- Preserve the separation between confirmation and authorization: confirmation grants no permission.
- Added Control API regression coverage for unconfirmed cancellation and CLI coverage for confirmation propagation. Tests remain unrun pending the consolidated verification pass.


### M34.11 — Evidence-backed quality assessment contract

- Added immutable per-criterion pass/fail/unknown results with evidence-reference requirements for passing claims.
- Added a deterministic checker registry adapter that evaluates declared workload criteria against ephemeral execution results without persisting raw outputs.
- Added identity- and criterion-order-checked enrichment of task metrics; quality scores and acceptance counts remain unknown whenever any criterion is inconclusive.
- Rejected duplicate workload acceptance criteria and added quality-evaluator regression tests.
- Workload-specific checkers, human-review capture, executable fixtures, and measured baseline runs remain outstanding.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.12 — Paired regression and improvement decision gates

- Added immutable decision-policy thresholds for minimum paired sample count, success/quality regression, relative cost/duration increase, and minimum improvement.
- Added deterministic `insufficient_data`, `rejected`, `no_improvement`, and `accepted` outcomes based on paired comparison evidence and complete resource measurement coverage.
- Kept decision evaluation separate from configuration promotion, rollback, and routing changes.
- Added regression-gate tests for accepted improvements, quality regressions, incomplete cost measurements, and non-improving variants.
- Statistical uncertainty analysis, durable decision/promotion records, rollback tracking, and routing feedback remain outstanding.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.13 — Evaluation decision service and CLI report

- Added `EvaluationService.evaluate()` to apply explicit decision policies to persisted paired comparisons.
- Added `frank evaluation experiments evaluate ID --variant VARIANT` using conservative default thresholds.
- Added CLI parser coverage and updated operator documentation.
- Decision reports remain advisory; they do not promote configuration, change routing, or trigger rollback.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.14 — Quality evaluator integration in durable experiment runs

- Extended the EvaluationService executor boundary to accept ephemeral execution output alongside structured metrics.
- Optionally run the configured deterministic quality evaluator before persistence and enrich metrics only after assessment identity and acceptance-criterion coverage checks pass.
- Persist only the resulting structured metric record; raw execution output remains in memory and is not serialized.
- Added service-level tests for successful quality assessment and persistence.
- Workload-specific criterion checkers and real execution integration remain outstanding; tests remain unrun pending the consolidated verification pass.


### M34.15 — Quality assessment provenance in durable metrics

- Extended per-run metric contracts with evaluator identity, assessment timestamp, and safe evidence-reference metadata.
- Persist quality provenance alongside acceptance counts and quality score; retain partial evidence without converting unknown criteria into scores.
- Rehydrate evidence references as immutable tuples from PostgreSQL JSONB.
- Added service assertions that evaluator provenance survives the assessment-to-persistence boundary.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.16 — Multi-variant paired experiment reports

- Updated the runner result to retain one paired baseline comparison for every declared comparison variant, rather than reporting only the first.
- Preserve the existing first-comparison convenience property for simple single-comparison callers.
- Added multi-variant schedule and report coverage.
- Implementation added; tests remain unrun pending the consolidated verification pass.


### M34.17 — Durable evaluation run lifecycle

- Added migration 018 with a per-run reservation ledger, explicit running/completed/failed states, terminal timestamps, and bounded failure categories.
- Backfilled existing metric samples into the run ledger so historical max_runs usage remains accounted for.
- Reserve each run before invoking the executor; atomically persist metrics and complete the reservation after validation.
- Mark ordinary executor/evaluation exceptions as failed without persisting exception text. A process crash leaves a visible running reservation rather than making the execution disappear.
- Enforce max_runs against reservations, including interrupted runs, and expose run-state inspection through the store and CLI.
- Added lifecycle migration and service regression coverage. Verification remains pending.

### M34.18 — Paired statistical uncertainty

- Added deterministic paired-bootstrap confidence intervals for task success, quality, cost, duration, and tokens.
- Pair only unique workload/dataset/task identities; report unmatched records and metric-specific sample counts.
- Report mean deltas, percentile bounds, and directional bootstrap improvement probability with a reproducible seed derived from experiment and pair identity.
- Keep incomplete metrics unknown and cap bootstrap work to a bounded iteration range.
- Expose the report through the evaluation service and the evaluation experiments uncertainty command.
- Added deterministic and incomplete-measurement regressions. Verification remains pending; intervals are descriptive and do not establish causality.

### M34.19 — Durable decisions and promotion/rollback audit

- Persist the exact decision status, comparison variant, paired sample count, policy thresholds, reasons, and timestamp.
- Permit a promotion audit record only for a persisted accepted decision tied to the exact pinned comparison variant fingerprint.
- Require an active promotion to be rolled back before another promotion is recorded; rollback requires an explicit bounded reason.
- Expose runs, uncertainty, promote, and rollback operator commands.
- Promotion/rollback records are evidence and audit state only; they do not alter live model routing or configuration without a future explicit activation adapter.
- Verification remains pending.



### M33.86 — Expand the local Control operator interface

- Add task lookup, persisted progress, and bounded event-history reads through the shared Control API.
- Add logical project listing and inspection through the registered project-location service; path-bearing values remain redacted.
- Add worker health inspection through an injected platform adapter, keeping Windows-specific status storage out of the transport-neutral Control API.
- Add in-memory bearer-token rotation authenticated by the current token; the previous token is invalidated immediately and the new secret is never returned.
- Support SSE reconnect through Last-Event-ID, preserve loopback-only binding, and correct context-manager shutdown when the server was never started.
- Require the configured trusted principal authorizer for every command, including read-only commands, when an authorizer is composed.
- Add focused API, HTTP, dashboard, and lifecycle regression coverage. Verification remains pending; approval actions and target-Windows acceptance remain open.


### M34.20 — Append-only human quality review capture

- Add a human-review assessment constructor that binds reviewer identity, run/task/workload identity, exact ordered acceptance criteria, timestamp, and evidence references.
- Add migration 019 for append-only quality review records linked to completed evaluation samples.
- Enforce the experiment's pinned workload ID/version and persisted sample identity before accepting a review.
- Persist reviewer ID, criteria decisions, evidence references, and derived score without copying raw execution output.
- Expose programmatic capture through EvaluationService plus a confirmed CLI review command and review retrieval; add contract/store/migration regressions. Verification remains pending; human review is retained separately and does not yet override deterministic metric scores.


### M34.21 — Isolated executable evaluation fixtures

- Add a local-only fixture contract for bounded prompt and context material pinned to a workload ID/dataset version.
- Load fixture JSON with duplicate-key rejection, exact-field validation, path-traversal and symlink rejection, UTF-8 checks, and total size limits.
- Compute a fixture SHA-256 fingerprint over the exact prompt/context contents while keeping raw fixture material out of PostgreSQL experiment and metric records.
- Add a deterministic registry that selects the same fixture for paired variants and an injected executor adapter for native harness implementations.
- Add loader, path-safety, pairing, and executor-binding regressions. Verification remains pending; actual Hermes/OMP execution and measured baselines still require the target Windows runtime and approved fixture content.


### M34.22 — Explicit human quality aggregation source

- Keep deterministic evaluator metrics as the default quality source.
- Add an explicit latest-human view that overlays the most recent human review per run without mutating the original metric sample.
- Treat unreviewed or partially reviewed samples as unknown in human mode; never silently mix human and deterministic scores.
- Recompute and validate quality score from persisted criterion decisions and verify evidence-reference integrity.
- Expose quality-source selection for compare, uncertainty, and evaluate CLI commands; persist the source alongside decision thresholds.
- Add store and CLI regression coverage. Verification remains pending; no quality-source change is automatic.


### M34.23 — Quiescent evaluation decision snapshots

- Capture a compact marker over run reservations, active runs, completed-run timestamps, and human-review count/timestamps before comparison.
- Require no active runs and verify the marker under the experiment-row lock before persisting a decision.
- Reject and require recomputation if samples/runs/reviews changed during comparison.
- Invalidate promotion records when new runs, in-flight work, newer decisions, or newer human reviews appear.
- Add store regressions and document the evidence consistency boundary. Verification remains pending.


### M34.24 — Foreground native Hermes/OMP evaluation execution

- Add a concrete evaluator using the shared `HarnessExecutionCoordinator` and configured native harness adapters.
- Require exact explicit variant-to-Hermes/OMP/model routes; do not mutate production routing or start background workers.
- Require local fixture fingerprints and workload versions to match the experiment pins exactly.
- Restrict live fixture material to synthetic/public workloads, bound raw output, and persist metrics only.
- Poll native execution to terminal state; enforce a hard timeout, request cancellation, and fail the durable run reservation rather than retrying.
- Add `frank evaluation experiments run` and a route configuration example.
- Resource/token/cost/TTFT fields remain unknown until adapters provide verified measurements; no synthetic values are inserted.

### M34.25 — Shared Control approval operations

- Add bounded pending-approval listing through the task repository with project-scope authorization.
- Add approve/reject commands to the shared Control API.
- Derive approver identity from the authenticated command principal; never accept caller-selected approver identity.
- Require explicit confirmation, expected task version, policy reference, policy-context fingerprint, requirements covered/rejected, and reason.
- Expose queue and decisions in the local dashboard; preserve repository-level stale-version and policy-context checks.
- Add API regressions and operator documentation.

**Verification status:** implementation and regression tests added; no test suite or Windows native-harness acceptance run has been performed in this batch. Actual model-backed benchmark results, measured resource/token/cost data, and live routing activation remain dependent on local configured harnesses and explicit operator authorization.


### M34.26 — Evidence-gated routing feedback

- Derive a candidate routing profile only from an accepted persisted paired decision.
- Require a minimum paired sample count and complete quality, duration, and cost-per-successful-task coverage.
- Bind the report to exact experiment-pinned native route fingerprints and a quiescent evidence snapshot.
- Include decision ID and a digest of candidate evidence run IDs in the candidate profile metadata.
- Add `frank evaluation experiments feedback` and tests for eligible/ineligible reports.
- Keep routing activation separate: generating feedback never changes production routing.

Verification remains pending; no local model baseline or route activation is claimed.


### M34.27 — Durable native evaluation attempt lifecycle

- Add migration 020 with an output-free native-attempt table tied to durable evaluation run reservations.
- Persist harness/model assignment, native execution ID, lifecycle state, and adapter-approved recovery metadata.
- Do not persist prompt, fixture context, or raw output in the native-attempt table.
- Block new evaluation dispatch while any prior run remains unresolved.
- Add native-attempt inspection and explicit operator-confirmed reconciliation; reconciliation never retries or terminates a native process.
- Add migration, store, and CLI regression coverage; update operator documentation.

Verification remains pending. A process that is still active or whose state is uncertain must not be reconciled.


### M34.28 — Explicit production routing activation and rollback

- Extend promotion records with an optional validated routing profile (migration 021).
- Require exact canonical route fingerprint equality, accepted persisted decision, sample evidence provenance, and complete quality/latency/cost metrics before activation.
- Prevent multiple active promoted profiles for the same native harness/model target.
- Apply active profiles only when task preparation explicitly opts in with `--use-promoted-routes`; retain capability discovery and task authorization checks.
- Make rollback remove the profile from subsequent opted-in task preparations.
- Keep audit-only promotions available when no routing profile is supplied; never auto-activate on evaluation completion.
- Add CLI/store/migration coverage and operator documentation.

Verification remains pending; activation and rollback have not been exercised on the local Windows runtime.

- Native route fingerprints include an optional operator-supplied per-run USD cost estimate; no zero-cost default is assumed. Feedback/promotion requires complete cost coverage from adapter telemetry or explicit route estimates.


### M34.29 — Repeated-batch pairing isolation

- Give every evaluation invocation a unique pairing namespace while keeping baseline/comparison task IDs identical within that invocation.
- Prevent subsequent runs of the same experiment from creating duplicate paired task identities and ambiguous regression comparisons.
- Add regression coverage for multiple invocations and document the pairing contract.

Verification remains pending; tests have been added but not executed.

- Human quality review commands derive reviewer identity from the Windows process-token SID; caller-supplied reviewer labels are no longer accepted. Interactive presence/re-authentication remains outside this identity assertion.

- Added Windows CI matrix coverage for Python 3.12/3.13 to run the complete non-PostgreSQL pytest suite. Local PostgreSQL and real Hermes/OMP acceptance remain separate requirements.


### M34 regression repair — Control API, worker recovery, evaluation, and Windows adapters

- Hardened authorization claim-event validation and required trusted authorization for approval-queue reads.
- Closed the dashboard HTML document, hardened Control API dataclass redaction, validated event replay against operation existence, and aligned handlers with immutable command payloads.
- Corrected CLI service/environment reporting and diagnostic snapshot serialization.
- Wired opt-in detached-supervisor launch/persistence providers into Hermes and OMP while preserving process-local defaults; recovery claims now recognize verified detached supervisor identities and require OMP native-session identity.
- Corrected terminal acknowledgement initialization, recovery SQL/test projections, evaluation token accounting/precision, and PostgreSQL evaluation-store test cursor behavior.
- Updated Windows SID cleanup, AppContainer SID validation, broker IPC fixtures, and supervisor integration tests.

The complete Windows pytest suite passed in GitHub Actions on both Python 3.12 and 3.13 (run 51677122970). This verifies the non-PostgreSQL repository suite on both supported Windows Python versions. Opt-in live PostgreSQL integration, real model-backed Hermes/OMP evaluation benchmarks, measured token/resource/TTFT baselines, and target-machine security acceptance remain separate checks; they are not implied by the CI result.

## M35 — First-class Frankenstein dashboard

The browser dashboard is a core Frankenstein product surface, not an optional demo or a final cosmetic task. It must make the local orchestration system understandable and operable without requiring the user to memorize CLI commands. The dashboard shares the same application services, Control API, authorization decisions, and durable state as the CLI; it must not introduce parallel business logic or weaken confirmation boundaries.

### M35.1 — Dashboard product definition and acceptance contract

- Document the dashboard's primary operator journeys, information architecture, security/data-integrity requirements, acceptance gates, and current UI-to-Control-API capability matrix in `docs/architecture/DASHBOARD_PRODUCT_SPEC.md`.
- Define empty, loading, stale, disconnected, unauthorized, partial-failure, and recovery states for each relevant view.
- Define responsive desktop/tablet/mobile behavior, keyboard navigation, accessible labels/focus, readable status semantics, and safe rendering of untrusted values.
- Keep the dashboard local-only and dependency-free by default; no external asset/CDN, telemetry, hosted backend, paid service, or browser persistence of bearer credentials.
- Map every visible action to an existing authorized Control API command or explicitly record the missing backend capability. No mock data or pretend controls.
- Acceptance: documented user journeys and a traceable UI-to-Control-API capability matrix; no unimplemented controls presented as functional. **Specification delivered; implementation and acceptance tests remain open.**

### M35.2 — Dashboard information architecture and visual system

- Replace the current long single-page collection of raw JSON panels with a coherent operator workspace: overview/navigation, clear hierarchy, status summaries, structured tables, detail views, and contextual actions.
- Provide consistent status, timestamp, identifier, empty-state, error, and confirmation patterns; retain raw structured detail as a deliberate expandable diagnostic view.
- Make layouts responsive and usable at narrow widths without hiding critical fields or actions.
- Preserve the self-contained local asset model and strict output encoding; do not add third-party frontend dependencies without a demonstrated need.
- Acceptance: browser-level coverage for navigation, responsive layout contracts, safe text rendering, and all primary view states.

### M35.3 — Operational overview and task workspace

- Provide a useful at-a-glance system overview: task counts/states, recent activity, pending approvals, worker/service health, and actionable warnings, with unknown data shown as unknown rather than fabricated.
- Provide task discovery/filtering and a structured task detail workspace with request, state, progress, attempt/execution identity where authorized, event timeline, result/artifact references, and explicit safe actions.
- Support the normal authorized task lifecycle from the dashboard wherever the shared Control API exposes it; otherwise add the missing shared application/Control API capability before exposing the action.
- Acceptance: end-to-end tests from dashboard interaction through the shared Control API to durable task state, including authorization failures and stale-state conflicts.

### M35.4 — Projects, workers, harnesses, and environment views

- Present registered projects and safe project details; show workers and their current health/ownership; show harness/model availability and route capability evidence; show managed services and environment diagnostics.
- Clearly distinguish configured, discovered, available, running, degraded, and unknown states. Redact secrets and sensitive filesystem details consistently with the Control API.
- Add only operator actions backed by explicit authorization and confirmation; preserve local native execution defaults.
- Acceptance: service/API contract tests plus dashboard integration coverage for unavailable providers, redaction, and partial failures.

### M35.5 — Evaluation and optimization workspace

- Present persisted experiments, pinned workload/route provenance, paired samples, quality reviews, uncertainty, decisions, promotion/rollback history, and missing-measurement warnings.
- Make the distinction between measured values, operator-supplied estimates, and unknown values unmistakable. Never invent tokens, latency, resource use, or cost.
- Keep evaluation and routing activation explicit; dashboard review must not silently promote or alter production routes.
- Acceptance: views reproduce persisted CLI/API evidence and enforce the same eligibility, authorization, confirmation, and quiescence rules.

### M35.6 — Security, usability, and release acceptance

- Review bearer-token lifecycle, in-memory handling, loopback/Host protections, CSP, request limits, authorization, confirmation, redaction, and browser-side injection boundaries.
- Add automated browser-level or equivalent DOM/HTTP interaction tests for all critical journeys, including disconnect/reconnect, event replay, token rotation, approvals, and operation/task failures.
- Validate on the target Windows environment with the supported browser and actual local PostgreSQL/application services; document setup, operation, troubleshooting, and security limitations.
- Acceptance: dashboard is independently usable for routine Frankenstein operation, not merely diagnostic inspection; all visible critical actions have automated coverage and target-Windows acceptance evidence.

**M35.6 acceptance outcome (2026-12-25): complete.** The Playwright dashboard suite passed 11 tests on the target Windows machine using installed Brave. The three live PostgreSQL integration modules passed 30 tests with 3 opt-in skips; the real Hermes task/persistence path, sequential Hermes session reuse, and detached-supervisor worker restart/recovery were subsequently exercised as separate tests and passed. The final restart acceptance completed in 192.89 seconds. Windows CI run [#100](https://github.com/Macilvoy/frankenstein/actions/runs/51800271803) passed the full regression suite on Python 3.12 and 3.13. The consolidated PowerShell acceptance script was not invoked as one end-to-end command; its browser, PostgreSQL, and real-harness gates were run individually. Live PostgreSQL and native model execution remain intentionally outside the hosted CI matrix.

**Scope boundary:** all implementation, documentation, fixtures, testing, and validation remain strictly inside the Frankenstein repository and product. Do not use external projects or repositories as workloads, fixtures, integrations, or acceptance targets.

**Repository foundation prerequisite:** Reconciled into the development branch through PR #4 (merge commit `5bf7e0abb8e634931b2795d8c8ccdc6c329dc3e1`). The development branch now contains current `main` ancestry; no force-push, rebase, or destructive history rewrite was used. The two branches shared merge base `f90b04778ef2e140ee5d296c993798c7a0064e2a`; the 15 main-side commits were reconciled across nine overlapping paths, retaining the more complete development implementations and restoring missing regression coverage and CI configuration.
**Repository integrity repair:** Removed repeated module-level definitions from `tests/test_live_postgres_worker_integration.py` (4,042 lines reduced to 1,846) and added an AST-based regression guard. Restored CLI authorization-rejection and task-event-history coverage and provisioning-store cleanup coverage. The Windows regression workflow now supports manual dispatch and installs the PostgreSQL and Windows-service extras.
**Windows CI:** [Run #51](https://github.com/Macilvoy/frankenstein/actions/runs/51683763126) passed on both Python 3.12 and 3.13: 2,664 passed and 55 skipped on each runtime. The workflow sets `FRANKENSTEIN_POSTGRES_INTEGRATION=0`; live PostgreSQL and opt-in target-harness acceptance remain unverified by this run. The dashboard HTTP assertion was updated to match the current task-workspace label.
**Branch history:** The development branch is now zero commits behind `main` and remains 3,857 commits ahead. Existing history is preserved; do not force-rewrite it. The eventual product integration into `main` remains a separate release decision and should avoid importing the full micro-commit history.
**Dashboard status:** M35.1 specification delivered. M35.2 provides responsive navigation and an authenticated, dependency-free dashboard. M35.3 implements bounded project-authorized task discovery, submission, explicit analyze/approve/prepare through the shared `TaskPreparationCoordinator`, version-checked cancellation, task detail/progress/events, persisted results, and artifact metadata. M35.4 adds redacted project inspection and project-to-task context handoff, on-demand verified harness/model capability discovery, worker health, task execution history, and managed services. M35.5 exposes read-only persisted evaluation experiments, run/sample evidence, paired comparisons, deterministic paired-bootstrap uncertainty, human quality reviews, decisions, and promotion/rollback history. The overview refreshes automatically and surfaces actionable warnings from task, operation, approval, worker, and service reads. Mutations use the configured Control API authorizer and explicit confirmation; preparation queues a verified attempt and never dispatches a harness. Bearer tokens remain in page memory only and untrusted values are rendered with `textContent`. M35.6 adds Playwright browser acceptance for workspace loading, task submission/inspection/progress/events/results/artifacts, confirmed preparation and versioned cancellation, project context handoff, XSS-safe rendering, approval policy evidence, and token rotation. The target-Windows browser suite passed **11 tests** using installed Brave. Live PostgreSQL integration passed **30 tests with 3 opt-in skips**; the real Hermes task execution, sequential session reuse, and detached-supervisor worker-restart acceptance were then run separately and passed (restart: **1 passed in 192.89s**). The staged acceptance script remains available; its gates were exercised as separate invocations rather than one consolidated script run. Windows CI [run #100](https://github.com/Macilvoy/frankenstein/actions/runs/51800271803) passed the complete regression suite and acceptance-script syntax validation on Python 3.12 and 3.13. CI keeps live PostgreSQL and model-backed execution opt-in; the target-machine results above provide that separate evidence.


## M36 — Worker-service reliability hardening

### M36.1 — Duplicate-session and bounded-dispatch protection

- Enforce one active supervised session per task/attempt identity across both recovery and new dispatch.
- Reject duplicate recovery/dispatch results without replacing the already-registered session or releasing its lease.
- Bound dispatch calls by the free execution slots available at the beginning of the dispatch phase; a faulty worker cannot create an unbounded claim loop by repeating an identity.
- Record recovered, dispatched, and completed counters immediately after each corresponding state change so a later exception in the same supervision cycle cannot erase successful work from the health snapshot.
- Add regression tests for duplicate recovery, duplicate dispatch, bounded claims, session preservation, and partial-cycle counter accuracy.
- Correct the independent-worker documentation to reflect the completed target-Windows Hermes and OMP restart acceptance.
- Acceptance: focused worker-service tests and the complete Windows regression matrix pass on Python 3.12 and 3.13.

**Status: complete (2026-12-25).** The focused worker-service regressions and full Windows CI matrix passed on the final implementation. [Run #114](https://github.com/Macilvoy/frankenstein/actions/runs/51816145862), attempt 3: Python 3.12 — **2,700 passed, 55 skipped, 2 warnings**; Python 3.13 — **2,700 passed, 55 skipped, 2 warnings**. Both PowerShell acceptance-script syntax checks passed.
### M36.2 — Lease-expiry recovery for live native executions

- Preserve the existing graceful-shutdown barrier: stop new claims/recovery, keep renewing and polling already-supervised executions, and exit only after terminal finalization/acknowledgement; shutdown-overdue remains a diagnostic, not permission to kill native work.
- Preserve lease renewal before native polling and task-control delivery. A failed/expired lease must never be reused.
- When a live execution loses its lease, reacquire only the same task/attempt through the normal authorization and adapter-identity checks, restore the existing native execution under the fresh lease, and resume the normal poll/control path.
- Accept a null recovery result only when the exact current attempt is durably terminal and finalized; then retry its terminal acknowledgement. Reject a mismatched recovered task/attempt.
- Keep cancellation cooperative: deliver the persisted cancel control to the native adapter, continue lease renewal and polling, and acknowledge/finalize only after terminal state. Do not release the lease or claim cancellation succeeded merely because the request was sent.
- Never redispatch, create a replacement attempt, infer native process exit from lease expiry, or discard persisted execution evidence when recovery is ambiguous or unsupported.
- Add regressions for nonterminal lease-loss reattachment, exact task/attempt identity, no redispatch, and the existing terminal-recovery fallback.
- Acceptance: focused worker lifecycle/recovery/service/control regressions and the full Windows CI matrix passed on Python 3.12 and 3.13. Existing target-machine acceptance remains separately recorded: live PostgreSQL worker integration (30 passed, 3 skipped), real Hermes execution/session reuse, and detached worker restart/recovery for both Hermes and OMP (M35.6). Hosted CI does not replace those gates.

**Status: complete (2026-12-25).** Final Windows CI [run #121](https://github.com/Macilvoy/frankenstein/actions/runs/51818302829): Python 3.12 — **2,702 passed, 55 skipped, 2 warnings**; Python 3.13 — **2,702 passed, 55 skipped, 2 warnings**. PowerShell acceptance-script syntax validation passed on both jobs.


### M36.3 — Worker recovery observability and diagnostics

- Preserve bounded, authored recovery failure details in the worker-service snapshot instead of reducing them to an exception class. Keep a separate error type, UTC observation time, and last recovery outcome.
- Distinguish a deferred recovery, an empty scan, and successful reattachment. An empty scan must not erase the last actionable deferred-recovery reason; only successful reattachment clears it. Keep deferred counters cumulative.
- Keep diagnostics observational: do not alter recovery eligibility, authorization, lease ownership, retry/backoff, dispatch, native process lifecycle, or terminal acknowledgement. Do not capture arbitrary adapter exception text, exception reprs, prompts, output, credentials, lease tokens, or process command lines.
- Document safe operator interpretation and add regressions for message retention, clearing on success, timestamps, bounded content, and no behavioural changes.
- Acceptance: focused worker-service tests and the full Windows Python 3.12/3.13 CI matrix passed. Run #126: Python 3.12 — **2,703 passed, 55 skipped, 2 warnings** in 54.40s; Python 3.13 — **2,703 passed, 55 skipped, 2 warnings** in 49.52s. Both PowerShell acceptance-script syntax checks passed.

**Status: complete (2026-12-25).** [Windows CI run #126](https://github.com/Macilvoy/frankenstein/actions/runs/51820065410) passed on both supported Python versions.


### M36.4 — Actionable worker CLI diagnosis

- Replace the raw status JSON dump with a concise read-only operator diagnosis that separates process liveness, heartbeat freshness, service lifecycle, active execution health, and recovery outcome.
- Add an explicit worker diagnose command and a stable JSON output mode for status/diagnose; both must read the existing status snapshot without starting the application runtime or connecting to PostgreSQL.
- Show retained recovery reasons even when the latest scan reports no recoverable execution. Surface active-session classifications only from the published health snapshot.
- Provide conservative, evidence-based next-step guidance and meaningful process exit codes for missing, stale, failed, or degraded workers.
- Never turn a diagnostic into an intervention: no stop, process termination, lease release, redispatch, or recovery action. Do not expose native execution IDs or arbitrary health payload fields in CLI output.
- Acceptance: focused diagnostics/CLI coverage and the full Windows Python 3.12/3.13 CI matrix passed. Run #129: **2,711 passed, 55 skipped, 2 warnings** on both Python versions; PowerShell acceptance-script syntax validation passed on both jobs.

**Status: complete (2026-12-25).** [Windows CI run #129](https://github.com/Macilvoy/frankenstein/actions/runs/51821369776) passed on both supported Python versions.


## M36.5 — Bounded confirmation of graceful worker shutdown

- Added opt-in `frank worker stop --wait` with configurable positive finite
  `--timeout` and `--poll-interval`; the existing non-blocking stop behavior
  remains the default.
- Added a platform-neutral read-only lifecycle observer. Success requires a
  published `stopped` service state, `can_exit=true`, and confirmed process
  exit. Missing/invalid status, stale heartbeat, failed service, unclean
  process exit, and timeout remain distinct unsuccessful outcomes.
- The observer never signals, kills, releases leases, or changes native task
  state. A timeout explicitly leaves graceful draining in progress.
- Added deterministic tests for successful drain, every uncertain terminal
  condition, timeout behavior, and invalid timing inputs; added CLI tests for
  parsing and exit/output behavior.
- Updated the README and operator guides. Final Windows CI [run #136](https://github.com/Macilvoy/frankenstein/actions/runs/51823253876) passed on Python 3.12 and 3.13 (2,727 passed, 55 skipped, 2 existing warnings per job); PowerShell acceptance-script syntax validation passed on both jobs. Detailed results are in `IMPLEMENTATION_PROGRESS.md`.


## M36.6 — Bounded confirmation of scheduled worker readiness

- Added opt-in `frank worker start --wait` with configurable positive finite
  timeout and polling interval. Existing non-blocking startup remains the
  default.
- Readiness requires one fresh status snapshot showing a live process,
  `state=running`, and `ready=true`. Missing status is allowed during the
  startup window; malformed/unreadable status, stale heartbeat, failed
  service, and premature process exit are non-success outcomes.
- The CLI captures the prior worker PID/start timestamp before requesting launch. Polling does not misclassify that previous generation (including failed/stopped status) as the result of the new asynchronous launch; the observer waits for a changed generation before classifying startup failures. A healthy already-running generation may still satisfy readiness.
- The observer is platform-neutral and read-only. It does not retry scheduler
  launches, stop the task, terminate a process, or alter native executions.
- Added deterministic observer and CLI tests, including argument validation
  before scheduler side effects; updated operator documentation.
- Final Windows CI [run #148](https://github.com/Macilvoy/frankenstein/actions/runs/51824676519) passed on Python 3.12 and 3.13: **2,746 passed, 55 skipped, 2 existing warnings per job**. PowerShell acceptance-script syntax validation passed on both jobs; detailed timing/results are in `IMPLEMENTATION_PROGRESS.md`.


## M36.7 — Readiness-aware worker lifecycle diagnosis (complete, 2026-12-25)

Worker diagnostics must not equate a live process with a ready service or a
published terminal state with confirmed process exit. The read-only diagnostic
projection reports starting, stopping, running with ready=false, and stopped
with a still-live process as warning states with conservative next steps. A
clean stopped state is healthy only after process exit is confirmed. This does
not change worker lifecycle, recovery, dispatch, lease, or shutdown behavior.
Regression coverage passes for each inconsistent snapshot. The exact PR head
passed the full Windows Python 3.12/3.13 CI matrix in [run #152](https://github.com/Macilvoy/frankenstein/actions/runs/51826985766): **2,751 passed, 55 skipped, 2 existing warnings** on each version. PowerShell acceptance-script syntax validation passed on both jobs.


## M36.8 — Require process-exit confirmation for repeated worker stop requests (complete, 2026-12-25)

A service snapshot with state=stopped must not make the CLI report a
successful stop while the worker host process is still alive. The default
stop command returns nonzero with explicit --wait guidance; wait mode observes
the in-progress shutdown without sending duplicate stop control. Only a stopped
snapshot with confirmed process exit and can_exit=true counts as success.
Stale status and timeout remain failures. This is a read-only wait correction
and must not terminate the process or change native execution state. Observer and CLI regressions passed. Final Windows CI [run #161](https://github.com/Macilvoy/frankenstein/actions/runs/51828805761): Python 3.12 — **2,758 passed, 55 skipped, 2 existing warnings**; Python 3.13 — **2,758 passed, 55 skipped, 2 existing warnings**. PowerShell acceptance-script syntax validation passed on both jobs.


## M36.9 — Reject non-finite worker supervision intervals (complete, 2026-12-25)

WorkerService previously accepted NaN and infinity for its poll interval and
maximum backoff because positivity comparisons do not reject NaN and infinity.
These values can produce invalid or unbounded wait behavior in the supervision
loop. Require both intervals to be numeric, positive, finite, and safely
representable before service construction completes; retain the existing
maximum-backoff-at-least-poll-interval constraint. Add regression coverage for
NaN, both infinities, and oversized integers. No lifecycle, dispatch, recovery,
lease, or execution behavior changes. Acceptance: focused worker-service
tests and full Windows Python 3.12/3.13 CI.

Final Windows CI [run #164](https://github.com/Macilvoy/frankenstein/actions/runs/51829640885): Python 3.12 — **2,766 passed, 55 skipped, 2 existing warnings**; Python 3.13 — **2,766 passed, 55 skipped, 2 existing warnings**. PowerShell acceptance-script syntax validation passed on both jobs.


## M37 — Phase 7 target-Windows acceptance preparation (merged; local acceptance pending)

The foreground native Hermes/OMP evaluation executor, pinned fixture and route
fingerprints, durable run ledger, native-attempt inspection, human review,
paired uncertainty, evidence-gated feedback, and explicit promotion/rollback
primitives already exist. M37 adds the missing repeatable target-Windows
operator entrypoint rather than duplicating those subsystems:

- `scripts/accept_m37_phase7_windows.ps1` fingerprints the selected local
  fixtures and routes, runs one explicitly selected pinned experiment through
  the foreground native adapters, then inspects durable run reservations and
  all persisted samples. It stops on the first failed stage.
- `docs/operations/PHASE_7_WINDOWS_ACCEPTANCE.md` defines prerequisites,
  privacy and cancellation boundaries, post-run human-review steps, evidence
  requirements, and Phase 7 exit criteria.
- The script never starts a worker, retries an uncertain native dispatch,
  persists prompts/raw output, or activates production routing.
- The Windows regression workflow now parses both the existing M35.6
  acceptance script and the new M37 script on Python 3.12 and 3.13 jobs.

The exact M36.9 main-branch acceptance is confirmed: workflow run
[\#165](https://github.com/Macilvoy/frankenstein/actions/runs/51829934984)
completed successfully for head
`5370a8f3376cd322ed31a7c911120db4032f06e2`; both Windows jobs and their
PowerShell syntax and full-suite steps succeeded. This M37 branch still needs
its own exact-head CI run.

**Still requires the target Windows machine:** execute representative
Frankenstein-owned workloads against the configured local Hermes and OMP
endpoints; review every completed run; collect available token/resource/latency
telemetry; establish paired quality/reliability/efficiency baselines; exercise
routing activation and rollback separately; complete operator-journey and
clean-install/recovery acceptance. CI cannot substitute for these local
dependencies or human review.


## M38 — Phase 7 benchmark bootstrap

The target-Windows preparation path now generates a pinned six-workload
synthetic Hermes-versus-OMP comparison, with explicit user-supplied model IDs,
local-only routes, fixture and route fingerprints, and a persisted experiment
definition. It never copies repository content or secrets, guesses model
identities, executes a model, or changes routing. The generated data is useful
for adapter/operations comparison only; representative task quality, human
review, resource telemetry, and release acceptance remain open.

## M38.1 — Native harness request-delivery parity

Implemented one shared request-delivery contract for Codex, Hermes, and OMP.
The renderer sends prompt, Context Engine/evaluation context, project and
verified-checkout identity, approved capability requirements, and execution
constraints through every active adapter. Context is untrusted JSON reference
data, bounded to 4 MiB, and invalid payloads fail before dispatch. A
content-free SHA-256 and delivery-count summary is retained with execution
identity. Adapter discovery reports the common Frankenstein delivery
capabilities while leaving native tool inventories explicitly unknown.

The contract does not normalize native agent loops, system prompts, tool
surfaces, context windows, inference settings, or model-server requests. The `frank task targets` operator output exposes verified adapter delivery and these remaining unknowns.
Exact-head Windows CI passed on Python 3.12 and 3.13 (2,785 passed, 55
skipped, 0 failed on each); the target-Windows smoke check with the user's
installed harnesses remains pending. No Phase 7 benchmark rerun or routing
change is part of this milestone.


## M38.2 — Start managed PostgreSQL during application activation

The CLI application activation path invokes the required-service gate whenever PostgreSQL orchestration is configured. The Windows PostgreSQL adapter reuses a healthy managed cluster or starts an existing initialized cluster with `pg_ctl`, then verifies readiness before database-backed commands continue. Verified stale PID files are removed automatically only when the recorded PID is absent, the file identifies the exact managed data directory and port, and the port is free. Malformed/mismatched files, live PIDs, occupied ports, and ambiguous process states fail closed; no process is killed and no competing startup is attempted. Added activation and process-manager regression tests plus an operator guide. The stale-PID implementation was corrected during review to use non-terminating Windows process-handle inspection. Exact-head full Windows CI passed in run [#52216637040](https://github.com/Macilvoy/frankenstein/actions/runs/52216637040) on Python 3.12 and 3.13 (2,833 passed, 55 skipped on each). Target-Windows clean-stop/start, already-running reuse, and stale-PID recovery checks remain to be performed on the user's machine. Installation, initialization, credential setup, and migrations remain separate operations.


## M38.3 — Live PostgreSQL worker and real Hermes acceptance (complete, 2026-12-28)

Target-Windows user-reported evidence:

- `frank.exe doctor` reports `postgresql: ready`, confirming the existing managed cluster is healthy. This read-only diagnostic does not exercise activation from a stopped state or stale-PID recovery.
- Live PostgreSQL worker integration (excluding the two real-harness cases): **14 passed, 1 skipped, 2 deselected in 12.41s**.
- Real Hermes worker execution and persisted result: **1 passed, 16 deselected in 471.31s**.
- Sequential real Hermes session reuse across worker tasks: **1 passed, 16 deselected in 716.81s**.

These results verify the live database/worker path, model-backed Hermes execution, durable result persistence, and native session continuity on the configured Windows machine. They are separate from hosted CI. They do not prove PostgreSQL auto-start from a stopped state, stale-PID recovery, representative Phase 7 quality, complete resource/token telemetry, or routing promotion safety.

The detached-supervisor process-kill/replacement gate remains satisfied by the separately recorded 2026-12-23 Hermes and OMP target-Windows acceptance. Detached supervision remains explicit opt-in; the ordinary process-local path is unchanged.

**Next:** the pinned Phase 7 experiment was already partially executed with real Hermes and OMP calls; it must be completed using a fresh experiment definition with a sufficient immutable run budget. In `phase7-hermes-omp-001`, the operator-workflow Hermes baseline completed, the OMP candidate used an incorrect model fingerprint, and the architecture-audit Hermes baseline timed out. In `phase7-hermes-omp-002`, the OMP route fingerprint was corrected to `385ca0c2…`; the operator-workflow Hermes baseline and OMP candidate both completed. The architecture-audit Hermes baseline failed and was reconciled after native PID absence. Nine remaining runs were blocked because the immutable `max_runs=12` budget was insufficient. The first experiment retains stale OMP fingerprint `04f3f16f…`. Thus, the six-workload comparison is **partially executed, not complete**. A fresh experiment with sufficient run capacity, the corrected route fingerprint, complete per-run human review, and measured telemetry is required. These synthetic results are operational comparison evidence only; representative repository workloads, statistical sufficiency, and routing activation/rollback require separate review and authorization. Do not promote a route based on the partial experiment.


## M39 — Dispatch-time Context Engine activation

**Implementation added; target-Windows local-provider acceptance pending.**

- The worker now passes its persisted execution attempt to context preparation,
  so the Context Engine receives the assigned role and model metadata.
- Verified model context-window and maximum-output limits flow from model
  discovery through routing into the queued attempt. Context budgets subtract
  output/harness reserves; a configurable 16,000-token default applies when
  model metadata is absent.
- Project tasks automatically promote safe backticked repository paths and
  code-like identifiers into bounded path/symbol retrieval. The local code
  index is not built for ordinary prose-only requests.
- Hindsight is configured automatically and resolves
  `project-<stable-project-id>` by default, with optional explicit
  per-project overrides; authorization remains read-only and project-scoped.
  OpenWiki
  is discovered from its local package/Node installation without a separate
  enable flag. Provider outages remain diagnostics and do not block
  Frankenstein startup or task execution.
- The execution coordinator validates and persists content-free Context
  Engine telemetry on the queued attempt before native dispatch: budget and
  token estimates, omissions/compression, repository retrieval, cache metrics,
  and provider status/admission counts. Unknown or malformed fields are
  discarded; retrieved content is never persisted in telemetry.
- Regression coverage covers attempt propagation, custom-builder
  compatibility, model-aware budget calculation, automatic code/path
  retrieval, deterministic project-bank selection, no-project behavior,
  cross-project record rejection, required-memory fail-closed behavior, and
  delivery of admitted Hindsight memory into the rendered native harness
  prompt. Exact-head hosted Windows CI passed on Python 3.12 and 3.13 in [run
  #52292753163](https://github.com/Macilvoy/frankenstein/actions/runs/52292753163).
  Target-Windows provider acceptance remains pending because mocked recall
  does not prove live retrieval relevance or task-level quality.


### Local context provider lifecycle — implementation and hosted CI complete; target-Windows acceptance pending

Worker startup now starts configured context providers after the required database gate. OpenWiki is a reusable application-session process rather than a per-retrieval subprocess. Hindsight can be installed into Frankenstein's isolated Python environment, then automatically started and health-checked on a dedicated loopback endpoint. Healthy user-owned Hindsight endpoints are reused and never stopped only when `FRANKENSTEIN_HINDSIGHT_URL` explicitly configures them; the default endpoint is reserved for the Frankenstein-managed process. Frankenstein-owned provider processes are closed when the application session ends. See [Local context provider lifecycle](docs/operations/LOCAL_CONTEXT_SERVICES.md).

Exact-head hosted Windows CI passed on Python 3.12 and 3.13 in [run #52292753163](https://github.com/Macilvoy/frankenstein/actions/runs/52292753163). The user's dedicated `project-frankenstein` bank now contains four retained facts; live task-level recall and relevance remain pending. Target-Windows acceptance against that bank and the populated OpenWiki project remains pending.


## M39.1 — Execution-scoped local inference transport foundation (implemented; integration pending)

The first transport foundations for safe local-model inference credential delivery
are now in `main`:

- M39.1.1 adds a versioned binary frame protocol with bounded strict-JSON
  control frames, opaque binary data frames, stream IDs, end markers, and
  cancellation markers. Per-stream sequencing and aggregate request/response
  byte budgets reject invalid transitions, replay, and oversized streams.
- M39.1.2 adds a dedicated Windows message-mode named-pipe server/client.
  It reuses the established AppContainer token, user SID, per-execution
  package SID, and Job Object membership checks, authenticating the actual
  connected process before reading inference frames. The inference transport
  is separate from the bounded credential-broker RPC protocol.
- The transport supports bounded multiplexed streams, request/response
  direction enforcement, synchronous bounded writes for kernel backpressure,
  full-duplex client I/O, and cancellation/teardown. Opt-in target-Windows
  acceptance tests cover AppContainer streaming, same-user non-AppContainer
  rejection, and cross-execution package identity rejection.
- The credential operations guide now states the correct boundary: the
  harness receives an authenticated per-execution IPC endpoint, never the
  upstream API key or a reusable proxy token.

Exact-head Windows regression run
[\#345](https://github.com/Macilvoy/frankenstein/actions/runs/52321380439)
passed on Python 3.12 and 3.13: **2,888 passed, 58 skipped, 0 failed** on
each runtime. The opt-in native AppContainer acceptance tests are present but
were not enabled in hosted CI and still require execution on the target
Windows machine.

**Not yet enabled:** the pipe is not owned by the supervisor lifecycle and is
not connected to an HTTP inference gateway or Hermes/OMP private configuration
overlays. Protocol capture from the installed Hermes 1.0.2 and OMP 19.8.6,
trusted credential lease integration, fixed-route upstream streaming,
supervisor startup/shutdown/cancellation wiring, native target-machine
acceptance, and real local-model inference remain required. Automatic
Hermes/OMP local-model credential delivery stays disabled until every
security and operational gate in
`docs/architecture/EXECUTION_SCOPED_INFERENCE_GATEWAY.md` passes.


## M39.2 — Optional supervisor ownership for inference IPC (implemented)

The detached Windows supervisor can now own an explicitly injected inference
frame handler and its execution-scoped pipe:

- The trusted handler factory is a composition dependency, never a bootstrap
  request field. It receives the persisted task/attempt selectors, harness ID,
  and supervisor-generated execution ID before the child is launched. This
  allows missing credentials or authorization to fail before child startup.
- Enabling the hook requires AppContainer isolation. The supervisor removes
  caller-supplied broker/inference pipe environment values and injects only
  `FRANKENSTEIN_INFERENCE_PIPE` with its generated named-pipe endpoint.
- The server is bound to the actual child's package SID and Job Object, is
  started before child resume, and is cancelled/joined on terminal completion,
  launch failure, or shutdown. The supervisor closes the handler after the
  pipe stops; handler initialization, frame-handler, and cleanup failures are
  surfaced through fixed safe lifecycle errors rather than raw exception text.
- Portable lifecycle/composition tests verify startup ordering, authenticated
  peer binding, endpoint-only environment delivery, and handler teardown.
  The full Windows regression suite passed on Python 3.12 and 3.13 in run
  [\#350](https://github.com/Macilvoy/frankenstein/actions/runs/52323813692).

**Still disabled by default:** the installed Hermes/OMP worker composition
does not configure the inference handler factory. The next milestone is the
harness-side HTTP-to-pipe bridge, private configuration overlays, protocol
capture from the installed Hermes 1.0.2 and OMP 19.8.6, target-Windows native
acceptance, and real local inference.


## M39.3 — Credential-leased local inference gateway core (implemented; harness integration pending)

The trusted gateway core now exists in
`integrations/local_model_inference_gateway.py`:

- The handler factory resolves the existing `local-model-api-key` through
  the four credential authorization layers, the native OS provider, persistent
  lifecycle state, and an execution-bound `CredentialLease`. Legacy stored
  credentials are registered through an explicitly authorized initialization
  operation; revoked credentials fail closed.
- The gateway connects only to a trusted loopback origin and initially permits
  `POST /v1/chat/completions` and `GET /v1/models`. It rejects arbitrary
  headers, caller authorization, absolute URLs, unapproved paths, and
  non-JSON inference bodies.
- Request bodies, active streams, and response chunks are bounded. Responses
  are forwarded in 64 KiB chunks; cancellation and upstream failures use fixed
  error codes. Prompts, completions, and credential material are not logged.
- `local-model set/status/revoke` now use persistent lifecycle state and
  append-only audit events. Rotation and revocation invalidate existing
  inference leases through the persistent lifecycle guard. Hindsight's
  existing child-only environment delivery remains separate; an already
  running Hindsight process retains its launch-time environment until stopped.
- The execution-scoped gateway factory is intentionally not wired into the
  installed Hermes/OMP worker composition. No automatic key delivery is
  enabled until the harness bridge and real compatibility gates pass.
- A target-Windows opt-in AppContainer probe now checks sibling-process
  loopback connectivity and host-process isolation. It has not yet been run on
  the target machine.

PR [#48](https://github.com/Macilvoy/frankenstein/pull/48) is merged.
Windows regression run [#355](https://github.com/Macilvoy/frankenstein/actions/runs/52329142961)
passed on Python 3.12 and 3.13.

**Operator-managed / deferred:** Hermes and OMP model/provider configuration is now performed manually by the operator. Frankenstein development does not schedule further local harness setup, protocol-capture, or real-inference acceptance work. Existing opt-in gateway code remains disabled by default.


## M39.4 — AppContainer-local HTTP bridge and opt-in Hermes/OMP wiring (implemented; runtime validation pending)

The HTTP compatibility path and supervisor wiring are now implemented:

- PR [#50](https://github.com/Macilvoy/frankenstein/pull/50) adds a bounded
  loopback HTTP-to-pipe bridge. It authenticates a per-execution local
  capability, strips the local Authorization header before IPC, supports only
  `POST /v1/chat/completions` and `GET /v1/models`, streams responses, and
  applies bounded concurrency, queues, request sizes, timeouts, and
  cancellation.
- PR [#51](https://github.com/Macilvoy/frankenstein/pull/51) adds the
  AppContainer-side wrapper. It runs inside the execution's AppContainer and
  Job Object, connects to the supervisor's authenticated named pipe, and
  hosts the HTTP listener on package-local loopback for the Hermes/OMP sibling
  process. The full-trust supervisor does not host this HTTP listener, and no
  machine-wide loopback exemption is used.
- The wrapper creates persistent, credential-free Hermes and OMP profiles
  under the task AppContainer profile's private LocalAppData (AC) directory. The same
  profile is reused across attempts for a task, preserving native session
  IDs without sharing sessions across tasks or projects. The harness receives
  only a fresh execution-scoped local bridge capability; the stored Unsloth
  API key remains in the trusted supervisor gateway and is injected only into
  the fixed upstream request. The capability is registered with the output
  redactor and is not forwarded over IPC.
- PR [#52](https://github.com/Macilvoy/frankenstein/pull/52) wires the wrapper
  into the detached supervisor lifecycle and exposes an explicit
  `enable_local_model_inference` option in the installed worker composition.
  The option remains false by default until native acceptance and real
  Hermes/OMP compatibility are verified.
- The Windows CI workflow runs the full Python 3.12/3.13 regression matrix and
  a focused native task-profile LocalAppData (AC) lookup. The broader AppContainer
  IPC tests remain opt-in target-machine acceptance because hosted CI does not
  provide the installed harness runtime environment.
- `scripts/accept_m39_local_inference_windows.py` provides a target-machine
  real-inference check using the already stored OS credential. It launches
  both installed harnesses in AppContainers, suppresses prompts/completions,
  and reports only pass/fail markers.

The task-scoped harness profiles intentionally do not copy global Hermes/OMP
settings, skills, or credentials. Session data is retained only inside the
matching project/task profile. If operational testing requires non-secret
user settings, add them through a narrow allowlist rather than copying whole
user profiles.

**Operator-managed / deferred:** target-machine AppContainer IPC, installed harness protocol capture, private profile-schema validation, and real local inference acceptance are not active Frankenstein development gates. Automatic credential delivery remains disabled; no production harness integration is claimed.


## Automatic local model discovery and selection

The local OpenAI-compatible endpoint's authenticated `/v1/models` catalog is
the source of truth for the active local model. Frankenstein now has a shared,
bounded discovery component; per-execution Hermes/OMP config overlays use its
model identity and advertised limits; the inference gateway re-detects before
each completion and rewrites the request model field so a model swap takes
effect even while a harness remains running. Managed Hindsight re-checks on
recall and restarts only its own child when the selected model changes.
`frank credentials local-model status` reports the detected model without
revealing the API key.

If the endpoint exposes exactly one model, it is selected automatically. A
single server-marked active/loaded model takes precedence when several are
listed. An ambiguous multi-model catalog fails closed unless
`FRANKENSTEIN_LOCAL_MODEL_ID` explicitly selects an advertised model. Context
and output limits are applied only when the endpoint supplies them.

**Validation status:** hosted Windows CI covers the parser, credential, lifecycle, gateway, wrapper, and Hindsight code. Target-machine Hermes/OMP model setup and inference acceptance are operator-managed and deferred; automatic inference delivery remains opt-in and disabled by default.


### Operational scope decision — local harness model setup (2026-12-29)

Hermes and Oh My Pi local-model/provider configuration is operator-managed.
Frankenstein development will not continue changing harness model settings,
running local inference acceptance loops, or making unrelated project work
depend on those checks. Existing inference gateway and AppContainer code
remains opt-in and disabled by default; no automatic credential delivery is
enabled. This scope decision does not waive the existing credential, process
isolation, or project-boundary requirements.

## M40 — Session-scoped local context provider lifecycle

Worker startup activates configured Context Engine providers after required
database services are ready. OpenWiki uses one persistent Node bridge per
application session. Hindsight is an optional, explicitly installed integration
that reuses only an explicitly configured user endpoint or starts the
Frankenstein-managed executable on its dedicated loopback endpoint. Managed
Hindsight data and profile paths are isolated under Frankenstein LocalAppData.
Shutdown closes only provider processes created by the current application.
Hosted Windows CI passed; target-Windows recall relevance and populated
OpenWiki acceptance remain operator validation items. See
[Local context provider lifecycle](docs/operations/LOCAL_CONTEXT_SERVICES.md).

## M41 — Optional Context Engine startup isolation

Unexpected exceptions during optional Context Engine provider activation are
recorded as application diagnostics and do not prevent worker-service
construction. Provider startup is attempted once per application session;
partial startup is not repeated. A task that explicitly requires an unavailable
provider still fails closed during retrieval. Focused regression coverage and the full Windows Python 3.12/3.13 matrix passed in [run #52412921743](https://github.com/Macilvoy/frankenstein/actions/runs/52412921743).

