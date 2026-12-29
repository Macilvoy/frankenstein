# Frankenstein — Authorization & Human Approval Orchestration Progress

## Baseline
- **Date**: 2026-12-18
- **Baseline test run**: `.\\.venv\\Scripts\\python.exe -m pytest -q` -> **1083 passed, 8 skipped, 2 warnings** in 21.37s.
- **Working tree**: Pre-existing untracked files and backups preserved untouched. Root `utility.py` untouched.

## Implementation Plan
1. **Stage 1 — Authorization Contracts & State Machine**
   - `core/policies/authorization.py`: `AuthorizationOutcome` (`satisfied`, `requires_human_approval`, `denied`, `unknown`), `AuthorizationContext`, `AuthorizationDecision`, `ApprovalEvidence`, `RejectionEvidence`, `AuthorizationPolicyEvaluator` protocol, `compute_policy_context_fingerprint`, `evaluate_authorization` (fail-closed), sensitive-data & approver-identity validation.
   - `core/policies/__init__.py`: Export contracts.
   - `core/orchestrator/state_machine.py`: Allow `READY -> WAITING_FOR_APPROVAL`, `READY -> FAILED`, and `WAITING_FOR_APPROVAL -> READY` (removing direct `WAITING_FOR_APPROVAL -> EXECUTING`).
2. **Stage 2 — Atomic Persistence, Worker Claim, & Service Operations**
   - `core/orchestrator/repositories.py`: Atomic `record_approval_required`, `approve_task`, `reject_task`, `revoke_authorization`, `record_authorization_failure`, and approval/revocation verification helpers.
   - `core/orchestrator/workers.py`: `peek_ready_task` (no lease), `claim_authorized_task` (revalidates task version, requirements, authorization, and approval evidence inside `task -> attempt -> lease` lock order).
   - `core/orchestrator/service.py`: Service methods for `approve_task`, `reject_task`, `revoke_authorization`, `find_ready_task`, `claim_authorized_task`, `record_approval_required`, `record_authorization_failure`.
3. **Stage 3 — Trusted Dispatch Preparation, Recovery, & Runtime Enforcement**
   - `integrations/worker.py`: Support trusted 10-step dispatch preparation and authorization/revocation verification during `recover_next_execution()`, while preserving low-level `HarnessWorker` compatibility.
   - `core/application.py`: Enforce `authorization_evaluator` and trusted `_build_context_result()` preparation in `ApplicationRuntime.create_harness_worker()`.
4. **Stage 4 — Comprehensive Tests & Full Verification**
   - Unit and integration tests covering all required scenarios.
   - Focused test run + complete test suite run.

## Completed Stages
- Baseline established (1083 passed, 8 skipped) and backups created at `backups/auth_orchestration_20261218_231949`.
- **Stage 1 — Authorization Contracts & State Machine** (Completed):
  - Created `core/policies/authorization.py` and `core/policies/__init__.py` with `AuthorizationOutcome`, `AuthorizationContext`, `AuthorizationDecision`, `ApprovalEvidence`, `RejectionEvidence`, `AuthorizationPolicyEvaluator`, `compute_policy_context_fingerprint`, `evaluate_authorization` (fail-closed), `validate_approver_identity`, `validate_no_sensitive_data`, `validate_requirements`.
  - Updated `core/orchestrator/state_machine.py` (`READY -> WAITING_FOR_APPROVAL`, `READY -> FAILED`, `WAITING_FOR_APPROVAL -> READY`).
  - Verified with `pytest -q tests/test_m275_orchestration_boundaries.py tests/test_m275_database_boundaries.py tests/test_m275_control_claim_boundaries.py` (136 passed).

- **Stage 2 — Atomic Persistence, Worker Claim, & Service Operations** (Completed):
  - Added `verify_approval_for_dispatch` and `verify_recovery_authorization` to `core/policies/authorization.py` and exported in `core/policies/__init__.py`.
  - Added atomic `record_approval_required`, `record_authorization_failure`, `approve_task`, `reject_task`, and `revoke_authorization` to `core/orchestrator/repositories.py`.
  - Added `peek_ready_task` and `claim_authorized_task` to `core/orchestrator/workers.py`.
  - Added `find_ready_task`, `claim_authorized_task`, `record_approval_required`, `record_authorization_failure`, `approve_task`, `reject_task`, and `revoke_authorization` to `core/orchestrator/service.py`.
  - Verified with `pytest -q tests/test_m275_orchestration_boundaries.py tests/test_m275_database_boundaries.py tests/test_m275_control_claim_boundaries.py` (136 passed).

- **Stage 3 — Trusted Dispatch Preparation, Recovery, & Runtime Enforcement** (Completed):
  - Updated `integrations/worker.py`: added trusted 10-step dispatch preparation (`_claim_and_dispatch_trusted`), authorization/revocation verification during `recover_next_execution()`, and preserved low-level `HarnessWorker` compatibility.
  - Updated `core/application.py`: enforced `authorization_evaluator` and trusted `_build_context_result()` preparation in `ApplicationRuntime.create_harness_worker()` and `create_application()`.
  - Verified with `pytest -q tests/test_m275_worker_lifecycle.py tests/test_worker_recovery.py tests/test_context_application.py` (42 passed).

- **Stage 4 — Comprehensive Tests & Full Verification** (Completed):
  - Created `tests/test_authorization_orchestration.py` (19 tests covering all authorization outcomes, unknown default-deny, missing/broken evaluator fail-closed, standard runtime enforcement, approval & rejection lifecycle, invalid approver identity, stale approval/policy-context/requirement changes, concurrent claim conflicts, project/checkout mismatches, context preparation failures before claiming, revocation & expired lease recovery, retry re-evaluation, duplicate dispatch prevention, event atomicity & sensitive-data rejection, and low-level custom worker compatibility).
  - Focused test run: `.\\.venv\\Scripts\\python.exe -m pytest -q tests/test_authorization_orchestration.py` -> **19 passed** in 0.69s.
  - Complete test suite run: `.\\.venv\\Scripts\\python.exe -m pytest -q` -> **1102 passed, 8 skipped, 2 warnings** in 20.96s (baseline: 1083 passed, 8 skipped).

## Remaining Tasks
- None. Feature implementation and verification complete.

## Final Review Follow-up
- Final review found that unrelated task events between an approval request and its human decision increment the task version. The prior exact-adjacency check incorrectly rejected otherwise valid approvals/rejections. The repository now accepts a valid request version older than the current task version while still requiring a non-negative integer strictly earlier than the decision version.
- Added regression coverage for both approval and rejection after an intervening audit event.
- Removed duplicate `peek_ready_task` and `claim_authorized_task` definitions from `core/orchestrator/workers.py`.
- Reserved `authorization.*` and `worker.*` event namespaces from generic `append_event`, blocked generic `WAITING_FOR_APPROVAL -> READY` transitions, and required approval-event actor identity to match the recorded approver.
- **Verification superseded:** see the 2026-12-20 full-suite verification records below.

## Notes
- **Migrations**: No schema migration was required; all authorization, approval, rejection, and revocation evidence is stored atomically in `frank_tasks` and `frank_task_events`.
- **Verification scope**: Database persistence and concurrency tests run against an in-memory transactional PostgreSQL double (`InMemoryDatabase`) rather than a live PostgreSQL server; SQL syntax and transaction boundaries match `PostgresTaskRepository` and `WorkerCoordinator`.

### Resource lifecycle integration batch

- Added a registered-checkout resource service boundary for preview, activation, rollback, history inspection, and recovery reconciliation.
- Added a read-only retention reference inventory covering current locks and both snapshots of every validated history entry across registered checkouts.
- Retention inventory fails closed when any registered checkout or snapshot cannot be inspected. No automatic deletion is enabled; immutable package versions remain preserved.

## Full-suite verification — 2026-12-20

- Earlier user-reported command: `.\\.venv\\Scripts\\python.exe -m pytest -q`.
- Earlier result: **1,130 passed, 18 skipped, 2 warnings** in **27.30s**.
- This was superseded by the final full-suite run recorded below.

## Control-interface and automatic service-startup foundation — 2026-12-20

- Added `ApplicationRuntime.start_required_services()` as a shared lifecycle entrypoint. It starts only explicitly required services, defaults to PostgreSQL when orchestration is configured, and requires a successful operation plus a healthy `ready` inspection before continuing.
- Reuses the existing `EnvironmentManager.services` / `ServiceManager`; no parallel service lifecycle implementation was introduced.
- Persistent PostgreSQL is not stopped when the application closes. Startup reuses an already healthy service and refuses to continue when a required dependency is degraded or unhealthy.
- Added the initial `frank` console entrypoint and interactive terminal prompt, plus `status`, `doctor`, and `services list|start|stop` commands.
- CLI startup composes the shared application runtime. It enables automatic PostgreSQL startup only when all local orchestration database and credential configuration files are present; otherwise it opens in diagnostic/service-management mode without starting unrelated services.
- Added focused tests for application service startup policy, readiness failure, duplicate dependency rejection, CLI command parsing, service controls, and failure exit status.
- Updated README with current CLI commands and explicit limitations.
- **Not yet implemented:** task submission/interactive task workflows, shared Control API transport, dashboard startup integration, dashboard UI, Windows boot-time service startup, and automatic configuration/bootstrap of the orchestration database and application credential.

## M27.6 — Worker execution recovery and PostgreSQL clock consistency

- Confirmed terminal recovery reconciles already-terminal native executions from persisted reconciliation evidence without calling native `poll()` or `start()`; failed finalization preserves the lease and evidence.
- Confirmed shutdown blocks new dispatch while allowing existing execution recovery and native reattachment; recovery never redispatches.
- Standardized worker coordination SQL on PostgreSQL `clock_timestamp()` rather than transaction-start `CURRENT_TIMESTAMP` for claim eligibility, lease creation/expiry, heartbeat, release, recovery, task/event timestamps, and finalization.
- Added database-boundary regression coverage for claim, heartbeat, release, expired-lease recovery, and finalization clock semantics.
- Updated terminal-recovery query assertions to require the wall-clock function.
- Focused worker/recovery/database validation passed locally: 107 passed.
- Full-suite validation exposed two stale SQL-string assertions still expecting `CURRENT_TIMESTAMP`; production SQL correctly uses `clock_timestamp()`. Updated those assertions to match the new database wall-clock contract.
- User-reported focused verification after the assertion updates: `.\\.venv\\Scripts\\python.exe -m pytest -q tests\\test_m275_control_claim_boundaries.py::test_heartbeat_renews_exact_lease_and_returns_updated_timestamps tests\\test_m275_pre_dispatch_lease_expiry.py` -> **2 passed** in 0.42s.
- Earlier user-reported complete verification: **1,140 passed, 18 skipped, 2 warnings** in 31.37s.
- Added opt-in live PostgreSQL integration coverage in `tests/test_live_postgres_worker_integration.py` for concurrent claims, expired-lease retention and recovery handoff, and shutdown behavior that blocks new dispatch while permitting existing-execution reattachment.
- The integration fixture uses the existing local credential-backed database runtime, creates a fresh random schema, applies migrations there, and drops only that schema during cleanup. It does not connect to or mutate the configured application schema.
- Enable the live tests in PowerShell with `$env:FRANKENSTEIN_POSTGRES_INTEGRATION = "1"`, then run `& .\\.venv\\Scripts\\python.exe -m pytest -q tests\\test_live_postgres_worker_integration.py`. The tests are skipped by default.
- User-reported live PostgreSQL result: **3 passed** in **2.33s** against the configured local PostgreSQL service. Verified concurrent claim exclusivity, expired execution lease retention/reclamation without redispatch, and shutdown behavior that blocks new dispatch while allowing existing execution reattachment. Each test used a fresh isolated schema, cleaned up by the fixture.

## Final verification — 2026-12-20

- User-reported command: `& .\\.venv\\Scripts\\python.exe -m pytest -q -ra`.
- Result: **1,143 passed, 18 skipped, 2 warnings** in **31.35s**.
- This run was performed after the live PostgreSQL integration tests passed, with the integration opt-in environment variable still enabled; the three live PostgreSQL tests are therefore included in the passing total.
- Skips are attributable to Windows environment limitations: POSIX permission tests and symlink creation privileges are unavailable. The two warnings are expected project-registry backup-recovery warnings (corrupt primary recovered from validated backup; missing primary recovered from validated backup).
- This closes the M27.6 live PostgreSQL worker claim/recovery/shutdown validation and confirms the full suite passes on the user's Windows environment.
- Broader representative end-to-end workflow evaluation and measured task-quality, reliability, and efficiency baselines remain outstanding.


## CLI task submission foundation — 2026-12-20

- Added `frank task submit "INSTRUCTION" [--project ID] [--checkout UUID]` and `frank task show TASK_ID`, with equivalent interactive prompt commands.
- CLI operations call the existing `OrchestrationService.create_task()` and `get_task()`; no task lifecycle or persistence logic is duplicated in the interface.
- Submission persists a `TaskRequest` and reports its authoritative initial status. The CLI explicitly states that submission does not yet dispatch execution.
- Task operations fail closed when persistent orchestration is not configured. Existing service-management commands remain usable in diagnostic mode.
- Added parser, persistence-delegation, task-inspection, and unavailable-runtime tests in `tests/test_cli.py`.
- User verified CLI task submission and lookup against the configured PostgreSQL service; the CLI persists tasks but does not yet dispatch them.
- **Next implementation slice:** connect task preparation, planning/routing, persisted attempt creation, and trusted worker dispatch to an explicit run/worker lifecycle. Do not equate task submission with execution.


## M27.7 — Atomic execution preparation

**Implemented and locally verified — 2026-12-20.**

- Added `PostgresTaskRepository.prepare_execution()` to atomically insert a queued execution attempt, assign it to the task, transition `PLANNING -> READY`, increment the task version, and append an `execution.prepared` event in one database transaction.
- Added `OrchestrationService.prepare_execution()` to validate the persisted task version and selected plan, reject missing routes/roles and escalation-required plans, and delegate to the atomic repository boundary.
- The worker remains unchanged: it still consumes an already-persisted READY task and its current queued attempt. Preparation does not dispatch or start a harness.
- Added service-boundary and repository SQL-contract tests.
- User-reported focused verification: **43 passed** across `tests/test_m275_orchestration_boundaries.py` and `tests/test_execution_preparation_repository.py`.
- User-reported full-suite verification after M27.7: **1,153 passed, 18 skipped, 2 warnings** in **30.74s**.

**Next integration step:** connect task validation/context preparation and real capability discovery to this preparation boundary, then expose an independently managed worker lifecycle. Do not mark a task READY until context, routing, and authorization prerequisites are satisfied.


## M27.8 — Evidence-backed capability inventory

**Inventory boundary implemented and locally verified — 2026-12-20.**

- Added `core/orchestrator/capabilities.py` with a read-only `CapabilityCatalog` over the registered harness adapters.
- The catalog accepts explicit model-catalog and harness/model compatibility providers. Both must be configured together; no model names or capabilities are inferred.
- Only harnesses reporting confirmed availability are considered for model discovery. Only explicitly compatible model/harness pairs are included in the executable-target inventory.
- Only capabilities carrying `EvidenceStatus.VERIFIED` are exposed as verified routing capabilities. Detected/configured/inferred evidence is not promoted.
- Discovery failures are isolated per harness/model and recorded as bounded diagnostics; raw exception messages are not copied into the inventory.
- The catalog deliberately does not fabricate quality, latency, cost, context capacity, or model compatibility. Those measurements remain explicit inputs to later routing integration.
- Added focused tests for verified evidence, missing providers, unavailable harnesses, identity mismatch, unverified compatibility, and isolated inspection failure.
- User-reported focused verification: **8 passed** in **0.44s**.
- User-reported full-suite verification after M27.8: **1,161 passed, 18 skipped, 2 warnings** in **30.07s**.
- The 18 skips are documented Windows symlink/permission limitations; the two warnings are expected project-registry backup-recovery warnings.

**Remaining integration:** supply real model catalog and compatibility providers, bind the inventory into task analysis/role selection and routing, then connect authorization and context preparation before M27.7 atomic READY preparation.


## M27.8 — Verified capability to routing bridge

**Implemented and locally verified — 2026-12-20.**

- Added `core/orchestrator/capability_routing.py` to bind explicit routing profiles to discovered, verified harness/model targets.
- Discovery remains authoritative for target identity, availability, verified capabilities, and known model context capacity.
- Routing profiles remain authoritative only for explicit routing measurements (quality, latency, cost) and fallback locality when model locality is unknown.
- Caller-supplied capabilities cannot expand the verified capability set; unknown or undiscovered targets cannot be made routable by supplying a profile.
- Duplicate profiles and identity mismatches are rejected. Missing profiles produce no routing candidate.
- Added six focused tests in `tests/test_capability_routing.py`.
- Commits: `323a5f8` (routing bridge), `372ebb7` (tests).
- User-reported focused verification: **17 passed** across planning, routing, and capability inventory tests.
- User-reported full-suite verification after the planning entry point: **1,170 passed, 18 skipped, 2 warnings** in **30.09s**. User should pull and run the focused and full test commands before this slice is marked verified.


## M27.8 — Inventory-backed planning entry point

**Implemented and locally verified — 2026-12-20.**

- Added `build_discovered_execution_plan()` as the planning entry point over the verified capability inventory and strict routing-profile bridge.
- The planner accepts task type, required capabilities, role definitions, and routing measurements as explicit inputs. It does not pretend to infer task intent from raw text.
- Only verified inventory capabilities can satisfy role/routing requirements. A detected-only capability does not qualify.
- Missing routing profiles result in no route; unmet verified capability requirements trigger escalation rather than silently weakening constraints.
- Added three focused planning tests. Fixtures are self-contained and do not depend on test-module import behavior.
- Commits: `23e1fc4` (planner), `613db79` (initial tests), `6104f3b` (fixture isolation).
- User-reported focused verification: **17 passed** across planning, routing, and capability inventory tests.
- User-reported full-suite verification after the planning entry point: **1,170 passed, 18 skipped, 2 warnings** in **30.09s**.


## M27.8 — OMP model catalog discovery

