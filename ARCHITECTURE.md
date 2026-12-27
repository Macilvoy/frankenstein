# Frankenstein Architecture

## 1. Purpose

Frankenstein is a local-first AI orchestration platform designed to make working with AI simpler, more efficient, and more reliable.

Its purpose is to let users focus on ideas and outcomes rather than technical details. Frankenstein should automatically select and coordinate the models, harnesses, tools, workflows, context, memory, and validation needed to complete a task.

**Efficiency is the primary engineering objective. Simplification is the primary UX objective.** Quality, correctness, reliability, security, and completeness are non-negotiable constraints.

## 2. Architectural priorities

The architecture follows these priorities:

1. **Efficiency:** Minimize total resources required to complete a task: tokens, latency, compute, API cost, external calls, redundant work, rework, and user effort.
2. **Simplification:** Hide unnecessary technical complexity and automate routine decisions.
3. **Quality:** Preserve or improve correctness, completeness, and output quality. Never optimize resource consumption at the expense of acceptable results.
4. **Reliability:** Use validation, bounded retries, recovery, observability, and explicit failure handling.
5. **Security and control:** Enforce authorization, project isolation, credential boundaries, and explicit approval for sensitive or consequential actions.

Optimize total task efficiency, not prompt size in isolation. Useful measurements include success rate, quality, tokens per successful task, latency, compute consumption, API cost, local-versus-cloud usage, compression overhead, and rework.

## 3. High-level architecture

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

Frankenstein currently supports its standalone CLI and an explicitly
started, authenticated HTTP Control interface with a dependency-free local
operator dashboard. The HTTP listener is opt-in and binds only to IPv4
loopback; it requires a deployment-provided bearer token and does not expose
a LAN or wildcard listener. Both interfaces reuse the shared Control API
and application services; neither duplicates orchestration logic or
authoritative state. Frankenstein remains fully operable through the CLI
without a browser, web server, or network listener.

The Environment Manager prepares dependencies and manages supporting
services. It reuses compatible installations and activates services
according to configured needs.

The Control API exposes shared commands, results, events, state,
and authorization without duplicating subsystem business logic.

See:

- `docs/architecture/CONTROL_PLANE_AND_INTERFACES.md`
- `docs/architecture/ENVIRONMENT_AND_RUNTIME_MANAGEMENT.md`

### 3.1 User interfaces and Control API

Frankenstein provides a standalone CLI and an optional local browser
dashboard over the shared application services and transport-neutral
Control API. The dashboard is served by an explicitly started HTTP
transport bound to IPv4 loopback and protected by a deployment-provided
bearer token. It is an operator presentation client, not an independent
orchestration or persistence layer. Both interfaces use the same contracts,
authorization boundary, and authoritative state. The CLI remains fully
supported and does not require the dashboard or HTTP listener.

The CLI is not a dashboard launcher and requires no browser, web server,
or network listener. Closing the CLI must not implicitly interrupt
durable operations or background work.

### 3.2 Environment and Runtime Management

Environment and Runtime Management discovers, installs, configures,
starts, monitors, and maintains required dependencies and services.

It reuses compatible existing installations, avoids unnecessary service
startup, protects user-owned software and configurations, and supports
headless operation.

## 4. Orchestration ownership

Frankenstein owns orchestration:

- Task state and lifecycle.
- Task planning and decomposition.
- Role assignment and coordination.
- Model and harness selection.
- Execution scheduling.
- Retry, recovery, and escalation.
- Result collection and validation.
- Final response and artifact assembly.

External harnesses retain their native execution loops and internal capabilities.

Frankenstein must not unnecessarily reimplement harness internals. It coordinates existing execution systems through adapters and stable contracts.

Direct model-provider execution remains available when a harness is unnecessary or less efficient.

## 5. Context Engine

The Context Engine prepares the information required for each execution.

Its responsibilities include:

- Collecting relevant project, task, and user-provided context.
- Resolving instructions, workflows, skills, and resource dependencies.
- Retrieving relevant files, symbols, documentation, and knowledge.
- Selecting and prioritizing context by task relevance.
- Deduplicating and compressing information.
- Maintaining source references and provenance.
- Enforcing context budgets and model constraints.
- Restoring source information when necessary.
- Preparing context for models, harnesses, and individual agent roles.

Context must be task-specific and progressively assembled. Large, indiscriminate context dumps are not the default.

### 5.1 Context optimization

