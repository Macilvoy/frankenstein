# Frankenstein

**An efficiency-first, local-first AI orchestration platform designed to make working with AI simpler.**

Frankenstein coordinates AI models, coding harnesses, tools, project knowledge, and development workflows through one configurable system. It handles the technical complexity of choosing capabilities, assembling context, coordinating execution, validating results, and escalating work so users can focus on ideas and outcomes.

## Product philosophy

Frankenstein has two primary objectives:

1. **Efficiency:** maximize useful, successful work per unit of tokens, time, compute, and cost. Minimize redundant work, unnecessary external calls, avoidable rework, and user effort.
2. **Simplification:** hide technical orchestration complexity behind a coherent system. Users should focus on what they want to accomplish rather than manually selecting models, harnesses, tools, context, or workflows.

Efficiency never overrides correctness, reliability, security, or task completeness. These are non-negotiable constraints.

Routine technical decisions should be automated where safe. Sensitive, destructive, financial, privacy-impacting, or otherwise consequential actions remain subject to explicit authorization.

## Core architecture

Frankenstein owns orchestration and coordination. Existing AI harnesses retain their native agent execution loops.

Frankenstein is responsible for task lifecycle, role assignment, model and harness routing, context orchestration, delegation, result collection, validation coordination, retries, escalation, permissions, and usage measurement.

Harnesses remain responsible for their native agent loops, tools, and session behavior. Direct model execution is also supported when a full harness is unnecessary.

## User interfaces

Frankenstein currently supports its standalone CLI and an explicitly
started, authenticated IPv4-loopback HTTP Control interface with a
dependency-free local operator dashboard. The HTTP listener is opt-in and
requires a deployment-provided bearer token; it never binds to a LAN or
wildcard address. All interfaces reuse the transport-neutral Control API,
trusted process identity, and authoritative application state rather than
introducing parallel business logic.

The dashboard supports bounded task discovery, task submission, explicit
analysis/approval/preparation, task inspection, progress and event history,
persisted results and artifact metadata, and version-checked cancellation.
It also supports redacted project inspection and project-to-task context selection,
on-demand verified harness/model discovery, and read-only evaluation evidence
including paired comparisons, bootstrap uncertainty, human quality reviews,
decisions, and promotion/rollback history. The overview refreshes automatically
and surfaces warnings from available task, operation, approval, worker, and service
sources. Task creation persists intent only; preparation queues a verified
attempt and does not dispatch a harness. All mutations pass through the authenticated
Control API and require explicit confirmation.

Background execution is independent of either interface. Closing the
CLI terminal must not implicitly stop running tasks.

## Automatic environment management

Frankenstein is designed to discover and prepare compatible dependencies
and supporting services automatically. It reuses suitable installations,
installs missing requirements when permitted, manages isolated runtimes,
and starts services when needed.

Environment changes must be compatibility-aware and non-destructive.
User-owned software and configuration must not be silently overwritten
or upgraded.

See the architecture documents:

- `docs/architecture/DASHBOARD_PRODUCT_SPEC.md`
- `docs/architecture/CONTROL_PLANE_AND_INTERFACES.md`
- `docs/CONTROL_CLI_OPERATIONS.md`
- `docs/architecture/ENVIRONMENT_AND_RUNTIME_MANAGEMENT.md`
- `docs/architecture/MODEL_AND_HARNESS_ROUTING.md`
- `docs/architecture/WORKFLOW_EVALUATION_AND_EXPERIMENTATION.md`
- `docs/operations/HARNESS_REQUEST_DELIVERY.md`
- `docs/operations/LOCAL_MODEL_CREDENTIAL.md`
- `docs/operations/PROJECT_MANAGEMENT.md`


## Core principles

- Local-first execution; use hosted models when justified by capability, quality, availability, or task requirements.
- Model-independent and harness-independent architecture.
- Role-based execution with capability-aware routing.
- Isolated projects with stable identities and independently managed resources.
- Progressive, task-aware context assembly.
- Default-enabled, quality-controlled context optimization and compression.
- Evidence-based execution, validation, and optimization.
- Explicit authorization and secure credential handling.
- Reuse proven ecosystem capabilities rather than unnecessarily rebuilding them.
- Measure total task efficiency, not prompt token count alone.
- Preserve fallbacks and recoverability when integrations are unavailable or unsuitable.