**Implemented and locally verified — 2026-12-20.**

- Added `integrations/model_discovery.py` with `OmpModelDiscoveryProvider`, implementing both the model-catalog and compatibility provider contracts.
- Reads the documented machine-readable `omp models --json` chat catalog and preserves provider-qualified model identity, display name, context window, and output-token limit when supplied.
- Compatibility is accepted only for models present in the latest successful OMP catalog snapshot. A catalog entry proves that OMP exposes the model as a chat selection; it does not prove credentials are valid or that a live request will succeed.
- Uses the metadata-only list command, disables ambient extension discovery, does not force an online refresh, does not execute command-backed credentials, and sends no model prompt.
- Codex and Hermes do not yet have equivalent non-interactive catalog providers connected. They remain undiscovered rather than receiving guessed model lists.
- Added `tests/test_model_discovery.py` for catalog parsing, identity, compatibility snapshot invalidation, invalid payloads, command failures, output limits, and unsupported harnesses.
- Added `ApplicationRuntime.discover_capabilities()` as an explicit, lazy entry point that composes the default harness registry with the OMP catalog provider. Application startup remains free of model-catalog subprocess calls.
- Added `tests/test_capability_application.py` for application-level discovery wiring and lifecycle guards.
- Commits: `d1e9830` (provider), `1d7f826` (provider tests), `3a2b7c4` (application wiring), `4bd3058` (application tests).
- User-reported focused verification: **34 passed** across model discovery, application wiring, planning, routing, and capability inventory tests.
- User-reported full-suite verification: **1,187 passed, 18 skipped, 2 warnings** in **31.56s**.
- User-reported live discovery found `omp / unsloth/unsloth/Qwen4-35B-A3B-GGUF`, with a catalog-reported context window of **69,000 tokens**. Codex and Hermes correctly reported that their model providers are not implemented yet.


## M27.8 — Installed-environment capability discovery verification

- User ran the explicit discovery command against the installed harness registry.
- Confirmed live inventory target: `omp / unsloth/unsloth/Qwen4-35B-A3B-GGUF`.
- OMP catalog reported context window: **69,000 tokens**.
- Codex and Hermes diagnostics were `model discovery failed (NotImplementedError)`, as expected until their providers are implemented.
- This verifies OMP discovery end-to-end through the capability catalog on the user's machine. It does not verify provider authentication or live model execution.


## M27.8 — Codex App Server model catalog

**Implementation committed; local verification pending — 2026-12-20.**

- Added `CodexModelDiscoveryProvider` using the documented Codex App Server stdio JSONL protocol.
- Performs only `initialize`, `modelProvider/list`, and `model/list` metadata requests. It does not create a thread, start a turn, or send a prompt.
- Reads the active default provider ID and the model selection identifiers from the same app-server process, avoiding guessed provider identities.
- Uses picker-visible models only and rejects catalogs that exceed the configured single-page limit rather than silently truncating.
- Preserves only documented input modalities as verified capabilities (`text-input`, `image-input`). Context capacity, locality, cost, latency, and authentication remain unknown unless another evidence source supplies them.
- Compatibility is limited to the latest successful snapshot for the exact active provider/model pair. This is catalog compatibility, not proof of a successful authenticated execution.
- Added `CompositeModelDiscoveryProvider` to dispatch model catalog and compatibility requests by harness identity.
- Updated `ApplicationRuntime.discover_capabilities()` to include Codex and OMP providers. Hermes remains explicitly undiscovered.
- Added `tests/test_codex_model_discovery.py` covering protocol messages, provider identity, model selection, modality evidence, snapshot invalidation, RPC errors, pagination limits, output bounds, and provider dispatch.
- Updated the application discovery fixture to identify its fake OMP provider.
- Commits: `29ffee0` (Codex provider and composite dispatch), `2be6135` (tests), `a58c45b` (application wiring), `3588295` (fixture update).
- **Not yet locally verified.**



## M27.8 — Hermes active model discovery

**Implementation committed; local verification pending — 2026-12-20.**

- Added `HermesModelDiscoveryProvider` using the installed CLI's read-only `hermes config get model --json` command.
- Treats the result strictly as the active configured model/provider, not a provider-wide catalog. Does not invoke the model, inspect credential stores, start a session, or contact the inference endpoint.
- Retains only the `default` model and `provider` identity. API-key, base URL, and all other configuration fields are discarded; stderr is suppressed and diagnostics contain no command output.
- Compatibility means only that the model matches the latest successful active Hermes configuration. Authentication and live request acceptance remain unverified.
- Added tests for active model parsing, command contract, API-key non-retention, snapshot invalidation, malformed configuration, command failure, output limits, and unsupported harness identity.
- Wired Hermes into the lazy application capability-discovery composite alongside Codex and OMP. Application startup remains free of discovery subprocess calls.
- User-provided CLI evidence: active Hermes model is `unsloth/Qwen4-35B-A3B-GGUF`, provider `custom`; Hermes status reports the local endpoint at `localhost:8888`. The endpoint URL and credential are not copied into model metadata.
- **Not yet locally verified.** A successful discovery will establish active-model configuration only; it will not establish a complete Hermes provider catalog.


## M27.8 — Live multi-harness discovery verification — 2026-12-20

- User-reported full-suite verification after Codex, Hermes, and OMP discovery integration: **1,206 passed, 18 skipped, 2 warnings** in **31.46s**.
- User ran live capability discovery on the installed environment and confirmed four targets: two Codex models, the configured Hermes active model, and the OMP catalog model.
- Live discovery diagnostics were empty: `DIAGNOSTICS: ()`.
- Hermes is reported as provider `custom`, model `unsloth/Qwen4-35B-A3B-GGUF`; its context window and capabilities remain unknown rather than inferred.
- This verifies metadata discovery only, not authenticated model execution.

## M28.1 — Typed task analysis and evidence validation

- Added immutable `TaskAnalysis` and `TaskEvidence` contracts plus the pluggable `TaskAnalyzer` protocol.
- Analysis outputs distinguish suggested task types and capabilities from hard requirements. Suggestions do not become routing constraints automatically.
- Added `validate_task_analysis()` to verify cited excerpts against the exact original `TaskRequest` source fields and request offsets.
- Evidence validation establishes source provenance only; it does not claim semantic correctness or approve inferred capabilities.
- Added focused tests for conservative empty analysis, advisory-only suggestions, source validation, offset matching, forged/missing evidence, duplicate suggestions, and confidence bounds.
- Commits: `da822f0` (contracts), `9dc98b1` (initial tests), `ff96edb` (evidence validation), `49da7f3` (validation tests).
- User-reported verification of the initial contract: **17 passed** across task analysis, capability planning, and capability routing.
- Evidence-validation additions are committed; local verification is pending.


## M28.1 — Analyzer invocation, explicit approval, and planning bridge

- Added `analyze_task_request()` to invoke an explicitly configured analyzer and reject outputs whose evidence does not match the original request.
- Added `ExplicitTaskAnalyzer`, a no-model baseline that preserves only user-authored acceptance criteria. It does not guess task type or capability requirements and incurs no inference call.
- Added `ApprovedTaskAnalysis` and `approve_task_analysis()`. Planning inputs are copied only from values explicitly supplied at approval; inferred acceptance criteria and capability suggestions are not auto-promoted.
- Added `build_approved_discovered_execution_plan()`, which accepts only an `ApprovedTaskAnalysis` and continues to enforce the verified capability inventory and routing-profile boundary.
- The approval object is currently an in-memory decision contract, not a durable authenticated approval record. Durable approval, actor authorization, and audit persistence must be integrated before this can authorize real execution preparation.
- Added tests for analyzer invocation, forged evidence rejection, conservative no-model behavior, explicit approval values, and approved planning against verified capabilities.
- Commits: `2d530ba` (approval contract and analyzer invocation), `6dabeba` (approved planning bridge), `7e54ab1` (analysis/approval tests), `d63c7a4` (planning tests), `8e34233` (no-model analyzer), `24e60d6` (no-model analyzer tests).
- User-reported verification before this integration batch: **21 passed** across task analysis, capability planning, and capability routing. New integration tests are committed; local verification is pending.


## M28.3 — Durable task-analysis approval (in progress)

- Added canonical SHA-256 fingerprints for the complete persisted `TaskRequest` and typed `TaskAnalysis`, including evidence provenance.
- `ApprovedTaskAnalysis` now requires both fingerprints and a validated human reviewer identity. The planning approval contract can therefore be checked against the exact request and analysis that were reviewed.
- Added a non-secret event-payload representation for the approved planning values. It records the request/analysis fingerprints and approved routing inputs, while excluding evidence excerpts and reviewer identity from this planning payload; the append-only event envelope supplies the actor identity.
- Added validation that rejects reuse when the request or analysis changes, and updated capability-planning tests to construct approvals through the explicit approval function rather than directly instantiating an unbound approval.
- Added atomic `PostgresTaskRepository.record_task_analysis()` and `approve_task_analysis()` operations. Both lock the task row, check the expected version, increment the task version, and append their event in the same transaction. Approval rechecks the current request fingerprint and the latest persisted proposal fingerprint while holding the task lock.
- Added `OrchestrationService` entry points for both operations. Planning approval appends `task_analysis.approved` without changing task status, creating a worker lease, or emitting execution-authorization events.
- Reserved the `task_analysis.*` event namespace from generic `append_event()` so callers cannot forge proposal or approval events outside the dedicated atomic methods.
- Added transactional-double tests for proposal/approval persistence, status separation, missing/stale proposal rejection, and generic-event forgery prevention.
- **Still in progress:** local focused tests and full-suite verification are pending. After verification, M28.4 will enforce the approved analysis at execution preparation where an analysis requirement is explicitly configured; legacy tasks must not be blocked by default.


## M28.3 — Durable task-analysis approval

- Focused local verification reported by the user: **50 passed** across `test_task_analysis.py`, `test_capability_planning.py`, and `test_authorization_orchestration.py`.
- Durable proposal and approval events are committed atomically with task version increments. The approval remains separate from execution authorization and does not change task status.

## M28.4 — Approved-analysis execution gate

**Implemented and focused-test verified — 2026-12-20.**

- Added an opt-in `require_approved_task_analysis` setting to `OrchestrationService`. It defaults to `False`, preserving existing task behavior; deployments that require reviewed analysis can enable it explicitly.
- Execution preparation can receive the reviewed `TaskAnalysis` and its `ApprovedTaskAnalysis`. The service verifies that both match the current request and that the `ExecutionPlan` carries the same approval fingerprints. Approved planning builders produce fingerprint-bound plans; an ordinary unbound plan cannot be submitted as if it were based on an approval.
- The repository rechecks the matching approval event while holding the task-row lock in the same transaction that creates the attempt and moves the task to READY. It checks the latest task-analysis event, so a newer proposal invalidates an older approval.
- The in-memory transactional test double now models execution-attempt insertion and the conditional task status/version update used by atomic preparation.
- User-reported focused verification: **66 passed** in **1.08s** across `test_task_analysis.py`, `test_capability_planning.py`, `test_authorization_orchestration.py`, `test_capability_routing.py`, and `test_capability_application.py`.
- Full-suite verification after M28.4 remains pending.

## M28.6 — Trusted principal contract and repository-enforced approval provenance (verified)

- Added immutable `AuthenticatedPrincipal` and the `AuthenticatedPrincipalProvider` protocol. The provider is configured on `PostgresTaskRepository`, the persistence boundary that writes approval events; ordinary approval callers cannot supply a principal object.
- Added opt-in `require_authenticated_approvals` enforcement to `PostgresTaskRepository`. The repository resolves the current principal itself and validates its type, reviewer subject, authentication freshness (default 300 seconds; configurable from 1 to 3,600 seconds), expiry, and a 30-second future-clock tolerance before opening the approval transaction.
- Removed the public `authenticated_principal` argument from repository approval. Direct repository calls in authenticated mode therefore use the repository-owned provider or fail closed; a fabricated principal passed as an extra argument is rejected.
- `OrchestrationService(require_authenticated_approvals=True)` now refuses to initialize unless its repository independently advertises authenticated-approval enforcement. It no longer resolves or forwards identity assertions.
- Persists non-secret principal provenance in the append-only `task_analysis.approved` event: issuer, subject, provider identifier, authentication timestamp, expiry, authentication method, and assurance level. The event actor remains bound to the principal subject.
- Added adversarial coverage for direct repository invocation, rejected caller-supplied principal injection, reviewer mismatch, stale/expired assertions, provider exceptions, missing trust-anchor configuration, and successful provenance persistence.
- Legacy behavior remains backward-compatible when repository enforcement is disabled. Deployments must configure the provider and enable enforcement on the repository, then enable the matching service gate.
- **Important trust limitation:** this is a repository-owned configuration boundary, not cryptographic identity verification. The protocol and immutable value object cannot prove that a provider is trustworthy. Production composition must supply a trusted adapter that verifies issuer, audience, signature, expiry, revocation/session state, and assurance claims; untrusted task/request data must never control provider configuration.
- User-reported focused verification after the repository-boundary refactor and import correction: `tests/test_authorization_orchestration.py`, `tests/test_task_analysis.py`, and `tests/test_capability_planning.py` -> **69 passed** in **1.49s**.
- User-reported full-suite verification: `.\\.venv\\Scripts\\python.exe -m pytest -q` -> **1,253 passed, 18 skipped, 2 warnings** in **30.22s**.
- The two warnings are the expected project-registry recovery warnings (corrupt primary recovered from validated backup; missing primary recovered from validated backup). The 18 skips are environment-dependent tests.
- M28.6 implementation, focused tests, and full-suite verification are complete. The trust limitation above remains: production use still requires a trusted provider adapter that performs cryptographic and session/revocation validation; the test provider is not a production identity provider.

## M28.5 — Adversarial execution-boundary verification (verified)

- Extended generic-event forgery coverage to both `task_analysis.proposed` and `task_analysis.approved`; the repository reserves the entire `task_analysis.*` namespace for dedicated operations.
- Added repository-level rejection coverage for a mismatched request fingerprint and malformed SHA-256 fingerprints. Both tests assert that task status/version, attempt records, and event history remain unchanged.
- Added service-level coverage proving an in-memory approval object cannot substitute for a durable approval event, even when the service's opt-in gate is disabled but an approval is explicitly supplied.
- Existing tests also cover changed-analysis fingerprints, newer-proposal invalidation, missing approvals, unbound plans, reserved/non-human reviewer labels, and the separation of planning approval from worker authorization.
- User verification of the expanded focused suite: **70 passed** in **1.07s** across `test_task_analysis.py`, `test_capability_planning.py`, `test_authorization_orchestration.py`, `test_capability_routing.py`, and `test_capability_application.py`.
- **Identity limitation identified during review:** `approved_by` is currently a caller-supplied identity string checked against malformed/reserved actor values. There is no authenticated-principal provider or cryptographic binding in this approval path yet. Do not interpret the stored reviewer string alone as proof of a real authenticated human; trusted identity integration remains a security prerequisite before production use.
- User-reported complete-suite verification: `.\\.venv\\Scripts\\python.exe -m pytest -q` -> **1,245 passed, 18 skipped, 2 warnings** in **32.26s**.
- The two warnings are the expected project-registry recovery warnings: corrupt primary restored from a validated backup, and missing primary restored from a validated backup. The 18 skips remain environment-dependent tests.
- M28.5 focused and complete-suite verification are complete. Planning approval remains distinct from execution authorization; trusted authenticated-principal integration is still required before treating reviewer identity as authenticated in production.


## M28.6 — Verification closeout — 2026-12-20

- The repository now owns authenticated-principal resolution at the approval persistence boundary; the orchestration service cannot inject or substitute the principal.
- This closes the earlier M28.5 identity limitation about caller-supplied reviewer strings at the repository boundary when authenticated approvals are enabled. It does not itself implement an identity provider or cryptographic verification.
- **Next security integration requirement:** provide and configure the production trusted-principal adapter, validating issuer, audience, signature, expiry, revocation/session state, and assurance claims before enabling authenticated approvals in production.


## M28.7 — Authenticated authorization decisions (verified)

- Extended the repository-owned principal resolver so it binds to an expected reviewer subject rather than only the task-analysis approval type.
- When `require_authenticated_approvals=True`, `PostgresTaskRepository.approve_task()`, `reject_task()`, and `revoke_authorization()` now resolve the current principal from the configured trusted provider before opening the state-transition transaction.
- Authorization approval, rejection, and revocation events persist the same bounded, non-secret authenticated-principal provenance already used by durable task-analysis approval: issuer, subject, provider identifier, authentication timestamp, expiry, authentication method, and assurance level.
- A provider failure, invalid principal, stale/expired assertion, future authentication timestamp, or subject mismatch fails closed before task status/version/event mutation.
- Legacy behavior remains unchanged when repository enforcement is disabled. The service still cannot supply a principal object; identity is resolved at the repository boundary.
- Added parameterized success and adversarial subject-mismatch tests for approval, rejection, and revocation, including assertions that mismatches leave task state/version and event history unchanged.
- Commits: `31abc29` and `f8d355c` (repository enforcement), `36c0181`, `63a28c7`, and `5e97f7e` (tests and test-branch correction).
- User-reported focused verification: `tests\\test_authorization_orchestration.py`, `tests\\test_task_analysis.py`, and `tests\\test_capability_planning.py` -> **75 passed** in **1.19s**.
- User-reported full-suite verification: `& .\\.venv\\Scripts\\python.exe -m pytest -q` -> **1,259 passed, 18 skipped, 2 warnings** in **29.84s**.
- The two warnings are the expected project-registry recovery warnings (corrupt primary recovered from validated backup; missing primary recovered from validated backup). The 18 skips are environment-dependent tests.
- M28.7 implementation, focused tests, and full-suite verification are complete.
- **Trust limitation unchanged:** the configured provider remains the trust anchor. This milestone does not implement OIDC/JWT signature, issuer/audience, revocation, or session verification; production composition must provide those checks before enabling authenticated approvals.


## M28.8 — Production OIDC identity adapter (verified — 2026-12-20)