Context optimization is enabled by default and operates at three levels.

**Lossless optimization — always enabled**

- Deduplication.
- Safe normalization.
- Removal of unnecessary metadata.
- Elimination of repeated or irrelevant formatting.
- Reuse of already available context.

**Structural compression — normal operation**

- Summaries.
- Selective retrieval.
- References instead of repeated content.
- Hierarchical context assembly.
- Reuse of previously prepared context where valid.

**Semantic compression — default enabled**

- Task-aware semantic reduction.
- Conservative prompt compression.
- Removal of low-value information.
- Adaptive compression based on task type, model, budget, and quality evidence.

There is no universal compression ratio. The objective is to reduce total task cost while preserving the information needed for a correct result.

The following information must be protected:

- Safety and policy requirements.
- Explicit task requirements and acceptance criteria.
- Exact code, identifiers, paths, and configuration values when required.
- Schemas, contracts, and structured data.
- Security constraints and authorization boundaries.
- Important caveats, exceptions, and dependencies.

Compression must preserve traceability and allow recovery from original sources. If validation detects lost meaning or reduced quality, the system must restore information or reduce compression.

Avoid overlapping compressors and duplicate retrieval systems unless their combined value is demonstrated.

## 6. Model and Harness Routing

Routing selects the most appropriate execution method for each task or role.

Selection should consider:

- Required capabilities and task complexity.
- Quality and reliability evidence.
- Latency and resource requirements.
- Token and API cost.
- Local execution availability.
- Context-window and tool constraints.
- Harness compatibility and current availability.
- Privacy and security requirements.

Local execution is preferred when it meets task requirements. Cloud execution is available when it provides a meaningful quality or capability advantage.

Escalation should be deliberate and bounded. A more expensive model or remote service should not be selected merely because it is available.

Routing decisions should be observable and explainable without exposing secrets or unnecessary internal complexity.

### 6.1 Harness compatibility baseline

The active, implemented harness integrations are Codex, Hermes, and Oh My Pi (OMP). All three have been live-validated through Frankenstein's execution coordinator.

Claude Code, Pi, Antigravity, and Mistral Vibe remain deferred compatibility targets. ChatGPT is not an active adapter target. OpenCode is excluded.

Compatibility specifications must not be mistaken for implemented or verified adapters.

Each integration must declare its capabilities, requirements, execution behavior, credential handling, limitations, and supported operations.

## 7. Project and Resource Management

Projects provide isolated configuration and execution context.

Core principles:

- Project identity is independent of checkout path.
- Multiple checkouts and worktrees may belong to one logical project.
- Project source remains in its existing location.
- Tasks are pinned to an explicitly resolved project checkout.
- Project configuration is portable.
- Runtime state is stored separately from source.
- Resources are versioned and traceable.
- Resource inheritance and overrides are explicit.
- Project boundaries are enforced across execution, memory, and integrations.

Resources include instructions, workflows, skills, roles, templates, and integration configuration.

The resource system uses explicit precedence and provenance. Implicit merging of conflicting instructions is prohibited.

## 8. Credentials, Security, and Policy

Security is enforced across the entire execution lifecycle.

Core requirements:

- Never store literal secrets in project configuration, resource files, task state, model context, or ordinary logs.
- Use credential references and approved secure providers.
- Resolve credentials immediately before authorized execution.
- Deliver only the credentials required by that execution.
- Enforce explicit permission scopes and fail closed.
- Prevent agents from granting themselves additional permissions.
- Redact secrets before persistence or forwarding.
- Maintain auditable credential and authorization events.
- Apply project and task isolation to credentials and execution.

Harness adapters must declare their credential requirements and delivery behavior.

Sensitive or consequential actions require the appropriate explicit user authorization. Routine technical decisions should remain automated.

## 9. Integrations and Ecosystem

Frankenstein should reuse mature external capabilities instead of rebuilding them unnecessarily.

The integration strategy evaluates tools by their unique contribution, efficiency, quality, local-first compatibility, privacy, maintenance cost, and overlap with existing capabilities.

Candidate integrations include:

| Tool | Intended capability |
|---|---|
| RTK | Reduce command and tool-output token consumption |
| Caveman | Token-efficient interaction and prompting |
| LLMLingua / LLMLingua-2 | Semantic prompt compression |
| Repomix | Repository packaging for broad analysis and handoff |
| TokenSave | Code intelligence, semantic search, and context construction |
| Hindsight | Persistent memory |
| OpenWiki | Structured knowledge |
| BMAD-METHOD | Methodology and workflow support |
| Instructify | Instruction and context optimization |
| OpenSpec | Specification-driven change lifecycle |
| Shared agent skills | Reusable capabilities and workflows |