## Context optimization

Context optimization is a normal part of execution, not an emergency measure used only when a context window is nearly full.

It has three complementary layers:

- **Lossless optimization:** always applied where safe, including deduplication, normalization, and removal of irrelevant metadata.
- **Structural compression:** part of normal context assembly, using summaries, references, selective retrieval, and progressive disclosure.
- **Semantic compression:** enabled by default with conservative, task-aware settings and quality controls.

Compression must preserve task requirements, exact identifiers, code semantics, schemas, security constraints, and source traceability. The system must be able to retrieve original material, restore omitted information, or reduce compression when confidence or validation is insufficient. No universal compression ratio is assumed.

## Ecosystem and compatibility

The active harness integrations are:

- Codex — implemented and live end-to-end validated.
- Hermes — implemented and live coordinator validated.
- Oh My Pi (OMP) — implemented and live coordinator validated.

Claude Code, Pi, Antigravity, and Mistral Vibe are deferred compatibility targets, not active implementation work. ChatGPT is not an active adapter target. OpenCode is excluded.

The default Hermes and OMP adapters use one-shot native CLI processes; their normal local execution does not depend on detached supervision. An optional, explicitly composed execution provider can support durable process recovery. The optional Windows detached-supervisor provider remains opt-in, but its native worker-kill/replacement acceptance passed on the target machine for both Hermes/Qwen4 and OMP/Qwen4, including reattachment, durable output continuity, terminal task/attempt finalization, terminal acknowledgement, and no redispatch. Recovery is never inferred for adapters that do not declare the required capability.

The broader ecosystem includes RTK, Caveman, LLMLingua, Repomix, TokenSave,
Hindsight, OpenWiki, BMAD-METHOD, Instructify, OpenSpec, and shared agent
skills. Local Hindsight and OpenWiki providers are auto-discovered and used for
project-scoped context retrieval. Hindsight resolves
`project-<stable-project-id>` by default, with optional per-project bank
overrides. Unavailable providers are diagnostic rather than startup blockers. Their
roles, overlap, security boundaries, and validation status are documented
separately.

## Development status

Frankenstein has established foundations for project configuration and runtime, project registration and checkout locations, versioned resources, resource composition and lifecycle, and credential-management infrastructure.

Phase 4 Context Engine foundations are complete, and M39 activates role/model-aware dispatch-time context preparation, task-derived repository/code retrieval, local Hindsight/OpenWiki discovery, token budgeting, and content-free context telemetry. Phase 5 has a substantial operational orchestration baseline, including durable task submission and lookup, typed task analysis, explicit approval, verified target discovery, planning/routing constraints, trusted project-context checks, atomic READY preparation, default approved-task request construction, a reusable worker service, and a foreground signal-aware worker host. The worker CLI loads a strict deployment-owned task authorization policy; missing or unclassified requirements fail closed. Task-scoped durable execution-authorization approval, rejection, revocation, and event-history controls are implemented. The foreground worker and optional same-user Windows Task Scheduler integration are implemented and target-machine verified; external identity attestation and broader production-readiness validation remain outstanding.

Phase 6 has three implemented adapters: Codex, Hermes, and Oh My Pi (OMP). Codex model/provider discovery and local context-window enrichment are implemented; live adapter validation levels and limitations are documented in the roadmap. Managed credential delivery is deliberately disabled pending a trusted, model-isolated broker.