- Added a provider-neutral current-ID-token source contract and mandatory session-validation contract. Token acquisition and session/revocation lookup remain application/provider integrations; neither is inferred from task data.
- Added deployment-owned OIDC trust configuration for exact HTTPS issuer and JWKS endpoints, audience, provider ID, bounded authentication age, clock skew, and JWKS timeout.
- Added an OIDC principal provider using PyJWT with an explicit asymmetric signing-algorithm allowlist, trusted JWKS key selection, signature/issuer/audience/expiry/issued-at validation, required identity claims, multi-audience authorized-party checks, and mandatory session/revocation validation.
- The adapter rejects stale authentication and missing assurance/authentication-method claims. It returns only the existing bounded `AuthenticatedPrincipal`; token material and raw provider exception messages are not exposed in the principal or adapter errors.
- Added focused tests for valid principal mapping, issuer/audience/timestamp/subject/assurance failures, revoked sessions, missing tokens, HTTPS trust configuration, and multi-audience authorized-party mismatch.
- Added `PyJWT[crypto]` as a runtime dependency. No identity provider, token source, JWKS endpoint, or session backend is configured by default; authenticated approvals remain disabled unless a deployment explicitly composes and enables a trusted provider.
- User-reported focused verification: `tests/test_oidc_identity.py` -> **15 passed** in **1.00s**.
- User-reported full-suite verification: **1,274 passed, 18 skipped, 2 warnings** in **30.51s**.
- Two warnings are expected project-registry recovery warnings. M28.8 implementation and verification are complete.
- Provider-specific claim requirements (`jti`, `auth_time`, `amr`, and `acr`) still require compatibility review before selecting a concrete IdP integration.


## M28.9 — OIDC orchestration composition and database operation coverage (verified — 2026-12-20)

- Added `build_oidc_orchestration_runtime()`, a deployment-owned composition boundary that constructs the OIDC principal provider, injects that exact provider into `PostgresTaskRepository`, and enables repository-enforced authenticated approvals.
- The composition passes the configured authentication-age limit to the repository and enables the matching `OrchestrationService` authentication gate. Optional worker/control services and the approved-analysis gate are passed through without weakening identity enforcement.
- The composition does not select an IdP, discover trust settings from task data, or configure a token/session backend. Deployments must still supply the trusted token source, JWKS client/transport, and session/revocation validator.
- Kept the composition module opt-in rather than eagerly importing orchestration services from the identity package, avoiding unnecessary startup coupling.
- Audited every database operation purpose used by task repositories, worker coordination, and task controls. Added the missing explicit allowlist entries for analysis proposal/approval, authorization decisions, atomic attempt preparation, authorized worker claims, and worker inspection/recovery. Arbitrary database operations remain denied.
- Added composition tests and a database-operation allowlist regression test.
- User-reported focused verification: **123 passed** across `test_oidc_identity.py`, `test_oidc_orchestration.py`, `test_orchestration_database_operations.py`, `test_authorization_orchestration.py`, and `test_m275_database_boundaries.py` (**5.35s**).
- User-reported full-suite verification: **1,279 passed, 18 skipped, 2 warnings** in **28.80s**. The two warnings are expected project-registry backup-recovery warnings. M28.9 implementation and verification are complete.
- **Remaining integration work:** bind authenticated principals to project-level access policy and trusted project/checkout context before treating OIDC authentication as complete application authorization. Authentication proves identity; it does not by itself grant access to every project.


## M28.10 — Project authorization and trusted execution context (in progress)

- Added `ProjectAuthorizationResolver` in `core/projects/authorization.py` with deployment-owned `ProjectAccessPolicy` and authenticated-principal provider dependencies.
- Task-supplied project and checkout IDs are treated only as selectors. The resolver loads the logical project and checkout from `ProjectLocationRegistry`, rejects unregistered/mismatched locations, checks current checkout availability and manifest fingerprint, and returns an immutable `ProjectAuthorizationContext` containing the registry-derived snapshot.
- Project access is denied unless the deployment policy returns literal `True`. Authentication-provider failures, policy exceptions, invalid principals, stale/expired assertions, and unknown/unavailable project contexts fail closed.
- Added focused adversarial tests for forged checkout IDs, cross-project location substitution, unknown projects, manifest tampering, policy denial/non-boolean results/exceptions, and authentication freshness/expiry.
- Added an opt-in `project_authorization_resolver` dependency to `OrchestrationService`. When configured, task creation and every service `get_task()` revalidate the persisted request's project/checkout selectors against the registry and deployment policy before returning the task to callers. Service operations that load a task inherit this check.
- Broad unscoped worker claim, ready-task lookup, and unscoped recovery lookup/claim are rejected when project authorization is configured. Task-specific recovery, authorized claims, heartbeats, pause/cancel requests, resume, and authorization decisions perform a service-level project preflight.
- `build_oidc_orchestration_runtime()` now accepts an explicitly constructed project authorization resolver and passes it into the service. It does not invent a membership policy or registry configuration.
- Added service-boundary tests for denied task creation, denied task lookup, invalid resolver contracts, and blocked unscoped worker claims.
- Added the same opt-in resolver to `PostgresTaskRepository`. Task creation and all task-ID/attempt-ID repository entry points perform project/checkout authorization preflight, including reads, events, attempts, task analysis, retry scheduling, execution preparation, approvals, rejection, and authorization revocation.
- Added the resolver to `WorkerCoordinator`. Task-specific claim/recovery/lease lifecycle operations preflight the persisted task request; broad ready-task claims/lookups and bulk expired-lease recovery fail closed when project authorization is enabled.
- Added the resolver to `TaskControlService`. Direct control request, worker poll/acknowledgement, and resume entry points preflight the task before proceeding.
- OIDC composition passes the same resolver into the PostgreSQL repository and service, and rejects supplied worker/control components that were not constructed with that exact resolver.
- Added persistence-boundary tests for denied direct repository reads, worker heartbeat, control requests, broad worker claims, and invalid resolver contracts.
- **Database transaction binding implemented (tests pending):** repository, worker, and control entry points now lock the persisted task row with `SELECT ... FOR UPDATE`, resolve authorization from the persisted request, and continue the operation on the same cursor/connection. This removes the task-row database TOCTOU window for these operations and establishes task-first lock ordering. The trusted registry, checkout filesystem/manifest, principal provider, and access policy remain external state and cannot be atomically committed with PostgreSQL; new-task creation still authorizes the request before insertion. PostgreSQL integration tests for cross-project concurrency, lock ordering, and rejected-operation non-mutation remain mandatory. Do not treat this as complete production project isolation.
- **Verification pending:** run the new persistence-boundary tests, resolver/registry tests, related orchestration/worker/control tests, and the full suite.
- Project membership remains deployment-owned; no concrete IdP or provider-specific project claims are selected.

## M28.10 — Live PostgreSQL authorization-boundary coverage (2026-12-20)

- Added opt-in `tests/test_live_postgres_project_authorization_integration.py`, using the existing credential-backed runtime and a fresh disposable schema per module. Cleanup drops only that generated schema.
- Added a deterministic lock probe: the resolver blocks while the repository operation is in progress, and a second PostgreSQL transaction must fail to acquire the same task row with `FOR UPDATE NOWAIT`. This verifies that authorization executes while the persisted task row remains locked.
- Added a denied-transition integration test that verifies the task remains `ready` at version zero and no task events are written after project authorization rejects the operation.
- User-reported live PostgreSQL execution with `FRANKENSTEIN_POSTGRES_INTEGRATION=1`: the project-authorization and worker integration modules completed with **7 passed**.
- The live authorization tests verified that the task row remains locked during authorization and that a denied transition leaves task state and events unchanged.
- The live worker tests include concurrent recovery claims (exactly one owner) and an expiry-scan/recovery-claim race that preserves the lease, exercising the task -> attempt -> lease lock order.
- User-reported full-suite verification with live PostgreSQL enabled: **1,303 passed, 18 skipped, 2 warnings in 32.48s**; both focused and full-suite commands returned exit code 0.
- Remaining: concurrent cross-project authorization tests and an explicit consistency contract for registry, checkout filesystem/manifest, principal-provider, and policy state external to PostgreSQL.


## Current status and next implementation sequence — 2026-12-20

`ROADMAP.md` is the authoritative product and phase roadmap. This section
records the implementation handoff and clarifies that historical milestone
notes are not necessarily current blockers.

### Verified current baseline

- Active integration branch: `feat/credential-execution-boundary`.
- Latest user-reported full suite with live PostgreSQL enabled:
  **1,305 passed, 18 skipped, 2 expected warnings** in **35.30s**, exit code 0.
- Focused live PostgreSQL project-authorization and worker integration:
  **8 passed in 3.77s**, exit code 0.
- The concurrent project-location registry lock regression passed **10
  consecutive runs** after the Windows lock-flush fix.
- M28.10 task-row transaction binding, denied-transition non-mutation,
  concurrent cross-project isolation, recovery-claim exclusivity, and
  expiry-scan race coverage are implemented and locally verified.
- Phase 4 Context Engine implementation is complete.
- Phase 5 has durable task submission/lookup, planning and routing
  foundations, worker coordination, recovery, authorization, and execution
  preparation foundations. Submission is not yet an automatic
  plan-and-execute workflow.
- Codex, Hermes, and OMP adapters are implemented with the validation
  levels recorded in `ROADMAP.md`. Managed credential delivery remains
  disabled pending a trusted, model-isolated brokered mechanism.

### Remaining work, in dependency order

1. **End-to-end task preparation:** connect task validation and trusted
   context to task analysis, verified capability discovery, role selection,
   planning/routing, and atomic READY preparation.
3. **Independent execution lifecycle:** workers must continue independently
   of the CLI/dashboard process, with restart recovery and bounded shutdown.
   Complete essential task controls, inspection, approvals, cancellation,
   results, and artifact retrieval.
4. **Execution security and validation:** complete representative
   submission-to-result workflows, adapter failure/cancellation/recovery
   tests, and trusted brokered credential delivery before managed secrets
   are enabled for harnesses. Establish quality/reliability/efficiency
   baselines.
5. **Shared platform interfaces:** Environment/Runtime Manager, stable
   Control API, CLI integration, then optional dashboard against the same
   API. Keep dashboard implementation behind the shared service boundary.
6. **Real-world validation:** representative Frankenstein workflows,
   measured against explicit quality, efficiency, reliability, and usability
   baselines, followed by release hardening.

Historical sections above record implementation at earlier points. Their
old test counts and unchecked items are not current status when superseded
by later dated verification entries or the ordered sequence above.

### M28.10 closeout — verified 2026-12-20

- Added and locally verified a concurrent resolver test using two
  registered projects and a barrier-controlled deployment policy.
- Added and locally verified an opt-in live PostgreSQL integration test
  that concurrently transitions an authorized task and attempts a denied
  transition for another project. The authorized task commits; the denied
  task remains READY at version zero with no event rows.
- Added and reviewed the external-state consistency/freshness contract in
  `docs/architecture/PROJECT_REGISTRY_AND_LOCATIONS.md`, covering
  point-in-time guarantees, per-operation principal/registry/policy
  resolution, fail-closed behavior, execution-boundary revalidation, and
  deployment obligations.
- Focused resolver suite: **12 passed**.
- Focused live PostgreSQL project-authorization and worker integration:
  **8 passed in 3.77s**.
- The first full-suite run exposed a Windows cross-process project-registry
  lock-file flush race. After correcting the lock implementation, its
  dedicated regression test passed **10 consecutive runs**.
- Final full suite with live PostgreSQL enabled: **1,305 passed, 18
  skipped, 2 expected registry-recovery warnings in 35.30s**.
- M28.10 implementation and verification are complete. Project
  authorization remains opt-in and depends on deployment-owned trusted
  identity, registry, and access-policy integrations; this is not a
  blanket production-readiness claim.



## M28.12 — End-to-end task preparation CLI (implemented; full-suite covered 2026-12-20)

- Added `core/orchestrator/planning_config.py`, a strict versioned JSON loader for role definitions and per-target routing profiles. It rejects duplicate JSON keys, unknown/missing fields, duplicate roles/targets, malformed types, non-finite metrics, and missing routing measurements.
- Added `config/orchestration-planning.json` as an intentionally empty template. Roles and routing profiles must be populated with reviewed role definitions and measured quality, latency, cost, and locality values; no synthetic benchmark numbers are shipped.
- Added `frank task targets` to invoke lazy verified harness/model discovery and display model identity, context capacity, verified capabilities, and discovery diagnostics without requiring task-database access.
- Extended `frank task submit` to preserve structured intended outcome, explicit requirements, acceptance criteria, and user constraints in `TaskRequest`.
- Added `frank task prepare TASK_ID --approved-by ID` with explicit task type, required-capability, acceptance-criteria, and configuration options. The default analyzer is `ExplicitTaskAnalyzer`; it does not infer task type or capability requirements from raw request text.
- The CLI preflights configured role/route eligibility against verified discovery before mutating task state, then runs the existing versioned analysis -> approval -> atomic queue-preparation coordinator. Approval identity and explicit values are validated before lifecycle mutation.
- Wired registered project/checkout context validation into `TaskPreparationCoordinator` through `ApplicationRuntime`. Project context is resolved before analysis state mutation and revalidated before queue preparation; worker dispatch still rebuilds trusted context independently.
- Added focused tests for configuration validation, CLI parsing/target discovery/preparation/structured submission, and project-context validation across analysis and preparation.
- Added `docs/architecture/TASK_PREPARATION_WORKFLOW.md` with operator setup, example config, CLI usage, explicit measurement requirements, and current limitations.
- **Verification:** the latest user-reported full suite on this branch passed 1,349 tests, with 18 skipped and 2 expected project-registry recovery warnings. This covers the committed CLI preparation implementation. The run was not reported with `FRANKENSTEIN_POSTGRES_INTEGRATION=1`; do not infer live PostgreSQL coverage from it.
- **Known boundary:** the CLI command performs multiple durable versioned steps, not one database transaction. If interrupted after analysis/approval but before queue preparation, automatic CLI resume is not yet implemented. Queue preparation itself remains atomic. This path does not dispatch or authorize execution.


## Latest verification and M28.12 closeout — 2026-12-20

The latest user-reported local full-suite run on
`feat/credential-execution-boundary` completed successfully:

```text
.venv\\Scripts\\python.exe -m pytest -q
1,349 passed, 18 skipped, 2 warnings
```

The two warnings are expected project-registry backup-recovery warnings.
This is the latest normal full-suite result reported by the user; do not
reinterpret it as proof that opt-in live PostgreSQL tests were enabled in
this run. The earlier explicitly enabled PostgreSQL integration evidence is
recorded in the M28.10 closeout above.

### M28.12 — End-to-end task preparation CLI (implemented and full-suite covered)

The M28.12 CLI preparation workflow is now included in the latest reported
passing full suite. It adds strict role/routing configuration, verified
target discovery, structured task submission, and explicit human-approved
task preparation with trusted project/checkout context validation.

The workflow is deliberately bounded:
- `frank task targets` performs lazy verified discovery without task DB access.
- `frank task submit` persists the structured request; it does not dispatch.
- `frank task prepare` runs analysis, approval, and atomic READY preparation.
- The complete multi-step CLI operation is not one database transaction.
  Automatic resume after interruption between durable steps is not yet
  implemented.
- Queue preparation does not itself dispatch work or authorize execution.

### Immediate engineering handoff

The next implementation sequence is:
1. Complete READY-task dispatch and the independent worker lifecycle.
2. Add safe restart/recovery, bounded shutdown, task inspection and controls,
   cancellation, results, and artifact retrieval.
3. Integrate trusted project context, current authorization, context payload,
   selected model/harness, and execution attempt at the actual dispatch
   boundary; keep managed credential delivery disabled until the broker and
   output protections are independently verified.
4. Exercise full submission-to-result flows with live integrations and
   failure/interruption scenarios.
5. Stabilize Environment/Runtime Manager, shared Control API, and CLI
   application-service boundaries; build the optional dashboard later.
6. Run representative representative Frankenstein workflows with
   recorded quality, success, token, latency, compute, cost, retry, recovery,
   and user-effort measurements.

This sequence supersedes historical unchecked items where later dated
implementation and verification evidence has closed them. Historical
milestone notes remain as an audit trail; use the current status and roadmap
sequence rather than treating old test counts as current.


## M28.13 — Default approved-task execution request construction (implemented; verification pending)

- Added `TaskExecutionRequestFactory` as the default bridge from persisted task/attempt state and trusted Context Engine output to `HarnessExecutionRequest`.
- The factory requires a durable task-analysis proposal and explicit approval, verifies both against the current task-request fingerprint, and carries the approved task type, capabilities, and acceptance criteria into the harness prompt.
- Includes task intent, intended outcome, explicit requirements, user constraints, and prepared context items. It preserves context items as structured request context as well as rendering them into the prompt consumed by the current adapters.
- Project-scoped requests are pinned to the checkout identity returned by the verified Context Engine result; the working directory is resolved again through the trusted project-location registry.
- Updated worker context/request factory invocation to pass the same persisted event set. Context preparation now receives approved criteria/capabilities, and recovery rebuilds context using that evidence.
- `ApplicationRuntime.create_harness_worker()` and `create_worker_service()` now default to this factory when no custom request factory is supplied. Custom factories remain compatible.
- Added focused tests for approved prompt construction, context inclusion, checkout pinning, stale/missing approval rejection, event handoff, and legacy two-argument custom factories.
- **Verification:** user-reported focused suite passed (45 tests) and full suite passed (1,357 passed, 18 skipped, 2 expected registry-recovery warnings; 2026-12-20).
- **Remaining host gap:** installed process-manager integration and configured real-harness execution validation. Managed credential delivery remains disabled.


## M28.14 — Foreground worker host and CLI lifecycle (implemented; user-verified)