These are evaluation and integration targets, not claims of completed integration.

Integrations must have clear ownership boundaries. Frankenstein remains responsible for orchestration and context policy. External tools provide specialized capabilities.

Enable capabilities by default when they are broadly useful and safe. Use task-conditional activation when a capability is only beneficial for specific work. Do not force irrelevant tools into execution.

## 10. Workflow and Evaluation

Workflows describe reusable ways to accomplish tasks.

Frankenstein should support:

- Task-specific workflow selection.
- Reusable skills and role definitions.
- Explicit workflow inputs and outputs.
- Validation and acceptance criteria.
- Failure handling and recovery.
- Versioning and reproducibility.
- Evaluation through repeatable experiments.

Workflow selection should be based on task requirements and evidence, not fixed assumptions.

The system should measure whether a workflow improves total task efficiency and quality. Unnecessary workflow steps, repeated agent calls, and redundant validation should be removed when evidence supports doing so.

## 11. Observability and Evaluation

The system must make execution understandable and measurable without overwhelming users.

Relevant metrics include:

- Task completion and success rate.
- Output quality and validation results.
- Prompt, completion, and total tokens.
- Tokens per successful task.
- Time to first token and total latency.
- Generation throughput.
- Model and harness usage.
- Local versus cloud execution.
- Compute and API costs where available.
- Retries, escalations, and failures.
- Compression savings and overhead.
- Rework and duplicate operations.

Metrics must distinguish measured values from estimates and unavailable data.

Evaluation should guide routing, compression, workflow selection, and integration decisions. Changes must be evidence-driven.

## 12. Reliability and Failure Handling

Subsystems must define their failure modes and recovery behavior.

General requirements:

- Bounded retries.
- No uncontrolled retry loops.
- No silent loss of task state.
- Explicit handling of unavailable providers and harnesses.
- Safe fallback behavior.
- Validation before accepting critical outputs.
- Recovery from interrupted operations where possible.
- Clear separation of partial results from completed results.

Fallbacks must not bypass security, authorization, or task requirements.

## 13. Implementation Status

The repository contains substantial implementations for project configuration and runtime handling, project registration and checkout locations, versioned resources and composition, credential references and lifecycle/audit foundations, the Context Engine, orchestration, model/harness routing, and three harness adapters.

Phase 4 Context Engine implementation is complete. Phase 5 has durable task persistence, typed task analysis, explicit approval, verified capability discovery, routing/planning foundations, trusted project-context validation, atomic queue preparation, worker coordination, and recovery/authorization boundaries. The CLI supports target discovery, structured task submission, analysis/approval/preparation, and independent worker operation. The foreground signal-aware worker host and WorkerService dispatch approved tasks through the harness coordinator; task results, artifacts, progress, and recovery state are persisted independently of the CLI process.

Phase 6 has Codex, Hermes, and OMP adapters. Codex has live end-to-end validation; Hermes and OMP have live coordinator validation. Model discovery is evidence-aware; current discovery does not imply every provider capability or execution mode is verified. Managed credential delivery remains disabled until a trusted, model-isolated broker and real output-sink protections are implemented and verified.

Project/resource and credential subsystems are substantially implemented, but remaining lifecycle, retention, deployment-specific authorization, managed credential delivery, and real-harness output security requirements remain tracked. The Environment/Runtime Manager and shared Control API/interface architecture are specified. The application runtime and Environment Manager provide the managed service lifecycle. The shared transport-neutral Control API, durable operation/event store, authenticated Windows CLI identity boundary, operation inspection/reconnect/cancel/reconciliation commands, and operator documentation are implemented. The optional HTTP transport and local browser dashboard are implemented:
the listener is explicitly started, loopback-only, authenticated, and
reuses the shared Control API. Dashboard acceptance is documented in the
roadmap; live PostgreSQL and native-harness acceptance remain separate
validation requirements.

Latest user-reported local regression verification (2026-12-20): **1,349 passed, 18 skipped, 2 expected project-registry recovery warnings**. This does not establish that opt-in live integrations were enabled or that production readiness has been achieved.

