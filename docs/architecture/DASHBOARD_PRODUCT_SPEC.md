# Dashboard product specification

## Product position

The Frankenstein browser dashboard is a first-class local product interface alongside the CLI. It is intended to make routine orchestration understandable and operable through a visual workspace, not merely expose diagnostic JSON. The CLI remains a complete operator interface; the dashboard must use the same application services, Control API contracts, authorization policy, and durable state rather than implementing parallel business logic.

The dashboard is served by the local Control HTTP server. It remains loopback-only, dependency-free by default, and self-contained. No hosted backend, external asset CDN, telemetry, paid service, or browser persistence of bearer credentials is required or permitted by this design.

## Primary operator journeys

1. **Connect and understand system state** — start the local Control server, authenticate with the deployment-provided bearer token, and see a clear summary of task activity, approvals, worker health, managed services, and connectivity. Distinguish unavailable or unknown information from healthy/zero values.
2. **Find and follow a task** — search/filter tasks, open a task, understand its request and lifecycle, inspect progress and ordered events, follow native execution/attempt identity when authorized, and inspect the final result and artifact references.
3. **Prepare and authorize work** — create/submit a task, review its preparation and route, inspect authorization requirements, and perform explicitly confirmed approval/authorization actions. The UI must surface stale versions and policy-context conflicts rather than silently retrying.
4. **Operate execution** — inspect workers, harness/model capability and route evidence, service state, and environment diagnostics; invoke only operations supported by the shared API and permitted by the configured authorizer.
5. **Review projects** — browse registered projects and inspect safe metadata without exposing sensitive paths, credentials, or unrelated filesystem contents.
6. **Evaluate changes** — inspect persisted experiment definitions, pinned workload and route provenance, samples, quality reviews, uncertainty, decisions, and promotion/rollback history. Review is read-only unless a separate explicit confirmed action is available.
7. **Recover safely** — reconnect after a network interruption, resume event inspection from a durable cursor, understand unresolved operations, and use explicit reconciliation only after authoritative state is verified.

## Information architecture

- **Overview:** system connection, task-state summary, recent activity, pending approvals, worker/service health, and actionable warnings.
- **Tasks:** searchable/filterable task list and task detail workspace with progress, attempts, event timeline, result, and safe actions.
- **Approvals:** pending queue with task version, requirements, policy evidence, and explicit approve/reject review.
- **Projects:** registered project list and redacted project detail.
- **Execution:** workers, harness/model availability, route/capability evidence, and execution history.
- **Environment:** managed services, integration state, and diagnostic inspection.
- **Evaluation:** experiments, paired samples, quality reviews, uncertainty, decisions, and promotion/rollback audit.
- **Settings and security:** connection state, token rotation, listener/security information, and operator guidance.

Navigation may be adapted during implementation, but these operator capabilities and journeys are the acceptance baseline.

## Current Control API capability map

| Dashboard capability | Current command/transport | Current state |
|---|---|---|
| Operation list/detail/events/reconnect | `operations.list`, `operations.get`, `operations.events`, `operations.reconnect` and SSE | Available |
| Queued operation cancellation / reconciliation | `operations.cancel`, `operations.reconcile` | Available with explicit confirmation and authorization |
| Task discovery/detail/progress/events | `tasks.list`, `tasks.get`, `tasks.progress`, `tasks.events` | Available; bounded newest-first listing is project-authorized and supports state filtering |
| Pending approval queue and decisions | `tasks.approvals.list`, `tasks.approve`, `tasks.reject` | Available with trusted identity, policy evidence, version checks, and confirmation |
| Project list/detail and task context handoff | `projects.list`, `projects.get` | Available; detail is redacted and a registered project can be selected as the next task's project context |
| Worker health | `workers.status` | Available through injected provider; unknown/unavailable must remain explicit |
| Services and environment | `services.list`, `services.inspect`, `environment.inspect` | Read operations available |
| Service lifecycle/recovery | `services.start`, `services.stop`, `services.recover` | Shared API operation; explicit authorization/confirmation required |
| Integration installation | `integrations.install` | Shared API operation; explicit authorization/confirmation required |
| Task submission and preparation | `tasks.submit`, `tasks.prepare` | Available with configured authorization and explicit confirmation; preparation uses the shared `TaskPreparationCoordinator`, records analysis and reviewer approval, and queues a verified attempt without dispatching a harness |
| Task cancellation | `tasks.cancel` | Available with explicit confirmation, authenticated actor, and expected-version conflict protection |
| Task results and artifact references | `tasks.results`, `tasks.artifacts.list` | Available after task-scope authorization; artifact paths remain redacted |
| Verified harness/model capability inventory | `capabilities.discover` | Available on explicit request; reports verified targets, availability inspections, and discovery diagnostics without inventing compatibility |
| Evaluation experiments, samples, comparisons, uncertainty, reviews, decisions, and promotions | `evaluation.experiments.list`, `evaluation.experiments.get` | Available as bounded read-only evidence; decisions and promotion/rollback records are displayed without dashboard mutation |
| Dashboard overview aggregates and actionable warnings | `tasks.list`, `operations.list`, `tasks.approvals.list`, `projects.list`, `services.list`, optional `workers.status` | Composed from bounded reads and refreshed every 30 seconds; task counts describe the newest 200 tasks, not an unbounded lifetime total; source failures, failed work, pending approvals, degraded services, and unknown worker health are surfaced explicitly |