- Added `WorkerHost`, which owns signal integration and runs `WorkerService.run_forever()` on a dedicated supervisor thread while the application runtime remains alive.
- SIGINT/SIGTERM handlers only set a stop event; the main thread performs the worker shutdown barrier, avoiding lock acquisition in signal-handler context. Previous signal handlers are restored on exit.
- The host reports readiness and terminal snapshots, waits for the supervisor thread to exit, and returns a non-zero result for failed or non-drained worker states.
- Added `frank worker run --worker-id <stable-id>` with configurable polling, concurrency, recovery batch, failure budget, and backoff settings.
- Worker service construction now validates the authorization/execution composition before starting its required services.
- At M28.14, the CLI intentionally failed closed because no trusted task evaluator was composed. M28.15 below supplies explicit deployment policy composition; no allow-all fallback was introduced.
- Added host lifecycle/signal/readiness failure tests and CLI parsing/dispatch tests.
- **Verification:** user-reported focused suite passed (50 tests) and full suite passed (1,364 passed, 18 skipped, 2 expected registry-recovery warnings; 2026-12-20).
- **Remaining host work:** installed Windows service/process-manager integration, operational bounded-drain policy, externally observable worker health/status, and configured end-to-end execution validation.


## M28.15 — Deployment-owned task authorization policy (implemented; verification pending)

- Added `JsonTaskAuthorizationPolicy`, a strict local JSON evaluator implementing the existing `AuthorizationPolicyEvaluator` contract.
- Policy schema requires a policy ID, exact worker identity binding (`worker_id`, deployment identity label, role), and explicit arrays for satisfied, approval-required, and denied opaque requirement identifiers. Tasks with no authorization requirements are UNKNOWN and cannot dispatch.
- Unclassified requirements produce UNKNOWN; missing, malformed, duplicate-key, oversized, symlinked, worker-ID-mismatched, or conflicting policy configuration blocks worker startup.
- The worker CLI accepts `--authorization-policy PATH`, defaults to `config/task-authorization-policy.json`, and requires the file's worker ID to match `--worker-id`. The active deployment policy is gitignored; a non-active example is provided.
- Task submission now accepts repeatable `--authorization-requirement` identifiers, so policy decisions are not limited to empty requirement sets.
- The policy context binds evaluation fingerprints to the deployment worker identity and policy ID. Existing dispatch-time re-evaluation, durable approval verification, and recovery authorization checks remain authoritative.
- **Trust limitation:** configured identity is a local deployment binding, not cryptographic OS/user authentication. Protect policy files and parent directories with restrictive filesystem ACLs; external identity attestation remains outstanding.
- Approval-required policy outcomes require separate durable `authorization.approved` evidence. The task-analysis approval workflow does not satisfy this distinct authorization requirement. Task-scoped operator controls are implemented in M28.16.
- Added policy evaluator and CLI fail-closed tests plus a non-active example policy.
- **Verification:** user-reported focused policy/CLI/worker authorization suite passed (58 passed, 1 skipped); full suite passed (1,376 passed, 19 skipped, 2 expected registry-recovery warnings; 2026-12-20).


## M28.16 — Durable authorization operator CLI (implemented; local verification pending)

- Reused the existing atomic repository/service operations for execution authorization approval, rejection, and revocation; no parallel persistence or authorization state machine was introduced.
- Added OrchestrationService.list_task_events() as an authorized, bounded event-history boundary over the repository's append-only list_events() operation.
- Added frank task events TASK_ID [--after-sequence N] [--limit N] for inspecting lifecycle and authorization evidence.
- Added task-scoped commands:
  - frank task authorize approve TASK_ID --approved-by ID [--reason TEXT]
  - frank task authorize reject TASK_ID --rejected-by ID --reason TEXT
  - frank task authorize revoke TASK_ID --revoked-by ID --reason TEXT
- Approval and rejection require a durable authorization.approval_requested event. The CLI derives the exact task requirements, policy reference, and policy-context fingerprint from that event; it does not accept caller-supplied fingerprints or requirement lists.
- The CLI rejects missing/malformed pending evidence and repeat decisions. Repository version checks, atomic transactions, authenticated-principal enforcement when configured, sensitive-data validation, and dispatch/recovery revalidation remain authoritative.
- Revocation appends durable evidence and invalidates prior approval. It does not forcibly terminate an already-running external harness; active execution shutdown/cancellation remains a separate worker-control concern.
- Task-plan approval (task prepare --approved-by) remains distinct from execution authorization approval (task authorize approve). Neither command dispatches a harness.
- Added CLI parser/dispatch tests for approval evidence derivation, missing-request fail-closed behavior, rejection/revocation commands, and task authorization controls.
- Verification pending: pull the branch, run focused CLI/authorization orchestration tests, then the full suite. No local test execution is available through the GitHub repository integration.

## M28.17 — Worker dispatch authorization integration (implemented; local verification pending)

- Added deterministic integration coverage that composes the real ApplicationRuntime worker, WorkerService supervision cycle, trusted HarnessWorker dispatch path, PostgresTaskRepository/WorkerCoordinator transaction code against the transactional in-memory database test double, and HarnessExecutionCoordinator with a deterministic in-process adapter.
- The satisfied-policy test verifies deployment worker identity and policy reference, atomic task claim/lease, durable worker.task_claimed evidence, persisted dispatch intent, adapter handoff, native execution identity persistence, and RUNNING attempt state.
- The approval-required test verifies that the first worker cycle records a durable approval request but creates no lease and performs no adapter handoff; an explicit durable authorization approval still creates no lease/dispatch by itself; only the next worker cycle re-evaluates policy, validates the approval evidence, claims the task, and hands it to the adapter.
- These are deterministic execution-boundary integration tests, not claims of live Codex/Hermes/OMP dispatch. Real installed-harness validation and live PostgreSQL race/lease verification remain deployment validation steps; managed credential delivery remains disabled.
- Existing tests continue to cover denial/unknown outcomes, stale or revoked approvals, policy-context changes, retries, duplicate-dispatch prevention, recovery reauthorization, and concurrent claim conflicts.
- **Verification passed (Windows, 2026-12-20):** focused authorization/worker/recovery/dispatch/policy suite: 110 passed, 1 skipped in 5.53s. Full suite: 1,382 passed, 19 skipped, 2 expected project-registry recovery warnings in 32.24s.

## M28.18 — Live PostgreSQL authorization dispatch integration (implemented; opt-in verification pending)

- Extended the opt-in live PostgreSQL worker integration suite to exercise the real ApplicationRuntime, WorkerService, trusted HarnessWorker, PostgresTaskRepository, WorkerCoordinator, and HarnessExecutionCoordinator against a disposable PostgreSQL schema.
- Added satisfied-policy dispatch and durable approval-gate scenarios using a deterministic adapter. The tests verify persisted task/attempt transitions, durable authorization evidence, worker lease ownership, and adapter handoff.
- Added live PostgreSQL denial, approval revocation, and policy-context-change scenarios. Each must block adapter handoff and leave no worker lease; revocation and policy changes force a fresh approval request.
- All live database operations retain the configured credential resolver and connection factory. Tests use randomly generated schemas and clean up only those schemas; the configured application schema is not modified.
- Documented the explicit PowerShell command for running both live PostgreSQL integration modules and the separate installed Hermes/OMP process-adapter smoke test.
- The installed Hermes/OMP smoke script still uses an in-memory attempt repository and does not validate PostgreSQL authorization or the full WorkerService path. The new live PostgreSQL tests use a deterministic adapter and do not launch a model. These two checks are complementary, not interchangeable.
- **Verification pending:** user must run the opt-in live PostgreSQL suite against their configured local database and the installed Hermes/OMP process smoke test. No local PostgreSQL or installed harness was accessible through GitHub.


## M32.1 — Environment Manager contract regression baseline (implementation added; verification pending, 2026-12-24)

Added `tests/test_environment_manager.py` with focused contracts for dependency validation, integration dependency deduplication, deterministic service registry ordering, healthy service reuse, managed-service startup, user-owned service protection, persistent-service shutdown protection, missing adapters, and adapter identity validation. This establishes an initial regression boundary around existing Environment Manager primitives; it does not establish full lifecycle, installation, recovery, or CLI completion. Tests remain unrun pending the consolidated regression pass.


## M32.2 — Aggregated managed-service diagnostics (implementation added; verification pending, 2026-12-24)

Added deterministic per-service health aggregation. Missing adapters report unknown; adapter health-check exceptions report failed without forwarding arbitrary exception text. The CLI doctor now uses this aggregate, continues across independent services, and exits non-zero when any service is unknown or unhealthy. Regression coverage was added but not run pending the consolidated regression pass.


## M32.3 — Headless Environment Manager application boundary (implementation added; verification pending, 2026-12-24)

Added typed read-only environment snapshots and ApplicationRuntime headless service inspection/start/stop operations. Service lifecycle results are checked against separately observed state, and successful adapter results must report the expected installed/ready/stopped state. Regression tests were added but remain unrun pending the consolidated regression pass.


## M32.4 — Standalone Environment Manager CLI (implementation added; verification pending, 2026-12-24)

Added standalone CLI operations for environment inspection, dry-run integration installation planning, and explicit dependency installation with offline/wheelhouse options. Inspection delegates to ApplicationRuntime, planning makes no changes, and failed installations produce a non-zero exit code. Regression tests were added but not run pending the consolidated regression pass.


## M32.5 — Shared application-service ownership and diagnostic hardening (implementation added; verification pending, 2026-12-24)

CLI environment and service operations now delegate through ApplicationRuntime when composed. The typed environment snapshot is exported publicly, and integration runtime inspection failures are sanitized to exception types. Regression tests were added but remain unrun pending the consolidated regression pass.


## M32.6 — Bounded non-destructive service recovery (implementation added; verification pending, 2026-12-24)

Added an explicit bounded retry path for transient service startup failures, exposed through ApplicationRuntime and the CLI. Recovery never kills or stops a running process and refuses user-owned services. Tests were added but remain unrun pending the consolidated regression pass.


## M33.1 — Shared Control API contracts and in-process dispatcher (implementation added; verification pending, 2026-12-24)

Added shared command/result/error/event/operation contracts and a transport-neutral in-process dispatcher backed by ApplicationRuntime. Read-only environment/service operations are exposed; service mutations and integration installation require an injected authorization callback and fail closed otherwise. Payload validation and safe error normalization are included. Tests added but unrun pending the consolidated regression pass.


**M33.1 hardening — command outcome and data minimization (implementation added; verification pending, 2026-12-24):** Control command results now preserve failed operation status, serialize immutable typed snapshots, and redact local paths/raw diagnostics. Additional regression coverage was added; tests remain unrun pending the consolidated pass.


## M33.2 — Durable Control operation and event lifecycle (implementation added; verification pending, 2026-12-24)

Added migration 013 and a PostgreSQL Control store for durable operation snapshots and ordered events. Operation transitions and their events are transactional, version-checked, and constrained to a defined lifecycle; running operations support versioned progress updates and replay is sequence-paginated. Tests added but unrun pending consolidated verification.


**M33.2 follow-on — authorized reconnect reads (implementation added; verification pending, 2026-12-24):** Added optional durable-store composition to ControlApi and authorized operation snapshot/event replay commands. Reconnect reads use bounded exclusive sequence pagination and fail closed when storage or authorization is absent. Tests added but unrun.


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

Added `ControlOperationResolverRegistry` to dispatch interrupted-operation reconciliation only to a resolver registered for the exact operation type. Unknown operation types have no fallback; duplicate registrations and invalid resolver outputs are rejected. Exported the registry and added focused contract tests. The safe selector dependency identified in this milestone was resolved in M33.7: migration 014 persists allowlisted service/integration selectors, with concrete managed-service and inspectable-integration resolvers composed explicitly through the Environment Manager. Unobservable external integrations remain unresolved. Tests remain unrun pending the consolidated regression pass.


## M33.7 — Safe operation request context and managed-service reconciliation (implementation added; verification pending, 2026-12-24)

Migration 014 adds an immutable JSON request context to durable Control operations. Tracked dispatch stores only allowlisted service identifiers or integration selectors; it excludes wheelhouse paths, credentials, arbitrary command payloads, and install flags. Added `ManagedServiceOutcomeResolver` for start/recover (fresh ready+healthy health check) and stop (fresh stopped/not-installed inspection). Known non-target states resolve as failed; transitional, unknown, unavailable, or mismatched observations remain unresolved. The resolver is read-only and never replays or retries lifecycle actions. Tests were added for persistence, safe selector extraction, migration ordering, and authoritative service outcomes; they remain unrun. Integration installation now has a resolver for integrations with authoritative installed-state inspection; external tools without that contract remain unresolved.


**M33.7 follow-on — integration installation outcome resolver (implementation added; verification pending, 2026-12-24):** Added `ManagedIntegrationInstallOutcomeResolver` to inspect every selected integration after an interrupted install. It records success only when all report installed, failure when any reports not installed, and keeps the operation running when a status is unknown, inspection fails, or identity mismatches. Default-install selection is derived from the Environment Manager registry. Evidence is a digest of the exact observed selector/status set; no installation command is rerun. External tools without an authoritative installed-state check remain unresolved. Tests added; not run.

**M33.7 composition follow-on (implementation added; verification pending):** Added a single explicit Environment Manager resolver-registry builder for `services.start/stop/recover` and `integrations.install`. Application composition remains responsible for constructing the reconciler with the same durable store and injecting it into ControlApi. Added composition coverage; tests remain unrun.

## M33.8 — Reconnect and single-flight operation recovery (implementation added; verification pending, 2026-12-24)

Added authorized `operations.reconnect` to return an operation snapshot plus a bounded event page after the client's exclusive cursor, including the next cursor and pagination hint. Added a per-operation non-blocking PostgreSQL session advisory lock shared by tracked dispatch and recovery. The lock spans the original application handler or the full inspect-and-commit reconciliation path, preventing a recovery worker from resolving a command that is still active and preventing concurrent duplicate dispatch. It holds no database transaction open during external work; process/connection loss releases the lock while leaving the durable running operation available for explicit recovery. The optimistic version check remains the final write guard; lock contention is reported as a conflict, and inconclusive resolution leaves the operation running. Added reconnect, lock lifecycle, and concurrent reconciliation tests. Not run pending consolidated verification.


## M33.9 — Crash-window closure and reconnect pagination (implementation added; verification pending, 2026-12-24)

Tracked dispatch now atomically persists the running operation snapshot and both queued/running events in one transaction before any external side effect. This eliminates the stranded-queued crash window. Added a crash-window acceptance test that simulates terminal-write loss after a single side effect, then recovers the running operation from authoritative evidence without repeating the command. Reconnect pagination now uses a one-event lookahead for exact `has_more` semantics, with coverage for continuation and final pages. Fixed a missing resolver-test import. No tests run.


## M33.10 — Snapshot-consistent reconnect and pre-side-effect persistence guard (implementation added; verification pending, 2026-12-24)

Added one-transaction, read-only repeatable-read reconnect snapshots so operation state and replay events come from the same database view. The one-event pagination lookahead is read inside that same snapshot. Added coverage for the store reconnect query and for ensuring an external side effect never begins when the durable running record cannot be committed. Tests not run.


## M33.11 — Advisory-lock transaction boundary hardening (implementation added; verification pending, 2026-12-24)

Fixed the session advisory-lock context to explicitly commit the acquisition SELECT before yielding to external execution or inspection, and commit the unlock SELECT after release. The lock remains session-scoped while the database transaction is not held open during external work. Added normal and exceptional cleanup coverage. Tests not run.


## M33.12 — Live PostgreSQL recovery acceptance coverage (implementation added; verification pending, 2026-12-24)

Added opt-in live PostgreSQL acceptance coverage for atomic running-state creation, consistent reconnect reads, rollback of both the operation and first event when the second event insert fails, and cross-session advisory-lock contention/isolation/release. The tests use a disposable schema and the existing Windows local database bootstrap. Not run; reserved for consolidated verification.


## M33.13 — Control store credential-boundary integration (implementation added; verification pending, 2026-12-24)

Added all nine exact database connection purposes used by `PostgresControlStore` to the local runtime allowlist and each of the four credential-policy layers. Scope remains the established local Frankenstein system requester/project/task/harness and PostgreSQL profile. Added tests that verify every Control store purpose is allowed by the runtime and all credential-policy layers. This closes a real integration blocker found by source review; tests not run.


## M33.14 — Reconnect cursor integrity (implementation added; verification pending, 2026-12-24)

Added an in-transaction latest-sequence check to reconnect. Future cursors are rejected, preventing a client from advancing beyond the event stream and missing subsequently appended events. Added unit and opt-in live PostgreSQL coverage. Tests not run.


### M33.15 — Operation creation and lock-key invariants (implementation added; verification pending)

New durable operations must begin at version 1; the atomic running snapshot is version 2. Advisory lock identity includes the schema and operation ID, preventing cross-schema lock collisions. Added regression coverage; tests not run.


## M33.16 — PostgreSQL crash-release and lifecycle atomicity acceptance (implementation added; verification pending, 2026-12-24)

Enforced the initial-version invariant on atomic running creation. Added opt-in live PostgreSQL acceptance cases for session-lock release on connection close and transaction rollback when terminal event persistence fails, followed by successful completion with a fresh event ID. No tests run.


## M33.17 — Strict event replay lookup and cursor semantics (implementation added; verification pending, 2026-12-24)

Standalone event replay now distinguishes unknown operations from empty pages and rejects future cursors. Operation existence, latest event sequence, and event page are read from one repeatable-read snapshot. Added unit and opt-in live PostgreSQL coverage. Tests not run.


## M33.18 — Lifecycle event provenance enforcement (implementation added; verification pending, 2026-12-24)

Generic event append can no longer write reserved operation lifecycle event types. Only atomic operation creation and state-transition methods can create queued/running/progress/terminal events. Added unit and opt-in live PostgreSQL coverage for attempts to forge each lifecycle event. Tests not run.


## M33.19 — Advisory-lock cleanup exception preservation (implementation added; verification pending, 2026-12-24)

The lock context now preserves the original handler/resolver exception if unlock or unlock-commit fails; connection closure then releases the PostgreSQL session lock. Cleanup failures on normal exit remain surfaced. Added regression coverage for simultaneous handler and unlock failure. Tests not run.


## M33.20 — Exact-boundary reconnect pagination regression (implementation added; verification pending, 2026-12-24)

Added an API regression case where the final reconnect page is exactly full but has no lookahead event. `has_more` must be false; this complements multi-page and partial-final-page coverage. Tests not run.