The roadmap is the source of truth for sequencing. Individual capabilities must be marked implemented, tested, or verified only when supported by code and corresponding evidence.

## 14. Architectural Change Principles

New components and integrations must:

1. Have a clearly defined responsibility.
2. Avoid duplicating existing capabilities.
3. Respect established subsystem boundaries.
4. Support local-first execution where practical.
5. Minimize token, compute, latency, and maintenance overhead.
6. Preserve quality, reliability, security, and user control.
7. Be testable and observable.
8. Provide explicit failure and fallback behavior.
9. Preserve compatibility unless a deliberate migration is approved.
10. Demonstrate measurable value before adding permanent complexity.

The architecture should evolve toward maximum useful work per unit of resource and minimum unnecessary user involvement.


## Windows Control Identity: Partial Native Handle Failures

The Windows process-token identity adapter treats native handle acquisition as a strict resource boundary. A successful OpenProcessToken result must include a non-null handle. If the API reports failure but has nevertheless populated the output handle, the adapter makes a best-effort CloseHandle call before returning the original acquisition error. No TokenUser query or principal assertion is permitted after a failed acquisition. Cleanup failure does not replace the original acquisition failure; successful identity resolution still requires successful SID-string and token-handle cleanup.


## Control Output Path Redaction Normalization

Control API output redaction canonicalizes field-name separators before matching local-path fields. Hyphens and dots are normalized to underscores, so namespaced forms such as `environment.path`, `interpreter.path`, and `wheelhouse.path` receive the same path redaction as their underscore forms. The original output key is retained; only its non-null value is replaced. This normalization is in addition to recursive credential-name detection and PurePath value redaction.


## Generic Filesystem-Path Output Redaction

Control API serialization redacts string values under generic path-bearing field names as well as known environment-specific fields. After separator normalization, exact `path`, `cwd`, and `working_directory` names and names ending in `_path`, `_directory`, or `_dir` are treated as local filesystem paths. This rule is recursive and leaves unrelated metadata (for example, `service_directory_count`) visible.


## Windows TokenUser SID Semantic Validation

The process-token adapter validates the SID as a user identity, not merely as a syntactically shaped SID string. In addition to revision, component bounds, canonical decimal encoding, and the Windows subauthority-count limit, it requires at least one subauthority. An authority-only SID cannot identify the current account's TokenUser principal and is rejected before an authenticated principal is minted.


The generic path-field matcher also treats exact `directory` and `dir` keys as path-bearing values. This complements suffix matching for names such as `cache_directory` and `project_dir`, while avoiding unrelated keys such as `service_directory_count`.


## Control Principal Freshness Ceiling

The shared authenticated Control authorizer accepts only positive authentication-age windows of at most five minutes. A caller cannot weaken freshness enforcement by configuring a longer maximum age; the principal must also remain unexpired and its authentication timestamp cannot be in the future. Identity providers may issue shorter-lived assertions, and expiry is always checked independently of the age ceiling.


## Reconciliation Evidence Reference Validation

Evidence references attached to reconciliation lifecycle events reject ASCII control characters, including DEL (0x7F), in addition to enforcing a trimmed non-empty value and a bounded length. This keeps externally supplied evidence identifiers safe for logs and operator inspection without changing their opaque-reference semantics.


## Immutable Authenticated Control Authorizer

The authenticated Control authorizer is immutable after construction. Its trusted principal provider, policy callback, and maximum authentication age cannot be reassigned through the instance, preventing accidental runtime replacement of the trust anchor or freshness policy. The configured age is bounded to a positive value no greater than five minutes; principal expiry and future-authentication checks remain independent runtime gates.


## Windows TokenUser Buffer Sizing Contract

The native process-token adapter accepts the TokenUser buffer-sizing probe only when GetTokenInformation reports failure with ERROR_INSUFFICIENT_BUFFER and a positive required size. An unexpected successful return is rejected even if a size is populated; the adapter does not proceed to read or convert a buffer based on an inconsistent sizing result. The token handle is still closed on this failure path.


## Immutable Windows Process-Token Identity Provider

The Windows process-token principal provider is immutable after construction. Its SID resolver and assertion lifetime cannot be reassigned on the provider instance, preventing accidental replacement of the native identity source or extension of the assertion lifetime after the provider has been trusted by the Control authorizer. The provider remains a process-token identity assertion, not proof of interactive user presence.


## Immutable Reconciliation Authority