Project/resource and credential foundations are substantially implemented, but some lifecycle, retention, deployment integration, and real harness output-security verification remain open. Phase 7 now includes versioned workload/metric contracts, bounded paired execution, PostgreSQL experiment/sample storage, durable run reservations and native-attempt records, isolated executable fixtures, foreground Hermes/OMP evaluation execution, deterministic and human quality evidence, paired-bootstrap uncertainty, persisted regression decisions, and fingerprint-pinned routing promotion/rollback. The complete Windows pytest suite passed in GitHub Actions on both Python 3.12 and 3.13 (run [#100](https://github.com/Macilvoy/frankenstein/actions/runs/51800271803)). That suite does not replace live PostgreSQL integration or target-machine model-backed benchmark execution. Measured token/resource/TTFT baselines, complete adapter-reported cost telemetry, real-world workload evidence, and broader production-readiness validation remain outstanding.

Deterministic integration coverage is complemented by opt-in live PostgreSQL worker-dispatch tests and target-Windows native harness verification. Both Hermes and OMP have completed real worker-dispatched tasks with persisted results. The optional Windows detached-supervisor worker-kill/replacement acceptance has passed for both Hermes and OMP, including reattachment, durable output continuity, terminal task/attempt finalization, terminal acknowledgement, and no redispatch. On 2026-12-28, target-Windows live PostgreSQL integration also passed 14 tests (1 skipped, 2 deselected); separate real Hermes worker execution/result-persistence and sequential session-reuse checks each passed. These local results are not part of hosted CI. PostgreSQL stopped-cluster auto-start/stale-PID recovery and Phase 7 human-reviewed quality/telemetry acceptance remain distinct open checks. The latest complete Windows pytest suite passed on Python 3.12 and 3.13 (2,833 passed, 55 skipped on each; [run #52216637040](https://github.com/Macilvoy/frankenstein/actions/runs/52216637040)). Live PostgreSQL integration and model-backed evaluation benchmarks remain separate target-machine checks. See [Independent Worker Service](docs/architecture/INDEPENDENT_WORKER_SERVICE.md) for the exact scope of each check. External identity attestation and broader production-readiness validation remain outstanding.

See [ARCHITECTURE.md](ARCHITECTURE.md), [ROADMAP.md](ROADMAP.md), and the detailed specifications under [docs/architecture](docs/architecture).

## Development setup

Requires Python 3.12 or newer.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
python -m pytest -q
```

After the editable install, the initial terminal control interface is available as:

```powershell
frank
frank status
frank doctor
frank services list
frank services start postgresql
frank project create .\my-project --id my-project --name "My Project" --type python --harness hermes
frank project list
frank project register .\existing-project
frank control operations list
frank control operations get OPERATION_ID
frank control operations events OPERATION_ID --after-sequence 0
frank control operations reconnect OPERATION_ID
frank control operations cancel OPERATION_ID --confirm
frank control operations reconcile OPERATION_ID --confirm
```

Running `frank` opens the interactive prompt. The CLI supports service inspection and lifecycle controls, persisted
task submission and lookup, verified target discovery, and explicit
human-approved task preparation:

```powershell
frank task targets
frank task prepare TASK_ID --approved-by OPERATOR --task-type implementation --require-capability coding --acceptance-criteria "Tests pass"
frank task show TASK_ID
frank task events TASK_ID
frank task authorize approve TASK_ID --approved-by OPERATOR --reason "Reviewed policy request"
frank task authorize reject TASK_ID --rejected-by OPERATOR --reason "Not authorized"
frank task authorize revoke TASK_ID --revoked-by OPERATOR --reason "Authorization withdrawn"
```

A foreground worker host is also available:

```powershell
frank worker run --worker-id frankenstein-worker-01 --authorization-policy config/task-authorization-policy.json
```

It handles Ctrl+C / SIGTERM and drains supervised executions before exiting.
The policy file is deployment-owned and binds the configured worker identity
to the supplied `--worker-id`. Start from
`config/task-authorization-policy.example.json`, copy it to
`config/task-authorization-policy.json`, and edit the worker identity and
requirement classifications. Protect the file and its parent directories
with restrictive filesystem ACLs. Unclassified requirements remain UNKNOWN
and block dispatch; the example file is not active by default.

Submission creates a durable task record. Preparation performs explicit
analysis, approval, verified route selection, trusted project/checkout
validation, and atomic READY queue preparation. It does **not** dispatch a
harness or authorize execution. See
[`TASK_PREPARATION_WORKFLOW.md`](docs/architecture/TASK_PREPARATION_WORKFLOW.md)
for configuration and limitations.
When local orchestration database and credential configuration is present,
CLI startup uses the shared application lifecycle to start and verify
PostgreSQL. Without that configuration it opens in infrastructure/diagnostic
mode and task operations remain unavailable.

Durable Control operation commands require configured PostgreSQL and the
Windows process-token identity adapter. Read/inspection commands are
available through the shared Control API; cancellation and evidence-based
reconciliation require explicit `--confirm`. Cancellation only applies to
queued operations. Reconciliation observes authoritative service/integration
state and never replays the original side effect. The process-token identity
represents the current Windows process account, not interactive
re-authentication.

The local browser dashboard is a first-class product surface. M35.1–M35.6 are implemented and accepted: the responsive operator workspace covers tasks, projects, workers, services, verified harness/model capability discovery, approvals, and read-only evaluation evidence. Playwright browser acceptance passed on the target Windows machine, and the full Windows CI regression suite passed on Python 3.12 and 3.13. See [ROADMAP.md](ROADMAP.md) for the exact target-machine and CI evidence. All development and validation scope remains within Frankenstein.

An optional local HTTP interface and browser dashboard are also available.
Start them explicitly from PowerShell with a locally generated URL-safe
bearer token:

```powershell
$env:FRANKENSTEIN_CONTROL_HTTP_TOKEN = "<local-secret>"
frank control serve --port 8765
```

Open `http://127.0.0.1:8765/`. The listener binds only to IPv4 loopback,
does not start automatically, and reuses the shared Control API and Windows
process-token authorization. The dashboard provides a responsive workspace with an overview,
navigation, durable operation inspection, event history/live streaming, queued
cancellation, task lookup/progress/events, project registry inspection, worker
health snapshots, service/environment inspection, task submission and
preparation, verified harness/model inventory, persisted task results and
artifact metadata, read-only evaluation evidence, in-memory bearer-token
rotation, and an authenticated pending-approval queue with evidence-backed
approve/reject actions. The overview composes authorized reads and preserves
unknown/unavailable states rather than inventing health or metrics. Mutations
use the shared Control API, authorization policy, explicit confirmation, and
version checks; preparation queues work but does not dispatch a harness.
Update the launching environment secret before restarting after a rotation. See
[`DASHBOARD_PRODUCT_SPEC.md`](docs/architecture/DASHBOARD_PRODUCT_SPEC.md)
and [`CONTROL_CLI_OPERATIONS.md`](docs/CONTROL_CLI_OPERATIONS.md).

Persisted workflow evaluation experiments can be inspected and compared through the CLI:

```powershell
frank evaluation fixtures fingerprints --directory .\evaluation-fixtures
frank evaluation routes fingerprints --routes .\evaluation-routes.json
frank evaluation experiments create .\experiments\context-routing.json
frank evaluation experiments run EXPERIMENT_ID --fixtures .\evaluation-fixtures --routes .\evaluation-routes.json
frank evaluation experiments list
frank evaluation experiments get EXPERIMENT_ID
frank evaluation experiments samples EXPERIMENT_ID --variant candidate
frank evaluation experiments reviews EXPERIMENT_ID --run-id RUN_ID
frank evaluation experiments review EXPERIMENT_ID RUN_ID --criteria-file review.json --confirm
frank evaluation experiments compare EXPERIMENT_ID --variant candidate --quality-source latest-human
frank evaluation experiments evaluate EXPERIMENT_ID --variant candidate --quality-source latest-human
frank evaluation experiments feedback EXPERIMENT_ID --variant candidate --routes .\\evaluation-routes.json --quality-source latest-human --write-profile .\\candidate-profile.json
frank evaluation experiments promote EXPERIMENT_ID --decision-id DECISION_ID --variant candidate --activate-routing --profile-file .\\candidate-profile.json --confirm
frank task prepare TASK_ID --approved-by operator --use-promoted-routes
frank evaluation experiments runs EXPERIMENT_ID
frank evaluation experiments native-attempt EXPERIMENT_ID RUN_ID
frank evaluation experiments reconcile-run EXPERIMENT_ID RUN_ID --confirm
frank evaluation experiments uncertainty EXPERIMENT_ID --variant candidate
frank evaluation experiments rollback EXPERIMENT_ID PROMOTION_ID --reason "Regression observed" --confirm
```

Experiment definitions, run reservations, terminal run states, decision records,
promotion/rollback audit, and structured metric samples are stored in PostgreSQL
after migrations 017–021 are applied. Runs are reserved before execution;
interrupted runs remain visible and consume the run budget. Paired-bootstrap
uncertainty reports are deterministic and descriptive, not proof of causality.
Promotion records require an accepted decision and the exact pinned variant
fingerprint, unless an operator supplies an eligible profile with --activate-routing and
--confirm. Active profiles are applied only when task preparation explicitly
uses --use-promoted-routes. Rollback removes the active profile from subsequent
opted-in preparations. The feedback command emits a candidate only when paired
decisions, quality, duration, and cost measurements are complete. Append-only human quality
reviews can be recorded against completed runs and their pinned workload
criteria without copying raw execution output. An isolated local fixture
registry loads prompt/context material with strict path and size checks, keeps
it out of PostgreSQL, and supplies paired fixture selection to the foreground
Hermes/OMP executor. Native routes and fixture contents are SHA-256 pinned;
route drift is rejected before dispatch. Local project repository metadata
can only be sent to local routes. Human reviews are append-only, and comparisons
can explicitly select the latest review without silently falling back to
automated scores. The live executor records durable native execution identity, duration, and outcome; token,
resource, and TTFT values remain unknown until adapters provide verified
measurements. Cost remains unknown unless an adapter provides it or a per-run estimate is explicitly pinned in the route file. Routing feedback/promotion requires complete cost coverage; add `estimated_cost_usd_per_run` to every route when using the route-file estimate path. An unresolved prior run blocks further dispatch; inspect it and
only reconcile after independently confirming that its native process has stopped. No test or native benchmark result is claimed until it is run.

Run validation relevant to the files changed. Report actual command results; never infer or claim tests passed without executing them.


Worker status and failure diagnosis are available without starting the
application runtime:

```powershell
frank worker status --worker-id frankenstein-worker-01
frank worker diagnose --worker-id frankenstein-worker-01
frank worker diagnose --worker-id frankenstein-worker-01 --json
```

The status view separates worker-process liveness from service state and
reports recovery outcomes, retained recovery reasons, and active-session
health classifications when available. It gives a safe next-step suggestion;
it never performs recovery or authorizes killing/redispatching native work.


Graceful worker shutdown can optionally wait for verified completion:

```powershell
frank worker stop --worker-id frankenstein-worker-01 --wait
frank worker stop --worker-id frankenstein-worker-01 --wait --timeout 120 --poll-interval 1
```

The wait mode succeeds only after the worker publishes `state=stopped`,
`can_exit=true`, and its process is no longer alive. A timeout, stale record,
missing record, failed service, or unclean process exit returns a failure.
The command never force-kills the worker or native harness executions.


Scheduled worker startup can optionally wait for actual readiness:

```powershell
frank worker start --worker-id frankenstein-worker-01 --wait
frank worker start --worker-id frankenstein-worker-01 --wait --timeout 120 --poll-interval 1
```

The default start remains non-blocking. Wait mode succeeds only when the
worker publishes a fresh heartbeat, a live process, service state `running`,
and `ready=true`. Timeout or an unhealthy startup returns a nonzero exit
code; it does not stop or kill the scheduled worker.


## Local context provider lifecycle

Worker startup now activates configured local context providers alongside the
required local database. Hindsight is installed explicitly into a
Frankenstein-owned Python environment, then automatically started on the
dedicated loopback endpoint when available. OpenWiki starts one reusable Node
bridge per application session instead of spawning a process for every task.
Only processes started by Frankenstein are stopped at application shutdown;
a healthy user-owned Hindsight endpoint is reused only when
`FRANKENSTEIN_HINDSIGHT_URL` explicitly configures it. See
[Local context provider lifecycle](docs/operations/LOCAL_CONTEXT_SERVICES.md).

## Managed PostgreSQL activation

When database orchestration is configured, CLI application activation checks the Frankenstein-managed PostgreSQL cluster, starts it if it is stopped, and verifies readiness before continuing. A healthy instance is reused. A stale PID file is removed automatically only after Frankenstein proves its PID is absent, its data-directory/port identity matches, and the port is free. Ambiguous states fail closed; Frankenstein never kills processes or launches a competing server. Installation, cluster initialization, credentials, and migrations remain separate. See [PostgreSQL activation](docs/operations/POSTGRESQL_ACTIVATION.md).