## M33.21 — Event replay API not-found contract (implementation added; verification pending, 2026-12-24)

Added Control API coverage that unknown operation IDs requested via `operations.events` return `not_found`, preserving the distinction between absent operations and valid empty pages. Tests not run.


## M33.22 — Empty tracked integration target rejection (implementation added; verification pending, 2026-12-24)

Tracked integration installation now rejects an explicitly empty selector list before durable operation creation. Omitted selectors still select default integrations. Added regression coverage that the no-op request creates no operation. Tests not run.


## M33.23 — Stable default integration target snapshots (implementation added; verification pending, 2026-12-24)

Default integration selectors are now resolved from the Environment Manager catalog before tracked dispatch and persisted as an exact identifier list. Recovery therefore inspects the original target set even if the registry's defaults later change. Explicit empty lists are rejected. Added API and resolver regression coverage. Tests not run.


## M33.24 — Authorization before tracked selector resolution (implementation added; verification pending, 2026-12-24)

Tracked dispatch now authorizes before constructing the durable request context, including inspecting default integration targets. Added a regression test that proves unauthorized requests do not inspect the registry. Tests not run.


## M33.25 — Strict JSON payload normalization (implementation added; verification pending, 2026-12-24)

Rejected non-string JSON object keys and timezone-naive datetimes at the Control store boundary. Aware datetimes are normalized to UTC, preventing host-local timezone assumptions in persisted audit payloads. Added regression tests; not run.


## M33.26 — Control contract timestamp and progress validation (implementation added; verification pending, 2026-12-24)

Hardened Control contract timestamps to require a real UTC offset and rejected non-finite operation progress values. Added regression tests; not run.


## M33.27 — Immutable reconciliation evidence snapshots (implementation added; verification pending, 2026-12-24)

Reconciliation result evidence now uses recursive Control JSON validation and immutable nested snapshots; invalid mapping keys and invalid observation timezone offsets are rejected. Added tests; not run.


## M33.28 — Store-level finite progress enforcement (implementation added; verification pending, 2026-12-24)

Aligned transition-time progress validation with the ControlOperation contract: NaN and infinities are rejected before database access. Added regression tests; not run.


## M33.29 — Operation snapshot timestamp predicate alignment (implementation added; verification pending, 2026-12-24)

Source review found that `ControlOperation.submitted_at` still checked only for a non-null `tzinfo`, while the other Control timestamp contracts required a non-null `utcoffset()`. This contradicted both the shared validation helper and the existing regression case. Updated the operation contract to use `_is_aware_datetime`, aligning command, result, event, and operation timestamp validation. Tests remain unrun pending consolidated verification.


## M33.30 — Control operation result/state invariant (implementation added; verification pending, 2026-12-24)

Aligned the immutable operation contract with durable lifecycle semantics: non-empty result data is valid only for succeeded operations. Queued, running, failed, and cancelled snapshots now reject contradictory result payloads, while empty result mappings remain valid for those states. Added regression cases; tests remain unrun pending consolidated verification.


## M33.31 — Store boundary result-state validation (implementation added; verification pending, 2026-12-24)

Aligned PostgreSQL transition validation with the immutable operation contract: only succeeded operations may carry non-empty result data. Failed transitions with result payloads are rejected before database access, with regression coverage for the no-write boundary. Tests remain unrun pending consolidated verification.


## M33.32 — Pre-connection result JSON validation (implementation added; verification pending, 2026-12-24)

Transition result mappings are now normalized and serialized before the PostgreSQL connection is opened. Invalid JSON object keys and NaN/infinite values fail at the API boundary rather than during a transaction. Added regression coverage; tests remain unrun pending consolidated verification.

## M33.33 — Returned event payload normalization (implementation added; verification pending, 2026-12-24)

Fixed a store-boundary mismatch where append_event normalized aware datetimes for PostgreSQL but constructed its returned ControlEvent from the original payload. The store now normalizes once and uses that exact snapshot for serialization and return, preserving UTC-normalized values across nested payloads. Added regression coverage asserting the returned immutable event matches persisted JSON. Tests remain unrun pending the consolidated verification pass.

## M33.34 — Database-enforced operation result invariant (implementation added; verification pending, 2026-12-24)

Added migration 015 with a PostgreSQL CHECK constraint that enforces object-shaped result JSON and prevents queued, running, failed, or cancelled operations from storing non-empty success-result data. Updated migration discovery coverage and added a focused assertion for the constraint. Tests remain unrun pending the consolidated verification pass.

## M33.35 — Generic filesystem path redaction (implementation added; verification pending, 2026-12-24)

Changed Control API serialization so any pathlib Path value is emitted as [redacted], including nested paths and fields outside the explicit sensitive-name list. Previously unknown path-bearing fields were converted to their full local filesystem strings. Added regression coverage. Tests remain unrun pending consolidated verification.

## M33.36 — Pre-connection request-context serialization (implementation added; verification pending, 2026-12-24)

Moved request_context normalization and JSON serialization out of both operation-creation transactions and before database connection acquisition. Added parameterized regression coverage for queued and atomic-running creation, using an oversized integer that cannot be serialized by Python's JSON encoder and asserting zero connection attempts. Tests remain unrun pending consolidated verification.

## M33.37 — Successful-operation completion invariant (implementation added; verification pending, 2026-12-24)

Aligned the immutable ControlOperation contract and durable schema: succeeded snapshots must report exactly 100 percent progress. Migration 016 enforces non-NULL progress equal to 100 for succeeded rows. Added coverage for absent, partial, and complete progress plus migration SQL. Tests remain unrun pending consolidated verification.

## M33.38 — Cross-platform pure-path redaction (implementation added; verification pending, 2026-12-24)

Expanded Control API path redaction from pathlib.Path to pathlib.PurePath, covering concrete paths plus PurePosixPath and PureWindowsPath values regardless of host OS. Added regression coverage for all three forms. Tests remain unrun pending consolidated verification.

## M33.39 — Overflow-safe progress validation (implementation added; verification pending, 2026-12-24)

Fixed an overflow edge case in progress validation: `math.isfinite` raises OverflowError for sufficiently large Python integers, despite integers being finite. Range validation now rejects out-of-range values first, and finiteness is checked only for floats. Added oversized-integer cases to the ControlOperation and store regression suites. Tests remain unrun pending consolidated verification.

## M33.40 — Immutable event append input snapshot (implementation added; verification pending, 2026-12-24)

Closed a validation-to-use race in `append_event`: the store previously validated a normalized copy but passed the caller's original mutable mapping into the transaction. It now passes the detached normalized snapshot through persistence and return. Added a regression test that mutates the source mapping at connection acquisition and checks the persisted event remains identical to the prevalidated snapshot. Tests remain unrun pending consolidated verification.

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


## Control Plane scope decision — 2026-12-24

HTTP transport and the optional dashboard are deferred by explicit scope decision. Current work remains focused on the transport-neutral Control API, production authenticated-principal/policy composition, and CLI operator workflows. No HTTP server, network listener, dashboard, or browser-specific dependency is required for the current milestone. Verification remains reserved for the consolidated pass.


### M33.51 — recursive sensitive-result redaction (implemented; unverified)

- Reused the authorization layer's canonical sensitive-key denylist for Control API result serialization.
- Redacts nested mappings and arrays, normalizing case and hyphen/underscore spelling.
- Preserves null values and safe fields while replacing non-null sensitive values with `[redacted]`.
- Added regression coverage for nested credentials, authorization headers, mixed key spelling, arrays, and safe-field preservation.
- No tests run; verification remains reserved for the consolidated pass.
- HTTP transport and dashboard are explicitly deferred. CLI integration and trusted production identity/policy composition remain active milestone work.


### M33.52 — centralized namespaced sensitive-field detection (implemented; unverified)

- Centralized sensitive field-name detection in `core/policies/authorization.py`.
- Authorization input validation and Control API result redaction share the same detector.
- Detects namespaced credential components across dotted, hyphenated, and underscored names, including API keys, passwords, tokens, client/private secrets, connection strings, and authorization values.
- Added tests for both rejection and output redaction while preserving ordinary service metadata.
- Tests not run; consolidated verification remains pending.


### M33.53 — scope-consistent CLI-first architecture (implemented; unverified)

- Reconciled architecture purpose, logical diagram, principles, and security wording with the explicit CLI-first scope decision.
- HTTP transport and dashboard remain deferred and are not current acceptance criteria.
- Future interfaces must reuse the transport-neutral Control API.
- No tests run; consolidated verification remains pending.


### M33.54 — common session-token and process-environment aliases (implemented; unverified)

- Extended namespaced detection to session, identity, bearer, and JWT tokens.
- Added process-environment aliases.
- Kept token-count metrics and environment status fields visible.
- Added regression coverage. No tests run.


## M33.55 — Explicit Control policy and principal freshness (implementation added; verification pending, 2026-12-24)

- Added ControlCommandPolicy, an explicit allowlist binding command names to trusted principal issuers and provider IDs, with optional exact subject restrictions. No command category or mutation is implicitly enabled.
- AuthenticatedControlAuthorizer now enforces a configurable maximum authentication age (five minutes by default), rejecting stale assertions as well as future and expired identities.
- This is policy composition, not an OS authentication implementation. Production composition must still supply a genuinely trusted principal provider and explicitly choose permitted commands; no username/environment-derived identity shortcut was introduced.
- Added regressions for command allowlisting, issuer/provider/subject mismatch, stale identity, and invalid freshness settings.
- Tests remain unrun pending the consolidated verification pass.


## M33.56 — Windows process-token identity adapter (implementation added; verification pending, 2026-12-24)

- Added an isolated Windows identity adapter that reads the current process access token's TokenUser SID through Win32 APIs and mints a short-lived authenticated-principal assertion (60 seconds by default; maximum five minutes).
- Native token handles and allocated SID strings are released on all paths. Invalid or unavailable token data fails closed.
- The provider identifies the Windows process security principal; it is not interactive re-authentication and does not itself authorize any command. It must be combined with the explicit ControlCommandPolicy.
- Added injected-resolver tests for principal provenance, lifetime bounds, and invalid SID rejection. Windows-native API execution and consolidated suite verification remain pending.


## M33.57 — CLI durable Control operation workflows (implementation added; verification pending, 2026-12-24)

- Added the standalone CLI command family: operations list/get/events/reconnect/cancel/reconcile.
- Every action dispatches through ControlApi with a Windows process-token principal, explicit issuer/provider policy, PostgreSQL Control store, and authoritative Environment Manager resolver registry.
- State-changing cancellation and reconciliation require --confirm; the policy allowlist includes those commands only for the confirmed invocation. Existing domain boundaries remain authoritative: cancellation only cancels queued operations, and recovery resolves from evidence without redispatch.
- Added parser tests for all operations and for mandatory confirmation. Tests remain unrun; Windows-native identity and complete suite verification are reserved for the consolidated pass.


### M33.57 follow-up — CLI composition and native API review

- Added dispatch-level CLI tests proving reconnect commands are passed through ControlApi with the Windows process-token subject bound as actor, and confirmed cancellation is authorized through the explicit allowlist.
- Source review corrected Win32 API ownership: OpenProcessToken and GetTokenInformation are bound from Advapi32; GetCurrentProcess, CloseHandle, and LocalFree from Kernel32; SID string conversion from Advapi32.
- No tests or Windows-native execution have been run. Verification remains reserved for the consolidated pass.


### M33.56 follow-up — native Win32 boundary regression

- Added a mocked native API test for the TokenUser resolver. It verifies that OpenProcessToken/GetTokenInformation are resolved from Advapi32 and that CloseHandle/LocalFree are called after successful SID extraction.
- The test is platform-independent; actual Windows API execution remains unverified until the consolidated Windows pass.

- CLI hardening: interactive help now advertises Control operations, and native process-token acquisition errors are converted to a concise denial message at the CLI boundary.

- Additional identity coverage: non-Windows calls fail closed, and the process token handle is verified to close when TokenUser retrieval fails.

- Additional CLI tests cover missing PostgreSQL configuration and process-token acquisition failure; both fail closed before operation dispatch.

## M33.58 — Strict Windows SID validation (implementation added; verification pending, 2026-12-24)

- Replaced prefix-only SID checks with canonical component parsing at both native extraction and provider assertion boundaries.
- Enforces revision 1, numeric identifier authority within 48 bits, subauthorities within 32 bits, at most 15 subauthorities, ASCII decimal components, no leading-zero aliases, and bounded total length.
- Added regressions for authority overflow, subauthority overflow, leading-zero components, excessive subauthority count, and malformed values.
- Tests remain unrun pending consolidated verification.

## M33.59 — Immutable Control command policy (implementation added; verification pending, 2026-12-24)

- Converted ControlCommandPolicy into a frozen, slotted dataclass with explicit constructor validation.
- Command, issuer, provider, and optional subject collections are copied into immutable frozensets at construction.
- Added regressions proving post-construction caller mutations do not expand permissions and policy attributes cannot be reassigned.
- Tests remain unrun pending the consolidated verification pass.

## M33.60 — Control CLI operator guide (documentation complete, 2026-12-24)

- Added `docs/CONTROL_CLI_OPERATIONS.md` as the operator reference for the new durable Control commands.
- Covers Windows/PostgreSQL prerequisites, list/get/events/reconnect/cancel/reconcile syntax, exclusive event cursors, queued-only cancellation, evidence-only reconciliation, supported resolver types, process-token identity and freshness, immutable command allowlists, and output redaction.
- Explicitly records HTTP transport and dashboard as deferred and requires future interfaces to reuse the shared Control API.
- README now links the operator guide. No tests run.

## M33.61 — Fail-closed native identity cleanup (implementation added; verification pending, 2026-12-24)

- Native Windows SID resolution now fails closed if LocalFree cannot release the converted SID string or CloseHandle cannot close the process-token handle.
- On earlier native failures, the process-token handle is still closed while preserving the original exception.
- Added mocked tests for LocalFree failure, CloseHandle failure, and cleanup invocation counts.
- Tests remain unrun pending the consolidated verification pass.

## M33.62 — Validate process-token handle acquisition (implementation added; verification pending, 2026-12-24)

- Windows identity resolution now requires OpenProcessToken to succeed and return a non-null handle before any TokenUser query.
- Added a mocked regression proving a success-with-null-handle response is rejected before subsequent native calls.
- Tests remain unrun pending the consolidated verification pass.


## M33.63 — Accurate Control CLI action help (documentation/code complete, 2026-12-24)

- CLI help now describes cancellation as queued-only and reconciliation as evidence-based resolution of a running operation, avoiding the previous shared help text that blurred their distinct lifecycle boundaries.
- Updated the operator guide accordingly. Verification pending.


## M33.64 — Close partially returned process-token handles (implementation added; verification pending, 2026-12-24)

- Hardened the Windows identity adapter for the defensive edge case where OpenProcessToken reports failure but leaves a non-null output handle.
- Capture the native error before cleanup, attempt to close the unexpected handle, preserve the original acquisition error, and never query TokenUser after a failed open.
- Added a mocked regression proving the unexpected handle is closed and later token APIs are not called.
- Reviewed the cancellation path: queued cancellation acquires the same per-operation advisory lock used by tracked execution and reconciliation, re-reads the persisted state under that lock, and uses a version-checked terminal transition. Running operations remain deliberately non-cancellable through the generic store.
- Tests remain unrun pending the consolidated verification pass.


## M33.65 — Normalize namespaced path fields before redaction (implementation added; verification pending, 2026-12-24)

- Control API output serialization now normalizes both hyphens and dots to underscores before matching local filesystem path fields.
- This closes alternate-key spellings such as `environment.path`, `interpreter.path`, `executable-path`, and `wheelhouse.path` while retaining original response keys.
- Added nested regression coverage and confirmed ordinary metadata such as `service.name` remains visible.
- Tests remain unrun pending the consolidated verification pass.


## M33.66 — Redact generic filesystem path fields (implementation added; verification pending, 2026-12-24)

- Extended recursive Control API output redaction beyond a fixed set of path names to generic path-bearing keys: `path`, `cwd`, `working_directory`, and normalized names ending in `_path`, `_directory`, or `_dir`.
- Retained the explicit environment/interpreter/executable/data/wheelhouse fields and PurePath value redaction.
- Added nested tests for generic path and directory aliases while preserving non-path metadata such as `service_directory_count`.
- Tests remain unrun pending the consolidated verification pass.


## M33.67 — Require a user subauthority in TokenUser SID (implementation added; verification pending, 2026-12-24)

- Tightened process-token SID validation to reject authority-only forms such as `S-1-5`, which do not identify a Windows account user.
- Retained canonical encoding, authority/subauthority bounds, and the 15-subauthority maximum.
- Added the authority-only SID to invalid-principal regression cases.
- Tests remain unrun pending the consolidated verification pass.


## M33.68 — Cover generic directory aliases in output redaction (implementation added; verification pending, 2026-12-24)

- Added exact `directory` and `dir` keys to recursive path-value redaction.
- Added nested regression cases while retaining non-path directory metadata.
- Tests remain unrun pending the consolidated verification pass.


## M33.69 — Bound Control principal freshness configuration (implementation added; verification pending, 2026-12-24)

- Capped `AuthenticatedControlAuthorizer.max_authentication_age` at five minutes, matching the Windows process-token assertion lifetime ceiling.
- The authorizer continues to require an unexpired principal and rejects future authentication timestamps; callers can choose a stricter positive age window but cannot configure a weaker one.
- Added a regression rejecting a six-minute configured age window.
- Tests remain unrun pending the consolidated verification pass.


## M33.70 — Reject DEL in reconciliation evidence references (implementation added; verification pending, 2026-12-24)

- Extended evidence-reference validation to reject ASCII DEL (0x7F), alongside the existing C0 control-character rejection.
- Added a regression for a DEL-suffixed evidence reference.
- Tests remain unrun pending the consolidated verification pass.


## M33.71 — Freeze authenticated Control trust configuration (implementation added; verification pending, 2026-12-24)