A configured `ControlOperationReconciler` is immutable after construction. Its operation store and authoritative outcome resolver cannot be replaced on the reconciler instance, preventing accidental runtime substitution of the persistence boundary or the domain observer used to settle uncertain operations. Resolver registration remains an explicit composition-time responsibility of the resolver registry.


## Unicode-Safe Control Policy and Reconciliation Metadata

Control command policy identifiers and reconciliation evidence references reject Unicode control (Cc) and format (Cf) characters, not only ASCII C0/DEL bytes. This includes C1 controls and invisible bidi/format controls that can make operator-visible identities or audit references misleading. The values remain otherwise opaque and retain their existing length and trimming constraints.


## Unicode-Safe Authenticated Principal and Command Actor Contracts

The shared authenticated-principal validator rejects Unicode Cc control and Cf format characters across issuer, provider, authentication metadata, and human subject identity. The transport-neutral ControlCommand contract applies the same rule to actor values before authorization or dispatch. This keeps the trust boundary consistent across Windows identity, future identity providers, approval identities, and every Control interface.


## Immutable Reconciliation Resolver Composition

Managed service and integration outcome resolvers freeze their domain-manager references after construction. A ControlOperationResolverRegistry remains explicitly registerable while it is being composed, but the ControlOperationReconciler freezes the registry when it is installed as an authority. The frozen registry uses an immutable resolver mapping, preventing runtime registration or replacement of the operation-specific recovery authority after composition.


## Sealed Recovery Resolver Registry

The recovery resolver registry accepts only canonical lowercase operation identifiers matching the shared Control command naming grammar. Once frozen by a reconciler, attribute replacement is also blocked (not merely the public registration method), and the resolver mapping is immutable. This prevents accidental or direct reassignment of registry state after it becomes a recovery authority.


## Immutable Control API Security Configuration

A constructed ControlApi now seals its application reference, authorizer, durable operation store, reconciler, and command-handler routing. The handler table is exposed internally as an immutable mapping. This prevents post-construction reassignment of the authorization callback or substitution of a handler after the API has become an execution boundary. Compose a new API instance when configuration must change.


## Fail-Closed CLI Identity Acquisition

The Windows Control CLI converts every ordinary exception from process-token identity acquisition into the same concise authorization denial. This includes native API failures and malformed identity-provider output. The underlying exception is not exposed in terminal output, and no Control command is dispatched when identity establishment fails.


Registry freezing always replaces the backing mapping with a read-only snapshot, even if its internal composition flag was previously set. The flag is not treated as proof that the mapping has already been sealed.


Concurrency tests now construct the Control API with its final application dependency rather than mutating the application reference after construction. This keeps tests aligned with the immutable composition boundary.


## Local Browser Dashboard Trust Boundary

The browser dashboard is a presentation client of the existing Control HTTP
transport and shared application services; it does not own task lifecycle,
authorization, execution, or persistence policy. The listener is explicitly
started, binds only to IPv4 loopback, and applies Host/origin and request
boundary checks before dispatching authenticated commands. The deployment
provides the bearer token; the page retains it in memory only and token
rotation updates that in-memory credential without browser storage. The
server-side authorizer derives the actor from the trusted Windows process
identity rather than browser-supplied identity fields.

Dashboard mutations are routed through the same Control API contracts as the
CLI and retain server-side authorization, explicit confirmation, and
expected-version checks. Task preparation queues a verified attempt but does
not dispatch a harness. Evaluation views are read-only; promotion and rollback
remain explicit operator-controlled CLI/service operations. Untrusted values
are rendered as text, not interpolated into HTML, and the response policy
retains CSP, no-store behavior, redaction, and bounded request/event handling.
Browser acceptance exercises these boundaries through the real loopback HTTP
server; it does not replace live PostgreSQL or native-harness acceptance.

## Native harness request delivery

Codex, Hermes, and Oh My Pi consume a shared Frankenstein request renderer.
Before native dispatch it combines the task prompt with supplied context,
project/verified-checkout identity, approved capability requirements, and
execution constraints. Context is serialized as untrusted reference data;
unsupported or oversized context fails closed. Each execution records a
content-free prompt fingerprint and delivery counts for diagnosis.

This guarantees parity for Frankenstein-owned request inputs, not identical
native system prompts, agent loops, tool inventories, context windows,
inference settings, or model-server payloads. Native harness tools and their
approval/sandbox semantics remain harness-managed. Approved capabilities are
task requirements, not automatic permission grants.