This table is an implementation constraint: a UI control is only functional when its command/service contract exists and is covered by tests. Missing capabilities must be implemented in the shared application/Control API first, with authorization and durable-state semantics preserved. Task submission persists intent only. Preparation uses the same explicit analyzer, planning configuration, capability discovery, reviewer approval, and orchestration coordinator as the CLI; it does not dispatch a harness. Cancellation is a version-checked state transition, not an untracked browser-side flag. Evaluation views are read-only and use persisted deterministic metrics, human reviews, paired comparisons, bootstrap uncertainty, and audit records; no route is promoted or rolled back from the dashboard.

## Interaction, accessibility, and visual requirements

- Responsive layouts must preserve critical data and actions on desktop, tablet, and narrow screens; never hide important table columns as the only mobile strategy.
- Support keyboard-only navigation, visible focus, semantic headings/landmarks, explicit form labels, and status announcements.
- Provide consistent loading, empty, stale, disconnected, unauthorized, partial-failure, and retry states.
- Use readable structured tables and detail panels; raw JSON is a deliberate expandable diagnostic view, not the primary presentation.
- Show timestamps with a consistent local-time display and an unambiguous full timestamp on demand. Keep IDs copyable and visually secondary.
- Use text-safe DOM APIs for untrusted values; never interpolate task, project, event, or model data into HTML.
- Confirm consequential actions with clear target, effect, and irreversible/limited scope. Never infer operator identity from browser-supplied fields.
- Preserve bearer-token memory-only handling, loopback-only binding, CSP, request limits, and no-store responses. Do not persist credentials in localStorage, sessionStorage, cookies, URLs, or logs.

## Data integrity and trust

- Unknown measurements remain unknown; zero is only shown when the source measured or asserted zero.
- Separate measured values, explicit operator estimates, and unavailable telemetry.
- Never invent task state, worker health, route capability, model availability, token usage, latency, resource use, or cost.
- Redact secrets and sensitive path-bearing values using the same policy as the Control API.
- Do not let dashboard presentation bypass authorization, version checks, confirmation, quiescence checks, or promotion eligibility.
- The browser is an untrusted client. The server remains authoritative for identity, authorization, validation, and state transitions.

## Acceptance gates

1. Each primary journey has a documented UI-to-service/API mapping and tests.
2. All visible controls perform a real supported action or are clearly marked unavailable; no mock controls.
3. Critical flows are covered through HTTP/API and browser-level or equivalent DOM interaction tests, including failure and stale-state cases.
4. The dashboard is usable without raw JSON knowledge and without relying on the CLI for routine inspection.
5. Target-Windows acceptance verifies the actual local application, database, configured harnesses, and supported browser.
6. Security review covers authentication, loopback/Host validation, CSP, XSS-safe rendering, request limits, redaction, and consequential-action confirmation.

## M35.6 target-Windows acceptance outcome

M35.6 browser and target-machine acceptance completed on 2026-12-25. The
Playwright dashboard suite passed 11 tests against the authenticated loopback
HTTP server using the installed Brave browser. Coverage includes workspace
loading, task submission and inspection, progress/events/results/artifacts,
confirmed preparation and version-checked cancellation, project-to-task
context handoff, XSS-safe rendering, approval policy evidence, and in-memory
token rotation. The live PostgreSQL integration modules passed 30 tests with
3 opt-in skips; real Hermes dispatch with persisted results, sequential native
session reuse, and detached-supervisor worker restart/recovery were then
executed separately and passed. The complete Windows CI suite passed on Python
3.12 and 3.13 in [run #100](https://github.com/Macilvoy/frankenstein/actions/runs/51800271803).

The consolidated PowerShell acceptance script remains the repeatable operator
entrypoint, but the evidence above came from running its relevant gates as
separate commands. Hosted CI uses deterministic browser fixtures and keeps
live PostgreSQL/model execution disabled; those checks are not conflated.

## Explicit non-goals

- A public or remotely hosted multi-tenant web application.
- A second orchestration/business-logic implementation in JavaScript.
- External frontend services, telemetry, paid APIs, or paid hosting.
- Automatic production-route promotion or silent task dispatch from dashboard views.