- Converted `AuthenticatedControlAuthorizer` to a frozen, slotted dataclass with validated constructor assignment.
- Prevented reassignment of the principal provider, authorization policy callback, and maximum authentication age after construction.
- Added regression coverage proving all three trust-configuration fields reject mutation while normal authorization remains available.
- Tests remain unrun pending the consolidated verification pass.


## M33.72 — Enforce the TokenUser sizing API contract (implementation added; verification pending, 2026-12-24)

- Require the initial GetTokenInformation sizing probe to return failure with ERROR_INSUFFICIENT_BUFFER and a positive required buffer size.
- Reject an unexpected successful sizing return rather than trusting a possibly stale last-error value or inconsistent output.
- Added regression coverage proving no second query or SID conversion occurs and the token handle is closed.
- Tests remain unrun pending the consolidated verification pass.


## M33.73 — Freeze Windows process-token provider configuration (implementation added; verification pending, 2026-12-24)

- Converted `WindowsProcessTokenPrincipalProvider` to a frozen, slotted dataclass with validated constructor assignment.
- Prevented reassignment of the SID resolver and assertion lifetime after construction.
- Added regression coverage proving the identity source and lifetime cannot be changed on an existing provider.
- Tests remain unrun pending the consolidated verification pass.


## M33.74 — Freeze reconciliation authority dependencies (implementation added; verification pending, 2026-12-24)

- Converted `ControlOperationReconciler` to a frozen, slotted dataclass with validated constructor assignment.
- Prevented replacement of its operation store and authoritative outcome resolver after construction.
- Added regression coverage for both protected dependencies.
- Tests remain unrun pending the consolidated verification pass.


## M33.75 — Reject Unicode control and format characters in Control trust/audit identifiers (implementation added; verification pending, 2026-12-24)

- Extended immutable Control command allowlist validation to reject all Unicode Cc control and Cf format characters, including C1 controls and invisible bidirectional formatting characters.
- Applied the same rule to reconciliation evidence references so persisted audit metadata cannot contain terminal controls or visually deceptive formatting.
- Added regressions for C1 controls, bidi override, and directional isolates in policy identifiers and evidence references.
- Tests remain unrun pending the consolidated verification pass.


## M33.76 — Apply Unicode-safe identity validation to shared principal and command contracts (implementation added; verification pending, 2026-12-24)

- Extended the shared authenticated-principal and approver identity validator to reject Unicode Cc/Cf characters across issuer, provider, authentication method, assurance level, and subject.
- Extended the transport-neutral ControlCommand actor contract to reject the same controls before authorization or dispatch.
- Added regressions for C1 controls, bidi override, directional isolates, and actor spoofing characters.
- Tests remain unrun pending the consolidated verification pass.


## M33.77 — Freeze reconciliation resolver composition (implementation added; verification pending, 2026-12-24)

- Made managed-service and managed-integration outcome resolver instances immutable after their domain-manager dependency is validated.
- Added an explicit registry freeze boundary: resolver registration remains available during composition, then ControlOperationReconciler freezes the registry when accepting it as its authoritative resolver.
- Frozen registries use an immutable mapping and reject later registrations.
- Added regressions for registry freeze and resolver dependency reassignment.
- Tests remain unrun pending the consolidated verification pass.


## M33.78 — Seal frozen recovery resolver registry state (implementation added; verification pending, 2026-12-24)

- Restricted resolver registration keys to the canonical lowercase Control operation-name grammar.
- Sealed registry attribute assignment after freeze, preventing callers from flipping the frozen flag or replacing the immutable resolver mapping through direct attribute assignment.
- Added regressions for malformed operation identifiers and direct mutation attempts after freeze.
- Tests remain unrun pending the consolidated verification pass.


## M33.79 — Seal Control API authorization and handler configuration (implementation added; verification pending, 2026-12-24)

- Made ControlApi configuration immutable after construction, including application, authorizer, operation store, and reconciler references.
- Replaced the mutable command-handler dictionary with an immutable mapping.
- Added regressions proving callers cannot replace the authorizer, application, store, handler table, or individual handler route after construction.
- Tests remain unrun pending the consolidated verification pass.


## M33.80 — Normalize all Control CLI identity acquisition failures (implementation added; verification pending, 2026-12-24)

- Broadened the CLI identity-acquisition boundary from OSError-only handling to all ordinary exceptions, including invalid SID/provider output and adapter failures.
- Preserved fail-closed behavior and the same concise user-facing denial; underlying exception details are suppressed and dispatch is not reached.
- Added regressions for native OSError and malformed-identity ValueError paths.
- Tests remain unrun pending the consolidated verification pass.


## M33.81 — Make resolver registry freeze unconditional (implementation added; verification pending, 2026-12-24)

- Removed reliance on the mutable composition flag to decide whether to seal the resolver mapping.
- Every freeze call now snapshots the current registrations into a fresh immutable mapping and sets the frozen state, preventing an early flag change from skipping the actual seal.
- Added a regression that pre-sets the flag and proves freeze still seals the mapping.
- Tests remain unrun pending the consolidated verification pass.


## M33.82 — Align Control concurrency regression with immutable composition (implementation added; verification pending, 2026-12-24)

- Updated the tracked-execution/reconciliation concurrency regression to provide its application dependency at ControlApi construction time.
- Removed the test's former post-construction application reassignment, which is intentionally prohibited by M33.79.
- Added a global pytest import for the new parameterized CLI identity failure cases.
- Tests remain unrun pending the consolidated verification pass.


## M33.83 — Close shared Control API implementation scope (implementation complete; verification pending, 2026-12-24)

- Closed the implementation scope for the shared transport-neutral Control API and standalone Windows Control CLI: durable operation/event persistence, tracked mutations, trusted process-token identity, explicit command policy, operation inspection/list/reconnect, queued cancellation, and evidence-gated reconciliation are implemented.
- Reaffirmed that HTTP transport, network listeners, and the optional dashboard are deferred. The current interface requires no browser or network service; future interfaces must reuse the shared API contracts and lifecycle.
- Updated architecture and Control Plane documentation to remove stale statements that CLI integration remained outstanding and to make the current scope unambiguous.
- No tests were run. Consolidated regression verification remains pending by design for the later requested verification pass.


## M34.1 — Workflow evaluation workload and metric foundation (implementation added; verification pending, 2026-12-24)

- Added `core.evaluation` with immutable, privacy-classified `EvaluationWorkload` metadata and per-run `TaskEvaluationMetrics` contracts.
- Captured task outcome, execution mode, model/harness identity, token counts, latency, estimated cost, CPU/memory/GPU measurements, tool calls, retries, rework, approvals, user interventions, acceptance-criteria results, quality score, and failure classification. Missing measurements remain `None`; zero remains a measured value.
- Added variant aggregation that retains resource consumption for failed, partial, and cancelled runs. Per-success token/cost ratios are emitted only when every included run has complete measurements for that resource, preventing unknown failed-run cost from being silently omitted.
- Added regression coverage for workload validation, Unicode control/format rejection, enum and measurement validation, failure classification, missing measurements, and failed/partial resource accounting.
- Updated the evaluation architecture specification, Phase 7 roadmap status, README, and architecture implementation status. The experiment runner, durable evaluation persistence, representative benchmark datasets, automated quality evaluator, regression detector, and routing feedback remain outstanding.
- Tests were not run, preserving the planned consolidated verification pass.


## M34.2 — Reproducible and bounded experiment definitions (implementation added; verification pending, 2026-12-24)

- Added immutable `EvaluationExperiment` definitions with objective, hypothesis, baseline/comparison variants, variable under test, control conditions, workload and metric references, run budget, optional cost/time budgets, creation timestamp, and rollback strategy.
- Enforced non-empty unique metadata collections, no baseline/comparison collision, positive bounded run count, finite non-negative optional budgets, and timezone-aware creation time.
- Exported the contract through `core.evaluation` and added invalid-definition regression coverage.
- Updated the evaluation specification and roadmap. The contract defines an experiment but does not execute it or persist results.
- Tests remain unrun pending the consolidated verification pass.


## M34.3 — Paired workflow variant comparison (implementation added; verification pending, 2026-12-24)

- Added `WorkflowEvaluationComparison` and `compare_workflow_evaluation_variants()` for baseline/comparison summaries and paired deltas across task success, quality score, tokens, duration, and cost.
- Pairing requires exactly one record per `(workload_id, task_id)` in each variant. Duplicate and unmatched records are surfaced in counts and prevent a comparable-workload claim.
- Each metric delta uses only pairs with that metric measured on both sides. Failed-run resource use remains included in aggregate totals.
- Added regressions for paired improvements, failed-run cost inclusion, duplicate/unmatched records, and identical variant rejection.
- Updated the evaluation specification and roadmap. Tests remain unrun pending the consolidated verification pass.


## M34.4 — Pin workload and variant configuration provenance (implementation added; verification pending, 2026-12-24)

- Added explicit dataset-version identity to each task metric record and pinned experiment workload references as `(workload_id, dataset_version)` pairs.
- Variant comparisons now pair only exact workload-version/task identities; different dataset revisions are not treated as equivalent samples.
- Added per-variant lowercase SHA-256 configuration fingerprints to experiment definitions. The fingerprint set must cover the baseline and every comparison variant exactly, with no duplicates or malformed digests.
- Added regressions for dataset-version mismatch and fingerprint coverage/format validation.
- Tests remain unrun pending the consolidated verification pass.


## M34.5 — Explicit experiment success and regression gates (implementation added; verification pending, 2026-12-24)

- Extended immutable experiment definitions to require explicit success criteria and regression criteria; an experiment cannot be defined without both.
- Added invalid-definition regressions for absent acceptance and regression gates.
- Updated the evaluation specification and roadmap. These criteria are recorded as experiment metadata; automated promotion and regression detection remain future work.
- Tests remain unrun pending the consolidated verification pass.


## M33.84 — Initial authenticated local HTTP transport and dashboard (implementation added; verification pending, 2026-12-24)

- Added `core.control.http`: an explicitly started HTTP server restricted to IPv4 loopback, with immutable deployment-provided bearer authentication, actor derivation, strict JSON command envelopes, duplicate-key rejection, request-size limits, and sanitized error handling.
- Added `core.control.dashboard`: a self-contained browser UI for operation listing/inspection/event history, queued cancellation, managed-service listing, and environment inspection. It uses the shared Control API and does not persist the bearer token in browser storage.
- Added `frank control serve`, requiring configured PostgreSQL, the current Windows process-token identity adapter, and `FRANKENSTEIN_CONTROL_HTTP_TOKEN`. Listener startup is explicit; it never runs automatically and cannot bind to a LAN or wildcard address.
- Added HTTP and dashboard regression tests. Tests were not run, preserving the planned consolidated verification pass.
- Updated README, Control Plane architecture, operator guide, and roadmap. Broader task/project/worker/approval dashboard workflows, explicit consequential-action confirmation UX, token rotation, lifecycle hardening, and target-Windows acceptance remain outstanding.


## M34.6 — Versioned Frankenstein baseline workload metadata (implementation added; verification pending, 2026-12-24)

- Added a versioned `2026-12-24.v1` metadata-only workload set covering architecture review, regression triage, targeted implementation, test analysis, documentation synchronization, and Control operator workflows.
- Each workload declares expected outcomes, acceptance criteria, evaluation method, privacy classification, difficulty, and environment constraints.
- Kept executable prompts, raw repository context, reference answers, and benchmark measurements out of the shared dataset module.
- Added dataset contract tests and updated the evaluation specification and roadmap. Tests remain unrun pending the consolidated verification pass.


## M34.7 — Bounded paired experiment runner (implementation added; verification pending, 2026-12-24)

- Added `EvaluationExperimentRunner` with an injected executor, exact workload/version pinning, stable paired task identities, unique run IDs, and strict executor-result identity validation.
- Refuses schedules exceeding `max_runs`; stops before starting more work when required cost/duration measurements are missing or measured budgets are exceeded. It performs no implicit retries and does not change production routing.
- Returns in-memory task metrics and a paired baseline comparison when both variants have usable samples.
- Added tests for paired scheduling, budget stops, pinned workload validation, max-run enforcement, and executor identity mismatches. Tests remain unrun pending the consolidated verification pass.
- Durable experiment/result persistence, isolated executable benchmark fixtures, automated quality evaluation, regression detection, promotion, and routing feedback remain outstanding.


## M34.8 — Durable experiment and task-metric persistence (implementation added; verification pending, 2026-12-24)

- Added migration 017 with PostgreSQL tables for immutable experiment definitions and structured task metric records, including ownership constraints, outcome validation, JSON object checks, and retrieval indexes.
- Added non-owning `PostgresEvaluationStore` with create/get/list experiment operations, pinned-variant/workload validation, per-experiment unique run IDs, max_runs enforcement under a row lock, sample retrieval, and paired comparison reconstruction.
- Reused the existing local orchestration database authorization purpose; no new credential allowlist entries or raw secrets were introduced.
- Added persistence boundary tests. Tests remain unrun pending the consolidated verification pass.
- Executable benchmark fixtures, actual measured baselines, automated quality evaluation, regression detection, promotion, and routing feedback remain outstanding.


## M34.9 — Durable evaluation service composition (implementation added; verification pending, 2026-12-24)

- Added `EvaluationService` to join the bounded paired runner with PostgreSQL experiment/sample persistence.
- Persist each completed metric record immediately after validating exact scheduled task, run, workload, dataset-version, and variant identity.
- Preflight the remaining max_runs budget before execution; retain the store's independent transactional row-lock enforcement against concurrent overrun.
- Exposed programmatic experiment create/read/list, execution, and persisted comparison methods. No automatic retries, production routing changes, or automatic quality judgments.
- Added service tests for persistence, insufficient remaining budget, and executor identity mismatch. Tests remain unrun pending the consolidated verification pass.


## M34.10 — Evaluation experiment CLI (implementation added; verification pending, 2026-12-24)

- Added `frank evaluation experiments create|list|get|samples|compare` commands backed by `PostgresEvaluationStore`.
- Added strict JSON definition loading with duplicate-key and unknown-field rejection, explicit array/pair shape checks, timezone-aware timestamp parsing, and full `EvaluationExperiment` contract validation.
- Experiment creation persists metadata only; CLI does not execute tasks or mutate routing.
- Added parser and definition-loading tests; updated README and evaluation specification. Tests remain unrun pending the consolidated verification pass.


## M33.85 — Transport-neutral confirmation for consequential Control commands (implementation added; verification pending, 2026-12-24)

- Added immutable boolean confirmation metadata to the shared `ControlCommand` contract.
- ControlApi now requires explicit confirmation before authorization for service lifecycle mutations, integration installation, queued cancellation, and evidence-based reconciliation.
- CLI binds required `--confirm`; HTTP clients must send `confirmed: true`; dashboard cancellation sends it only after the browser confirmation prompt.
- Added regression coverage for unconfirmed cancellation and CLI confirmation propagation. Tests remain unrun pending the consolidated verification pass.


## M34.11 — Evidence-backed quality assessment contract (implementation added; verification pending, 2026-12-24)

- Added immutable acceptance-criterion results with pass/fail/unknown states and evidence references required for passing claims.
- Added `RuleBasedQualityEvaluator` with immutable criterion-checker composition over ephemeral execution results; raw output is not stored.
- Added identity- and criterion-order-checked metric enrichment. Quality scores and acceptance counts remain unknown when any criterion is inconclusive.
- Rejected duplicate workload acceptance criteria and added evaluator tests. Tests remain unrun pending the consolidated verification pass.
- Workload-specific checker implementations, human-review capture, executable fixtures, and actual benchmark baselines remain outstanding.


## M34.12 — Paired regression and improvement decision gates (implementation added; verification pending, 2026-12-24)

- Added immutable `EvaluationDecisionPolicy` thresholds for minimum paired samples, tolerated task-success/quality regression, relative cost/duration increase, and required measurable improvement.
- Added deterministic paired comparison decisions: insufficient data, rejected regression, no improvement, or accepted evidence.
- Require complete resource measurement coverage for cost/duration gates. Decision results do not promote configurations, trigger rollback, or modify routing.
- Added tests for accepted improvements, quality regression, incomplete cost data, and no-improvement cases. Tests remain unrun pending the consolidated verification pass.
- Statistical uncertainty analysis, durable promotion/rollback records, and routing feedback remain outstanding.


## M34.13 — Evaluation decision service and CLI report (implementation added; verification pending, 2026-12-24)

- Added `EvaluationService.evaluate()` over persisted paired comparisons and the explicit decision policy.
- Added `frank evaluation experiments evaluate ID --variant VARIANT` for an operator-readable conservative decision report.
- Updated README and evaluation specification; added parser coverage. Tests remain unrun pending the consolidated verification pass.
- Decisions remain advisory and do not promote variants or modify production routing.


## M34.14 — Quality evaluator integration in durable experiment runs (implementation added; verification pending, 2026-12-24)

- Added `EvaluationExecutionOutput` to pair structured metrics with an ephemeral result available to quality checkers.
- Extended `EvaluationService` with optional immutable `RuleBasedQualityEvaluator` composition; apply assessment identity/criteria validation before persisting enriched metrics.
- Persist structured metrics only; do not serialize raw execution output.
- Added service integration test for criterion evaluation and metric enrichment. Tests remain unrun pending the consolidated verification pass.


## M34.15 — Quality assessment provenance in durable metrics (implementation added; verification pending, 2026-12-24)

- Extended task metrics with quality evaluator ID, assessment timestamp, and immutable evidence-reference metadata.
- Quality enrichment now preserves evaluator provenance even when some criteria remain unknown; unknown assessments still do not produce quality scores or acceptance counts.
- PostgreSQL JSONB rehydration restores evidence references as tuples.
- Added service assertions for provenance retention. Tests remain unrun pending the consolidated verification pass.


## M34.16 — Multi-variant paired experiment reports (implementation added; verification pending, 2026-12-24)

- Changed `EvaluationExperimentResult` to retain a paired comparison for every declared comparison variant.
- Kept a first-comparison convenience property for existing single-comparison callers.
- Added regression coverage for experiments with multiple comparison variants. Tests remain unrun pending the consolidated verification pass.


## M34.24–M34.25 — Native evaluation execution and approval Control

- `LiveHarnessEvaluationExecutor` executes foreground evaluation runs through the existing native Hermes/OMP adapter boundary. It uses exact experiment-pinned fixtures, explicit per-variant model routes, bounded wall-clock polling, and no hidden retry.
- `frank evaluation experiments run` now wires the durable evaluation service to the application's configured harness registry and PostgreSQL store. Prompts and raw outputs are not written to evaluation tables.
- Added route example and executor/CLI regression tests.
- Added bounded pending-approval listing to the PostgreSQL task repository and orchestration service.
- Added shared Control API `tasks.approvals.list`, `tasks.approve`, and `tasks.reject`. Approval identity is the trusted Control command actor, and decisions require explicit confirmation plus version/policy evidence.
- Added dashboard approval queue and approve/reject flows; opening or refreshing the queue never performs a decision.
- Verification remains pending. The native command has not yet been run against the user's configured Windows Hermes/OMP processes or model endpoint. Adapter-provided token/cost/resource telemetry remains optional and is not fabricated.

- Native variant route configurations are now SHA-256 pinned independently of fixture content. Offline route fingerprinting produces the exact values required in experiment definitions, and execution rejects route drift before dispatch.
- Privacy preflight checks all workloads before reserving runs: Private/local repository/test/documentation/operational metadata is permitted only when every route is local; cloud routes accept synthetic/public fixtures only.


### M34.26 — Evidence-gated routing feedback

- Added a report generator that requires an accepted persisted paired decision, minimum sample count, complete quality/duration/cost coverage, and exact native route pins.
- Added `frank evaluation experiments feedback`; it persists the decision against a quiescent snapshot and emits a planning-profile candidate with decision/run evidence provenance.
- The report does not mutate production routing. Activation/rollback still requires a separate explicit deployment-control path.
- Added regression tests; verification remains pending.


### M34.27 — Durable native evaluation attempt lifecycle

- Added migration 020 and `PostgresEvaluationAttemptRepository`.
- The native execution ID, harness/model assignment, attempt status, and adapter-approved metadata survive a CLI crash. Prompts, fixture context, and raw output are not persisted.
- Evaluation runs are blocked while a prior reservation remains unresolved.
- Added `native-attempt` inspection and `reconcile-run --confirm`. Reconciliation only closes a reservation after the operator independently confirms that the native process is no longer active; it never retries or cancels.
- Added migration/store/CLI regression tests. No tests or Windows live-harness runs have been executed in this batch.


### M34.28 — Explicit production routing activation and rollback

- Added migration 021 to persist optional activated routing profiles in evaluation promotion records.
- Promotion validates canonical route fingerprint, accepted persisted decision, minimum paired sample provenance, and complete quality/latency/cost profile fields. Duplicate active profiles for the same native target are rejected.
- Added `feedback --write-profile`, `promote --activate-routing --profile-file --confirm`, and `rollback --confirm`.
- Task preparation consumes active profiles only with explicit `--use-promoted-routes`; current capability discovery and authorization remain in force. Rollback removes the profile from subsequent opted-in preparations.
- No configuration file is silently rewritten and no evaluation result auto-activates routing.
- Verification remains pending; no Windows acceptance or test execution has been performed.

- Activation revalidates exported profile metrics against the immutable stored samples, the exact persisted decision policy/quality source, the paired sample count, and a digest of evidence run IDs. Manually editing a profile cannot substitute invented metrics.

- Remaining quality limitation: Built-in workload acceptance criteria still require human semantic review. The new routing feedback checks completeness/provenance of paired quality, duration, and cost estimates, but does not claim automated semantic correctness.

- Native route fingerprints also pin an optional operator-supplied per-run USD cost estimate. The executor records it as an estimate (never invents a default), and routing feedback/promotion remains ineligible without complete cost coverage from adapter telemetry or explicit route estimates.


### M34.29 — Repeated-batch pairing isolation

- Evaluation task IDs now include a fresh per-invocation pairing namespace. Baseline and comparison variants share a task identity only within the same invocation/repetition.
- Repeated experiment runs can therefore be compared without duplicate task-key collisions.
- Added a regression test proving within-batch pairing and cross-batch disjointness.
- Verification remains pending; tests have not been executed.

- Human review CLI provenance is now derived from the trusted Windows process-token SID rather than a caller-supplied reviewer label. This identifies the Windows account launching the command; it does not claim interactive-user reauthentication.

- Added a Windows GitHub Actions regression workflow for Python 3.12 and 3.13. It runs the complete pytest suite with PostgreSQL integration explicitly disabled; this is automated Windows CI, not a substitute for the user's local PostgreSQL/real-harness acceptance.

- Added a parser regression test proving the human-review CLI rejects `--reviewer-id` spoofing.


## M35.6 — Dashboard security, browser coverage, and target-Windows acceptance (complete, 2026-12-25)

- Added Playwright browser acceptance for authenticated dashboard workspace loading, task submission and inspection, progress/events/results/artifacts, confirmed preparation, version-checked cancellation, project context handoff, XSS-safe rendering, approval policy evidence, and in-memory token rotation.
- The target-Windows browser suite passed **11 tests** using the installed Brave browser. The complete Windows CI regression suite and acceptance-script syntax check passed on Python 3.12 and 3.13 in [run #100](https://github.com/Macilvoy/frankenstein/actions/runs/51800271803).
- Live PostgreSQL worker/control/project-authorization integration passed **30 tests, 3 skipped**. The opt-in real Hermes worker execution/persisted-result test and sequential session-reuse test were then executed separately and passed. The real detached-supervisor worker restart/recovery acceptance passed **1 test in 192.89s**, confirming reattachment and terminal completion without duplicate dispatch.
- The staged `scripts/accept_m35_6_windows.ps1` remains the repeatable operator entrypoint. Its gates were run individually for this acceptance record rather than claiming that the consolidated script itself completed end-to-end. Hosted CI continues to disable live PostgreSQL and real model execution.
- Updated the roadmap, operator guide, dashboard specification, architecture overview, and README to distinguish automated CI evidence from target-machine evidence and to record the completed milestone.


## M36.1 — Worker-service duplicate-session and bounded-dispatch hardening (complete, 2026-12-25)

- Recovery and dispatch now reject task/attempt identities that are already present in the active-session registry; the service no longer silently replaces an existing session.
- New dispatch attempts are bounded by the number of free execution slots at the start of dispatch, preventing an unbounded loop if a faulty worker repeatedly returns the same task/attempt.
- Recovered, dispatched, and completed counters are incremented at the point of successful registration/finalization in the in-memory service state. A later failure in the same cycle no longer loses those successful-action counts.
- Added regression tests for duplicate recovery, duplicate dispatch, bounded claim attempts, preservation of the original active session, and counter accuracy after a later poll failure.
- Corrected stale worker-service documentation: target-Windows detached-supervisor restart/replacement acceptance has passed for both Hermes and OMP.
- Final Windows CI [run #114](https://github.com/Macilvoy/frankenstein/actions/runs/51816145862), attempt 3: Python 3.12 — **2,700 passed, 55 skipped, 2 warnings** in 45.63s; Python 3.13 — **2,700 passed, 55 skipped, 2 warnings** in 56.47s. Both PowerShell acceptance-script syntax checks passed. This closes M36.1.
## M36.2 — Lease-expiry recovery for live native executions (complete, 2026-12-25)

- Fixed a lease-loss gap in HarnessWorker.poll(): when heartbeat renewal fails, the worker now attempts task-scoped recovery of the same persisted execution. A successful live recovery must return the exact same task and attempt, and polling resumes with the newly acquired lease/session.
- The worker no longer treats every non-null recovery result as an error. Previously, a recoverable live native execution remained stranded in the old in-memory session after lease expiry; the worker retried heartbeat against the stale lease until the service exhausted its failure budget.
- Moved completion-ACK intent persistence to the terminal-only fallback. A successful live reattachment does not incorrectly mark a still-running execution as awaiting terminal acknowledgement.
- Preserved the terminal recovery path: a null recovery result is accepted only after the exact current attempt is confirmed durably finalized; acknowledgement retry remains gated on that evidence.
- Added regression coverage for live same-attempt reattachment after lease expiry, refreshed lease use, continued polling, no completion-ACK intent for a running execution, no redispatch, and rejection of a mismatched recovered attempt.
- Existing lifecycle guarantees remain in force and are covered by their established regressions: graceful shutdown closes the claim gate and drains active sessions; lease heartbeats renew only unexpired ownership; cancellation is repeatedly delivered to the native adapter and acknowledged only after terminal status; expired leases retain execution evidence and are reclaimed only through adapter-capability/identity-checked recovery. This milestone does not weaken those protections.
- Final Windows CI [run #121](https://github.com/Macilvoy/frankenstein/actions/runs/51818302829): Python 3.12 — **2,702 passed, 55 skipped, 2 warnings** in 40.71s; Python 3.13 — **2,702 passed, 55 skipped, 2 warnings** in 49.85s. Both PowerShell acceptance-script syntax checks passed. The focused new recovery regressions are included in the full suite.
- Existing separate target-machine evidence remains valid and unchanged: live PostgreSQL worker integration passed **30 tests, 3 skipped**; real Hermes execution and session reuse passed; detached worker-kill/replacement acceptance passed for both Hermes and OMP. No model-backed or live-database tests were silently counted as hosted CI.


## M36.3 — Worker recovery observability and diagnostics (complete, 2026-12-25)

- The service snapshot now distinguishes deferred recovery, an empty recovery scan, and successful reattachment, with a UTC observation timestamp and separate exception category.
- Preserve the bounded authored `HarnessWorkerError` message so operators can distinguish manual reconciliation, identity, and other task-scoped recovery blockers. An empty scan no longer erases the last actionable reason; successful reattachment clears it while the cumulative deferred counter remains intact.
- Added regression coverage for message retention, clearing after successful reattachment, empty-scan semantics, timestamps, and bounded diagnostic text. Diagnostics do not change recovery, lease, dispatch, retry, or acknowledgement behaviour.
- Added `docs/operations/WORKER_RECOVERY_DIAGNOSTICS.md` and linked it from the worker-service architecture document.
- Final Windows CI [run #126](https://github.com/Macilvoy/frankenstein/actions/runs/51820065410): Python 3.12 — **2,703 passed, 55 skipped, 2 warnings** in 54.40s; Python 3.13 — **2,703 passed, 55 skipped, 2 warnings** in 49.52s. Both PowerShell acceptance-script syntax checks passed. The first 3.13 attempt encountered one unrelated intermittent Windows multiprocessing audit-storage failure; the failed job was rerun and passed in full. No model-backed or live-PostgreSQL tests were part of this hosted CI run.


## M36.4 — Actionable worker CLI diagnosis (complete, 2026-12-25)

- Added a pure read-only diagnostic projection and human-readable renderer in integrations/worker_diagnostics.py.
- Updated worker status to show process liveness, heartbeat freshness, service lifecycle, active execution count, consecutive failures, recovery outcome/counters, retained recovery reason, active-session health classifications, severity, and conservative next steps.
- Added frank worker diagnose and --json output for stable script consumption. Both commands bypass application startup and PostgreSQL access.
- Missing, stale, failed, and warning/degraded snapshots return nonzero exit codes; cleanly stopped and healthy workers return zero.
- The diagnostic projection bounds text, allowlists displayed fields, omits native execution IDs, and never performs a recovery or lifecycle action.
- Added focused tests for deferred-recovery retention after empty scans, stale/dead process distinctions, suspected-stuck execution classification, bounded output, clean stop, JSON output, missing records, and application-startup bypass.
- Updated README, Control CLI operations, and worker recovery operator documentation.
- Final Windows CI [run #129](https://github.com/Macilvoy/frankenstein/actions/runs/51821369776): Python 3.12 — **2,711 passed, 55 skipped, 2 warnings** in 48.41s; Python 3.13 — **2,711 passed, 55 skipped, 2 warnings** in 46.98s. PowerShell acceptance-script syntax validation passed on both jobs. CI did not run live PostgreSQL or model-backed native-harness tests.


## M36.5 — Bounded confirmation of graceful worker shutdown (complete, 2026-12-25)

- Added `integrations/worker_lifecycle.py` with an injectable, platform-neutral observer for graceful shutdown completion. It requires the explicit terminal service snapshot (`stopped` and `can_exit=true`) plus confirmed process exit.
- Added `frank worker stop --wait`, with a 60-second default timeout and 0.5-second polling interval; both are configurable. The existing non-blocking command remains unchanged unless `--wait` is supplied.
- Missing/invalid status, stale heartbeat, failed service, unclean process exit, and timeout are reported as distinct failures. The wait path is observational only and never kills a worker or native harness process.
- Added deterministic lifecycle tests and CLI coverage for option parsing, confirmed completion, and uncertain timeout outcomes.
- Updated README, Control CLI operations, worker recovery diagnostics, and roadmap.
- Final Windows CI [run #136](https://github.com/Macilvoy/frankenstein/actions/runs/51823253876): Python 3.12 — **2,727 passed, 55 skipped, 2 warnings** in 56.86s; Python 3.13 — **2,727 passed, 55 skipped, 2 warnings** in 59.02s. The PowerShell acceptance-script syntax check passed on both jobs. The two pytest warnings are the existing project-registry backup restoration warnings; no new warnings were introduced.


## M36.6 — Bounded confirmation of scheduled worker readiness (complete, 2026-12-25)

- Added `integrations/worker_startup.py`, a platform-neutral, injectable observer that waits for one coherent ready snapshot: fresh heartbeat, live process, service `running`, and `ready=true`.
- Added opt-in `frank worker start --wait` with 60-second/0.5-second defaults and configurable timeout/poll interval. Non-blocking start behavior remains unchanged.
- Missing status is tolerated while the worker initializes. Unreadable/invalid status, stale heartbeat, failed service, premature process exit, and timeout remain non-success outcomes.
- The CLI captures the previous worker PID/start timestamp before scheduler launch. Startup polling ignores failure/terminal/stale snapshots from that same previous generation until a new PID/start timestamp is published; a healthy already-running instance can satisfy readiness.
- Wait mode never launches a second scheduler action, disables the task, stops a worker, kills a process, or changes native execution state. Timing arguments are validated before the scheduler start side effect.
- Added deterministic observer tests and CLI tests for ready, timeout, and validation behavior. Updated README, Control CLI operations, worker recovery diagnostics, and roadmap.
- Final Windows CI [run #148](https://github.com/Macilvoy/frankenstein/actions/runs/51824676519): Python 3.12 — **2,746 passed, 55 skipped, 2 warnings** in 45.24s; Python 3.13 — **2,746 passed, 55 skipped, 2 warnings** in 51.68s. The PowerShell acceptance-script syntax check passed on both jobs. The two pytest warnings are the existing project-registry backup restoration warnings; no new warnings were introduced.


## M36.7 — Readiness-aware worker lifecycle diagnosis (complete, 2026-12-25)

- Corrected the read-only worker diagnostic projection so process liveness is not confused with service readiness or confirmed shutdown.
- Starting, stopping, running with ready=false, and stopped with a still-live process are warning states with specific safe next steps. A cleanly stopped worker remains healthy only after process exit is confirmed.
- Added regression cases for all four intermediate/inconsistent snapshots and retained coverage for a cleanly stopped, exited worker.
- This is observational only: it does not alter dispatch, recovery, leases, native process lifecycle, or shutdown behavior.
- Final exact-head Windows CI [run #152](https://github.com/Macilvoy/frankenstein/actions/runs/51826985766): Python 3.12 — **2,751 passed, 55 skipped, 2 warnings** in 57.51s; Python 3.13 — **2,751 passed, 55 skipped, 2 warnings** in 46.86s. PowerShell acceptance-script syntax validation passed on both jobs. The two pytest warnings are the existing project-registry backup-restoration warnings; no new warnings were introduced.


## M36.8 — Require process-exit confirmation for repeated worker stop requests (complete, 2026-12-25)

- Fixed the CLI's already-stopped fast path so a live worker process is never reported as successfully stopped.
- Without --wait, a stopped-but-live snapshot returns nonzero and explains how to confirm exit.
- With --wait, the CLI observes the existing shutdown without issuing duplicate stop control; success still requires state=stopped, can_exit=true, and confirmed process exit.
- Added observer and CLI regressions for process-exit transition, timeout, stale heartbeat, already-stopped/live process, and cleanly exited process.
- No process termination, redispatch, lease change, or native execution intervention was added.
- Final Windows CI [run #161](https://github.com/Macilvoy/frankenstein/actions/runs/51828805761): Python 3.12 — **2,758 passed, 55 skipped, 2 warnings** in 42.08s; Python 3.13 — **2,758 passed, 55 skipped, 2 warnings** in 39.60s. PowerShell acceptance-script syntax validation passed on both jobs. The two pytest warnings are the existing project-registry backup-restoration warnings; no new warnings were introduced.


## M36.9 — Reject non-finite worker supervision intervals (complete, 2026-12-25)

- WorkerService now rejects NaN, positive/negative infinity, and integers too large to convert to a finite runtime interval for both poll interval and maximum backoff.
- Error messages state the finite-value requirement; maximum backoff must still be at least the poll interval.
- Added parameterized regression coverage for all non-finite/overflow cases. Existing finite values and idle-timeout semantics remain unchanged.
- Documented the timing contract in the independent worker architecture guide.
- No worker lifecycle, claim, recovery, lease, or native execution behavior was changed.
- Final Windows CI [run #164](https://github.com/Macilvoy/frankenstein/actions/runs/51829640885): Python 3.12 — **2,766 passed, 55 skipped, 2 warnings** in 49.73s; Python 3.13 — **2,766 passed, 55 skipped, 2 warnings** in 44.47s. PowerShell acceptance-script syntax validation passed on both jobs. The two pytest warnings are the existing project-registry backup-restoration warnings.


## M37 — Phase 7 target-Windows acceptance preparation (in progress, 2026-12-25)

- Added `scripts/accept_m37_phase7_windows.ps1` to run an explicitly selected,
  fingerprint-pinned local evaluation experiment through the configured
  foreground Hermes/OMP adapters and inspect the durable run ledger and
  all persisted samples.
- Added `docs/operations/PHASE_7_WINDOWS_ACCEPTANCE.md` with local prerequisites,
  privacy/cancellation rules, human-review and metric-evidence steps, and
  explicit Phase 7 exit criteria.
- Extended Windows CI PowerShell parser validation to cover both target-machine
  acceptance scripts. The new script is parser-checked on both Python matrix
  jobs; it is not executed in hosted CI because it requires the user's local
  PostgreSQL, harness installations, and model endpoint.
- Reconciled the roadmap Phase 7 status so implemented evaluation infrastructure
  is not confused with completed real-world evidence.
- Verified the previous M36.9 exact-head workflow run
  [\#165](https://github.com/Macilvoy/frankenstein/actions/runs/51829934984):
  completed successfully at
  `5370a8f3376cd322ed31a7c911120db4032f06e2`; both Python 3.12 and 3.13
  Windows jobs succeeded, including full regression and PowerShell validation.
- M37 acceptance is not complete until its own exact-head CI passes and the
  target-Windows local evaluation, human review, measurement, routing rollback,
  and operator/release gates are exercised. No production route was activated.


## M38 — Phase 7 benchmark workspace bootstrap

- Added `scripts/prepare_m38_phase7_windows.ps1`: creates six bounded synthetic fixtures covering the versioned Frankenstein workload catalog, explicit local Hermes/OMP routes, computes immutable fixture/route fingerprints using the CLI, and creates the pinned PostgreSQL experiment.
- Model IDs are mandatory operator inputs; no stale model IDs or endpoint assumptions are embedded. The script refuses to overwrite an existing workspace and writes strict UTF-8 JSON without a BOM for Python compatibility.
- The bootstrap does not read/copy repository files, credentials, or private prompts; it does not execute a model, start the worker, retry native dispatch, or activate routing.
- Updated `docs/operations/PHASE_7_WINDOWS_ACCEPTANCE.md` with exact preparation and execution commands and an explicit limitation: synthetic results are not representative quality evidence.
- Added the script to Windows CI PowerShell parser validation for Python 3.12 and 3.13 jobs.
- **Acceptance status:** implementation is in PR; target-Windows execution, live model calls, human review, and measured resource baselines remain unverified until run on the user's machine.

## M38.1 — Native harness request-delivery parity (implementation added; verification pending)

- Added a shared deterministic renderer to `HarnessExecutionRequest`. It delivers prompt, structured context, project/verified-checkout identity, approved capability requirements, and execution constraints to native harnesses.
- Context is serialized as untrusted JSON reference data with dynamic fencing, a 4 MiB bound, maximum nesting depth, deterministic key ordering, and fail-closed handling for unsupported values and non-finite numbers.
- Updated Codex, Hermes, and OMP native execution paths, including injected execution providers and detached bridges, to consume the rendered request.
- Task request construction now preserves approved capabilities and Context Engine items as structured fields until the shared adapter boundary instead of embedding context in only one construction path.
- Added content-free delivery fingerprint/count metadata to execution identity; raw prompt and context are not copied into the metadata.
- Capability discovery distinguishes verified Frankenstein-owned request delivery from unknown harness-native tool inventories. Approved capability requirements are explicitly not treated as permission grants.
- Codex, Hermes, and OMP normalize their harness-qualified model IDs to the native CLI selector; native system-prompt, tool-inventory, context-window, inference-setting, and model-server request parity remain explicitly unknown.
- Codex artifact-destination instructions are now included in its final prompt fingerprint with a separate common-input base fingerprint. `frank task targets` exposes Codex's verified artifact collector versus the unverified Hermes/OMP artifact path.
- `frank task targets` now prints verified Frankenstein adapter-delivery capabilities and explicit unknown statuses for native tools, system prompts, context windows, inference settings, and model-server request parity.
- Added regression coverage for evaluation fixture context, task preparation, Hermes/OMP command delivery, deterministic/idempotent delivery, unsupported context values, and Markdown-fence injection.
- **Verification status:** exact-head Windows CI passed on Python 3.12 and 3.13: 2,785 passed, 55 skipped, 0 failed on each; PowerShell acceptance-script syntax validation passed. Target-Windows smoke checks with the installed Hermes/OMP/Codex versions remain required. The Phase 7 experiment is not rerun and no routing profile is promoted.
- Ordinary local Codex, Hermes, and OMP execution now transports the rendered prompt through stdin, avoiding Windows command-line argument limits. Hermes uses `--query-file -`; OMP uses print-mode stdin. The detached Windows supervisor remains argv-based and rejects command lines above a conservative 30,000 UTF-16-code-unit budget before launch. Injected providers receive the prepared request object and are marked explicitly in delivery metadata.


## M38.2 — Managed PostgreSQL activation startup (implementation/tests/docs added; target-machine verification pending)

- Documented and regression-tested the application activation contract: when PostgreSQL orchestration is configured, a stopped Frankenstein-managed cluster is started and readiness-checked; an already healthy cluster is reused without restart; failed readiness blocks activation.
- PostgreSQL startup remains ownership-scoped to the managed runtime/data directory. A stale PID file is removed only after a Windows process-handle query proves the recorded PID is absent, the file identifies the exact managed data directory and configured port, and the port is free. Access-denied and other ambiguous process states fail closed. The probe uses `OpenProcess`/`GetExitCodeProcess`; it must never use `os.kill(pid, 0)` on Windows because that calls `TerminateProcess` for non-console signal values.
- Added `docs/operations/POSTGRESQL_ACTIVATION.md` and linked it from the README. Installation, cluster initialization, credentials, connections, and migrations remain distinct from activation.
- Added regression coverage for Windows process-handle probing, missing PIDs, access-denied handling, and the guarantee that no process is terminated during stale-PID verification. The initial test-double failures were corrected in commit `bc36a63b9ab2d44ae47aa81ee4bfab179a359b98`. The later exact-head full Windows CI run [#52216637040](https://github.com/Macilvoy/frankenstein/actions/runs/52216637040) passed on Python 3.12 and 3.13 (2,833 passed, 55 skipped on each). Target-Windows clean-stop/start, already-running reuse, and stale-PID recovery checks against the user's PostgreSQL runtime remain required.


## M38.3 — Live PostgreSQL worker and real Hermes acceptance (target-Windows verified, 2026-12-28)

- User-reported read-only diagnostic: `frank.exe doctor` reports `postgresql: ready`. This confirms the existing managed PostgreSQL instance is healthy; it does not by itself exercise startup from a stopped state or stale-PID recovery.
- User-reported live PostgreSQL integration command with `FRANKENSTEIN_POSTGRES_INTEGRATION=1` and `-k "not real_harness"`: **14 passed, 1 skipped, 2 deselected in 12.41s**. The selected tests exercised the live database/worker integration paths using the isolated test schema.
- User-reported real Hermes worker execution with `FRANKENSTEIN_REAL_HARNESS_INTEGRATION=1`: `test_worker_service_executes_real_harness_and_persists_result` — **1 passed, 16 deselected in 471.31s**. A real model-backed Hermes task completed through the worker and its result was persisted.
- User-reported sequential Hermes session continuity with `FRANKENSTEIN_REAL_HARNESS_SESSION_INTEGRATION=1`: `test_worker_reuses_real_harness_session_across_sequential_tasks` — **1 passed, 16 deselected in 716.81s**. The worker reused the native Hermes session across sequential tasks.
- These are target-machine results reported from the user's Windows environment; they are not included in hosted CI totals. The tests used the live integration fixture's isolated schema and did not establish that the managed PostgreSQL cluster can be automatically restarted from a stopped state.
- The separate M31 detached-supervisor worker-kill/replacement acceptance remains covered by the 2026-12-23 target-Windows Hermes and OMP results recorded in `docs/architecture/WINDOWS_SUPERVISOR_BOOTSTRAP.md`; it was not rerun as part of this milestone.
- **Phase 7 experiment status: partially executed, not complete.** The prior Hermes/OMP experiment did execute real model-backed runs. In `phase7-hermes-omp-001`, the operator-workflow Hermes baseline completed, the OMP candidate was run against an incorrect model fingerprint, and the architecture-audit Hermes baseline timed out. In `phase7-hermes-omp-002`, the OMP candidate was corrected to route fingerprint `385ca0c2…`; the operator-workflow Hermes baseline and OMP candidate both completed. The architecture-audit Hermes baseline failed and was reconciled after native PID absence. The remaining nine runs could not be reserved because the experiment's immutable `max_runs=12` budget was insufficient. The first experiment retains stale OMP fingerprint `04f3f16f…`. Therefore, two paired operator-workflow runs completed, but the six-workload comparison, full telemetry, and human review did not. Create a fresh experiment with a sufficient immutable run budget and the corrected route fingerprint before continuing; do not treat the partial runs as benchmark acceptance or promote routing.


## M39 — Dispatch-time Context Engine activation (hosted CI passed; target-Windows provider acceptance pending)

- Fixed the worker-to-context integration boundary: the worker supplies the
  persisted execution attempt to context preparation while retaining
  compatibility with existing custom context-builder signatures.
- Normal worker and task-preparation requests now carry an execution role
  (when assigned), model constraints, and an enforced context token budget.
  Verified model context-window and maximum-output limits now flow from model
  discovery through routing into the queued attempt. The budget subtracts
  output and harness reserves, or uses a configurable 16,000-token default
  when model context metadata is unavailable.
- Project retrieval now promotes safe backticked repository paths and
  code-like symbol references from the task into bounded repository and local
  code-intelligence retrieval. Ordinary prose does not trigger code indexing.
- Hindsight is configured automatically and resolves
  `project-<stable-project-id>` by default, with optional explicit per-project
  overrides. Its read-only authorization scope is granted only to that
  project's resolved bank. OpenWiki is auto-discovered from local package/Node
  installation. Neither needs a separate ENABLED flag. Unavailable local
  providers produce diagnostics and do not block Frankenstein startup or task
  execution.
- The execution coordinator validates and persists content-free context
  telemetry on the queued attempt before native dispatch: budget/estimated
  tokens, omission/compression counts, repository retrieval counts/bytes,
  cache metrics, and provider status/admission counts. Unknown or malformed
  fields are discarded; retrieved content is never persisted in telemetry.
- Added regression tests for attempt propagation, backwards-compatible
  context builders, budget derivation and invalid budget handling, and
  automatic repository path/symbol retrieval.
- **Verification status:** exact-head hosted Windows CI passed on Python 3.12
  and 3.13: 2,833 passed and 55 skipped on each runtime in [run
  #52216637040](https://github.com/Macilvoy/frankenstein/actions/runs/52216637040);
  Windows acceptance-script syntax validation also passed. Target-Windows checks against the
  configured Hindsight bank and populated OpenWiki project remain pending.
  No local machine tests are claimed from this environment.


## M40 — Session-scoped local context provider lifecycle

- The worker startup gate now activates configured Context Engine providers after required database services are ready.
- OpenWiki uses one persistent Node bridge per application session. The bridge imports its retrieval module once and handles serialized JSONL requests across tasks; application shutdown closes only the child process it started.
- Hindsight is registered as an optional, explicitly installed Python integration in Frankenstein's isolated environment. When configured, the provider reuses a healthy local endpoint or starts the managed executable on a dedicated loopback endpoint and waits for API readiness.
- Hindsight's managed process receives an isolated Windows profile/data home under the Frankenstein LocalAppData data directory; no other project's environment or data directory is used.
- Automatic Hindsight startup uses only the Frankenstein-managed executable or an explicit override; it never searches ambient PATH.
- Reuse of an existing Hindsight endpoint is opt-in and requires `FRANKENSTEIN_HINDSIGHT_URL`; the default loopback port is reserved for Frankenstein-managed startup.
- Context Engine shutdown closes provider-owned processes. Existing user-owned Hindsight services are never stopped, and are reused only when `FRANKENSTEIN_HINDSIGHT_URL` explicitly configures the endpoint.
- Added provider lifecycle regression tests and operator documentation in `docs/operations/LOCAL_CONTEXT_SERVICES.md`.
- **Verification status:** exact-head hosted Windows CI passed on Python 3.12
  and 3.13: 2,833 passed and 55 skipped on each runtime in [run
  #52216637040](https://github.com/Macilvoy/frankenstein/actions/runs/52216637040).
  Target-Windows acceptance against the user's Hindsight bank and populated OpenWiki project
  remains pending. No local machine tests are claimed.


## M41 — Optional Context Engine startup isolation (complete; Windows CI passed, 2026-12-29)

- Hardened the application boundary around Context Engine provider activation. Unexpected startup exceptions from built-in or injected Context Engine implementations are converted into a type-only application diagnostic instead of aborting worker creation.
- The one-time startup-attempt flag is set before provider code runs, preventing a partial provider activation from being repeated after a later provider fails.
- Required context sources remain fail-closed at task retrieval; this change only prevents optional provider startup from blocking unrelated worker work.
- Added a regression test that injects a failing Context Engine startup hook and verifies worker-service construction still succeeds, the provider is not started twice, and exception text is not exposed.
- Updated the local context operations guide with the optional-provider startup contract.
- Exact-head Windows CI run [#52412921743](https://github.com/Macilvoy/frankenstein/actions/runs/52412921743) passed on Python 3.12 and 3.13.



## M42 — Read-only managed-service inspection (implementation and target-Windows smoke test complete, 2026-12-29)

- Routed `frank services list` through the lightweight read-only Environment Manager path, alongside `doctor` and environment inspect/plan. Listing services no longer constructs the full application runtime or activates PostgreSQL as a side effect.
- Added a CLI regression test proving service listing inspects the service, closes the Environment Manager, reports ownership/readiness diagnostics, and never invokes application bootstrap.
- Exact-head Windows CI for PR #67 passed on Python 3.12 and 3.13; the change was merged to `main` as `aa75ba8ebfc231952bacc01d7d30fc38a3499f58`.
- Target-Windows smoke test reported by the user on 2026-12-29: `frank services list` completed and reported `postgresql: ready [frankenstein_managed; healthy]`, with the managed-cluster readiness diagnostic. The existing PostgreSQL process was reused and was not restarted.
- This verifies read-only service inspection and current-cluster health. It does not claim stopped-cluster activation, stale-PID recovery, or Hindsight/OpenWiki provider retrieval acceptance.


## M43 — Project management CLI and automatic checkout registration (implementation complete; Windows CI passed, 2026-12-29)

- Added `frank project create`: creates a project manifest, starter executor role, and safety-baseline resource lock, then calls `ProjectLocationRegistry.create_project()` so metadata creation and checkout registration are one rollback-safe operation.
- Added `frank project register` for existing manifests and `frank project list` for local registry inspection. Project commands run without bootstrapping the full application or PostgreSQL.
- New checkout directories are created only at the requested leaf path; existing checkout contents are preserved. A failed creation removes only metadata created by the registry operation and a newly created empty leaf directory.
- Added CLI regression coverage and documented the command, options, defaults, and limitations in the README and `docs/operations/PROJECT_MANAGEMENT.md`.
- Merged PR #69 as `42fc31c17d85c41d32dfc548224f5d404273d89c`.
- Exact-head Windows CI run [#52562720522](https://github.com/Macilvoy/frankenstein/actions/runs/52562720522), attempt 2: Python 3.12 and 3.13 each passed **2,965 tests, 62 skipped**, and the native AppContainer profile-path acceptance passed on both. The first attempt had one non-reproducing Python 3.13 failure in the existing concurrent credential-audit append test; the failed job passed on rerun.
- Target-machine smoke test reported by the user on 2026-12-29: `frank project create .\\my-project --id my-project --name "My Project" --type python --harness hermes` succeeded, returned checkout location ID `9369d5ec-afcc-4d32-bd8a-94be1f60d0d1`, and `frank project list` showed both the existing `frankenstein` checkout and the new `my-project` checkout. Automatic registration is therefore verified on the target Windows machine.


## M44 — Target-Windows PostgreSQL startup idempotency (verified, 2026-12-29)

- User-reported target-machine command: `\.venv\Scripts\frank.exe services start postgresql`.
- Output: `postgresql: ready (healthy)` followed by `Service already healthy.`
- This confirms the service-start operation recognizes and reuses the already healthy managed PostgreSQL instance instead of attempting a redundant restart.
- Together with the prior `services list` smoke test, read-only health inspection and idempotent start against an already-running cluster are verified on the target Windows machine.
- Clean stopped-cluster startup and stale-PID recovery remain separate acceptance cases; this test did not exercise either.


## M45 — Context-provider retrieval admission coverage (implementation added; target-Windows acceptance pending, 2026-12-29)

- Added an end-to-end Context Engine unit test with source-grounded Hindsight and OpenWiki provider records.
- The test verifies that memory retrieval is authorized by the project's read-only `memory:read` scope, OpenWiki retrieval uses the verified project runtime (not the generic provider method), and both records are admitted with their external-record and checkout provenance intact.
- Both sources are marked required; the test confirms successful provider diagnostics and a satisfied required-provider contract.
- This closes a gap in automated coverage between provider startup/lifecycle tests and Context Engine record admission. It uses deterministic provider doubles and does not claim live Hindsight API or installed OpenWiki acceptance.
- Target-Windows live retrieval against the configured Hindsight service and the project's populated OpenWiki wiki remains pending.


## M46 — Read-only target-machine context-provider acceptance tool (implementation added; live verification pending, 2026-12-29)

- Added `scripts/accept_context_providers.py` and `docs/operations/CONTEXT_PROVIDER_ACCEPTANCE.md`.
- The script activates the normal Context Engine providers, builds a request against a verified registered project checkout, and reports provider diagnostics plus the actual Hindsight/OpenWiki records admitted into context.
- Hindsight uses the project's deterministic bank and read-only `memory:read` authorization. OpenWiki uses verified-checkout retrieval. The script performs no Hindsight writes, wiki generation, worker dispatch, or routing changes; it closes only processes started by the application.
- A successful result requires at least one admitted record from each provider and satisfied required-source checks. This distinguishes useful retrieval from process readiness.
- The script is designed for one target-machine run; Hindsight recall can still be slow depending on the local model endpoint. Live target-Windows execution remains pending.
