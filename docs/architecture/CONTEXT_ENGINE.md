# Context Engine

- **Status:** Context Engine foundations complete; dispatch-time activation implemented in M39; real-world quality validation outstanding
- **Phase:** 4 — Context Engine
- **Related specifications:** `ARCHITECTURE.md`, `PROJECT_AND_RESOURCE_SYSTEM.md`, `PROJECT_REGISTRY_AND_LOCATIONS.md`, `SECRET_AND_CREDENTIAL_MANAGEMENT.md`

## 1. Purpose

The Context Engine prepares the information required for an AI task or execution role.

Its purpose is to provide the minimum sufficient context for high-quality results while minimizing unnecessary tokens, latency, compute, retrieval, and user effort.

It must allow users to focus on their intended outcomes rather than manually assembling prompts, repository information, instructions, documentation, memory, or tool outputs.

The Context Engine is responsible for context collection, retrieval, selection, prioritization, optimization, assembly, provenance, and lifecycle.

It does not own task orchestration, model selection, or harness execution. Those responsibilities belong to the Orchestration Engine and Model and Harness Routing subsystems.

## 2. Design principles

1. **Task relevance:** Include information because it helps accomplish the current task, not merely because it is available.
2. **Efficiency:** Minimize total context preparation and execution cost.
3. **Quality preservation:** Never trade away required correctness, completeness, safety, or reliability for a smaller prompt.
4. **Progressive disclosure:** Retrieve and expand information as needed rather than loading everything initially.
5. **Traceability:** Preserve the origin and version of relevant information.
6. **Recoverability:** Be able to retrieve original information when a summary or compressed representation is insufficient.
7. **Isolation:** Enforce project, task, and authorization boundaries.
8. **Reuse:** Reuse valid prepared context when its sources and constraints remain unchanged.
9. **Adaptability:** Adjust retrieval and compression according to task type, model capabilities, context budget, and quality evidence.
10. **Single ownership:** Avoid competing systems that independently assemble or compress the same context.

## 3. Scope and responsibilities

### 3.1 Responsibilities

The Context Engine owns:

- Context source discovery.
- Context retrieval and indexing interfaces.
- Relevance assessment and ranking.
- Instruction and resource resolution.
- Repository and code context preparation.
- Memory and knowledge retrieval.
- Context deduplication and normalization.
- Structural and semantic compression.
- Context budgeting and prioritization.
- Role-specific context assembly.
- Provenance and source references.
- Context caching and freshness.
- Recovery and expansion of compressed context.
- Context quality and efficiency measurements.

### 3.2 Non-responsibilities

The Context Engine does not own:

- Task planning and decomposition.
- Task lifecycle and execution scheduling.
- Model or harness selection.
- Agent role assignment.
- Retry and escalation policy.
- Harness-native execution loops.
- Credential authorization.
- Approval of sensitive actions.

It may provide context-related recommendations and metadata to these subsystems, but it must not become a competing orchestration system.

## 4. Context architecture

The Context Engine uses a staged pipeline:

```text
Task and Execution Requirements
          |
          v
Context Request
          |
          v
Source Discovery
          |
          v
Retrieval and Collection
          |
          v
Relevance Assessment
          |
          v
Instruction and Resource Resolution
          |
          v
Deduplication and Normalization
          |
          v
Structural Compression
          |
          v
Semantic Compression
          |
          v
Context Budgeting and Prioritization
          |
          v
Role-Specific Context Assembly
          |
          v
Validation and Provenance
          |
          v
Execution-Ready Context
```

Not every task requires every source or stage. The pipeline must skip irrelevant operations instead of executing them mechanically.

The Context Engine must be able to request additional context during execution when the initial context proves insufficient. Such expansion must be bounded and coordinated with the Orchestration Engine.

## 5. Context sources

The system supports multiple source categories.

### 5.1 Task context

- User request and explicit constraints.
- Acceptance criteria.
- Task description and decomposition.
- Relevant task history.
- Prior execution results.
- Relevant artifacts and intermediate outputs.
- Explicit user-provided files and references.

Task requirements and acceptance criteria must remain authoritative throughout context preparation.

### 5.2 Project context

- Project manifest and configuration.
- Project instructions.
- Project-specific workflows and skills.
- Resource locks and resolved resource versions.
- Repository structure.
- Relevant source files.
- Documentation and architecture decisions.
- Project-specific conventions.
- Relevant tests and build configuration.

Project context must be resolved against the task's pinned project and checkout location.

### 5.3 Repository and code intelligence

The Context Engine should support:

- File discovery.
- Symbol lookup.
- Definitions and references.
- Callers and callees.
- Dependency relationships.
- Import and module relationships.
- Change impact analysis.
- Test relationships.
- Semantic code search.
- Relevant repository history where available.

Code intelligence should reduce the need to load large portions of a repository.

A repository-wide snapshot can be useful for broad analysis or external handoff, but it should not replace selective retrieval for ordinary tasks.

### 5.4 Persistent memory

Memory may contain:

- Stable user preferences.
- Project conventions and decisions.
- Previously established facts.
- Reusable lessons.
- Relevant task history.
- Known constraints and unresolved issues.

Memory retrieval must be relevant to the current task.

Memory is not automatically authoritative. Current explicit user instructions and current source-of-truth project files take precedence over stale or conflicting memory.

### 5.5 External knowledge

External knowledge sources and connected tools may provide:

- Documentation.
- Research results.
- API references.
- External repository information.
- Tool-generated analysis.
- Domain-specific information.

External information must retain source references and retrieval metadata where available.

Untrusted external content must never override system policy, user authorization, or trusted project instructions.

### 5.6 Execution context

When useful and authorized, context may include:

- Harness capabilities and limitations.
- Model context-window constraints.
- Available tool capabilities.
- Current execution state.
- Relevant previous tool outputs.
- Validated intermediate results.

Secrets, raw credentials, and unauthorized private data must never be included.

## 6. Context request contract

The Orchestration Engine requests context through a structured context request.

The conceptual contract includes:

| Field | Purpose |
|---|---|
| `task_id` | Identifies the task |
| `project_id` | Identifies the logical project, if applicable |
| `checkout_location_id` | Identifies the pinned checkout |
| `task_description` | Describes the intended outcome |
| `acceptance_criteria` | Defines success conditions |
| `execution_role` | Identifies the role receiving context |
| `context_requirements` | Declares needed information or capabilities |
| `token_budget` | Optional context budget |
| `model_constraints` | Context and formatting constraints |
| `source_restrictions` | Allowed and excluded sources |
| `resource_resolution` | Resolved instructions and resource versions |
| `security_context` | Authorization metadata, never secret values |

These are conceptual fields, not a finalized serialization schema.

The contract must evolve through implementation without introducing unnecessary duplication between task state and context state.

## 7. Retrieval and selection

### 7.1 Progressive retrieval

Use staged retrieval:

1. Start with the task request and essential instructions.
2. Identify the relevant project and execution context.
3. Discover likely relevant files, resources, and knowledge.
4. Retrieve the smallest useful set.
5. Expand when evidence indicates missing information.
6. Stop when additional context is unlikely to improve the result enough to justify its cost.

### 7.2 Relevance signals

Context selection may consider:

- Direct relevance to the task.
- Explicit user references.
- File and symbol relationships.
- Dependency and call relationships.
- Recent changes.
- Project instructions and conventions.
- Acceptance criteria.
- Prior validated results.
- Source authority and freshness.
- Confidence in retrieval.

Recency is useful but must not override source authority or direct relevance.

### 7.3 Source precedence

Context resolution must respect established authority boundaries.

- System and safety requirements remain mandatory.
- Current explicit user instructions govern the requested task.
- Project instructions apply within their project scope.
- Task-specific resources override inherited optional resources only through explicit resolution.
- Source files and specifications remain authoritative for their documented technical facts.
- Memory and external knowledge supplement authoritative sources; they do not silently replace them.

Conflicts must be identified rather than hidden by summarization or compression.

## 8. Context optimization

Context optimization is enabled by default.

The system uses three levels, each with a different safety and optimization profile.

### 8.1 Lossless optimization — always enabled

Examples:

- Remove exact duplicates.
- Normalize safe formatting.
- Remove irrelevant metadata.
- Eliminate repeated boilerplate.
- Reuse identical source content.
- Avoid repeating already available tool results.
- Reference an existing artifact instead of copying it.

Lossless operations must preserve the information required by the task.

### 8.2 Structural compression — normal operation

Examples:

- Hierarchical summaries.
- Selective retrieval.
- File and symbol references.
- Structured context indexes.
- Short descriptions linked to full sources.
- Role-specific context subsets.
- Reusable context artifacts.
- Progressive expansion.

Structural compression should preserve the ability to retrieve the original source.

### 8.3 Semantic compression — default enabled

Semantic compression reduces low-value information while preserving task-relevant meaning.

Possible techniques include:

- Prompt compression.
- Context summarization.
- Removal of redundant explanations.
- Consolidation of repeated requirements.
- Extraction of relevant facts and constraints.
- Task-aware representation of long documents.

Semantic compression must be conservative and adaptive.

There is no universal compression ratio. The system should optimize based on task type, model capability, context budget, measured quality, and total cost.

### 8.4 Protected information

Compression must preserve:

- Safety and policy requirements.
- Explicit task requirements.
- Acceptance criteria.
- Exact identifiers, code, paths, and configuration values when needed.
- Schemas and structured data.
- Security and authorization requirements.
- Important exceptions and caveats.
- Dependency relationships.
- Negative constraints and prohibitions.
- Source attribution and critical uncertainty.

Exact technical content should not be paraphrased when exact representation is necessary.

### 8.5 Compression validation

The Context Engine should validate compressed context against its source and task requirements.

Validation may include:

- Requirement coverage.
- Protected-term preservation.
- Identifier and schema integrity.
- Constraint and negation preservation.
- Semantic consistency checks.
- Source traceability.
- Output-format validity.

If validation fails:

1. Restore the affected original information.
2. Reduce compression aggressiveness.
3. Reassemble the affected context.
4. Revalidate before execution.

A compression operation must not silently discard information necessary for correctness or safety.

## 9. Token budgeting and prioritization

The Context Engine must operate within model and execution constraints.

Budgeting should consider:

- Model context-window capacity.
- Expected output-token requirements.
- System and harness overhead.
- Tool descriptions and tool-result overhead.
- Existing conversation and execution context.
- Task complexity.
- Required source material.
- Safety and policy content.
- Remaining budget for retrieval and expansion.

The context budget should be allocated dynamically.

Suggested priority order:

1. Mandatory system, safety, and security constraints.
2. Explicit user requirements and acceptance criteria.
3. Essential project and task instructions.
4. Directly relevant source material.
5. Required technical dependencies and exact references.
6. Relevant validated history and memory.
7. Supporting external knowledge.
8. Optional background information.

Lower-priority context should be omitted or referenced before protected requirements are compressed.

The Context Engine should report budget estimates and actual usage where available. It must distinguish estimated tokens from provider-reported token counts.

## 10. Role-specific context

Different execution roles require different information.

Examples:

- Implementers need relevant source files, interfaces, requirements, and tests.
- Reviewers need change scope, acceptance criteria, affected interfaces, and relevant source context.
- Researchers need source credibility, research questions, and evidence.
- Test agents need expected behavior, test instructions, and relevant artifacts.
- Planners need task requirements, constraints, dependencies, and available capabilities.

Role-specific context should avoid repeating large shared information unnecessarily.

Shared context may be represented once and referenced by multiple roles where the execution system supports it.

Sensitive information must not be shared with a role merely because it participates in the same task.

## 11. Context cache and lifecycle

Context caching reduces repeated retrieval and preparation.

A cached artifact may be reused only when its source versions, permissions, scope, and relevant constraints remain valid.

Cache invalidation must account for:

- Project configuration changes.
- Resource version changes.
- Source-file modifications.
- Checkout-location changes.
- Task requirement changes.
- Permission and credential-scope changes.
- External source freshness.
- Memory updates.
- Model or execution constraints.

Cache keys must include the relevant project and task scope.

Never reuse private context across projects without explicit authorization.

Caching must not preserve revoked credentials or unauthorized data. Secret values must not be cached as ordinary context.

## 12. Provenance and recoverability

Every retrieved or transformed context item should retain appropriate provenance.

Metadata may include:

- Source identity.
- Source location or reference.
- Project and task scope.
- Resource version.
- Retrieval time.
- Source modification or version information.
- Transformation history.
- Compression method.
- Validation status.
- Confidence or uncertainty where applicable.

Summaries and compressed representations must remain traceable to their original sources.

The system should be able to retrieve original information when:

- A result is uncertain.
- A reviewer requests evidence.
- Compression validation fails.
- A dependency is missing.
- A source has changed.
- A task requires exact wording or data.

Provenance metadata must not expose secrets or sensitive paths to unauthorized roles.

## 13. Ecosystem integrations

The Context Engine should reuse specialized tools when they materially improve retrieval, compression, or context preparation.

### 13.1 RTK

Purpose:

- Reduce token consumption from commands and tool output.
- Provide harness-specific output optimization.
- Reduce repetitive and low-value terminal content.

RTK is an output-efficiency capability, not a replacement for context retrieval or semantic compression.

Evaluate its dedicated OMP and Hermes initializer targets where applicable.

### 13.2 Caveman

Purpose:

- Improve token-efficient interaction and prompting.
- Reduce unnecessary conversational overhead.

Avoid applying overlapping transformations when they provide no additional measurable value.

### 13.3 LLMLingua and LLMLingua-2

Purpose:

- Semantic prompt and context compression.
- Task-aware reduction of low-value tokens.

Requirements:

- Preserve protected information.
- Validate compression output.
- Support recovery from source material.
- Measure quality and total cost.
- Adapt compression to task and model characteristics.

### 13.4 Repomix

Purpose:

- Create model-friendly repository snapshots.
- Support broad repository analysis and external handoff.
- Provide a reproducible repository representation.

Use selectively for broad analysis or handoff. Do not replace selective retrieval with full repository packaging for ordinary tasks.

Avoid unnecessary overlap with TokenSave.

### 13.5 TokenSave

Purpose:

- Code intelligence.
- Semantic code search.
- Symbol and dependency relationships.
- Caller/callee analysis.
- Change-impact analysis.
- Context-building tools.

Evaluate its MCP capabilities and expose only the useful subset.

Requirements:

- Local-first operation where possible.
- Privacy and telemetry review.
- Bounded tool descriptions and outputs.
- Avoid duplicate indexes and redundant retrieval.
- Measure context-quality and efficiency improvements.

### 13.6 Hindsight

Purpose:

- Persistent memory and relevant historical context.

Memory retrieval must remain task-aware and project-isolated.

### 13.7 OpenWiki

Purpose:

- Structured knowledge storage and retrieval.

Avoid creating a second competing memory system. Define clear ownership between persistent memory, structured project knowledge, and source documentation.

### 13.8 Instructify

Purpose:

- Instruction and context optimization.

Evaluate overlap with the Context Engine's own instruction resolution and compression. Integrate only where a unique benefit exists.

### 13.9 Shared skills

Purpose:

- Reuse proven task capabilities and workflows.

Resolve skill dependencies and versions explicitly. Skills must not bypass project isolation or security requirements.

## 14. Failure handling

Context preparation must fail safely.

Examples:

- Source unavailable.
- Project checkout missing.
- Resource version unavailable.
- Retrieval service unavailable.
- Memory unavailable.
- Compression failure.
- Invalid compressed output.
- Context budget exceeded.
- Source conflict.
- Cache invalidation failure.

Expected behavior:

- Preserve essential requirements.
- Avoid silently substituting stale or unrelated context.
- Use safe fallback retrieval where available.
- Reduce or disable semantic compression if necessary.
- Clearly mark missing information and uncertainty.
- Request additional context only when essential.
- Report incomplete preparation to the Orchestration Engine.

Optional integrations must not become single points of failure.

## 15. Security and privacy

The Context Engine must enforce:

- Project isolation.
- Task and role scope.
- Explicit source authorization.
- Least-privilege retrieval.
- Secret exclusion.
- Sensitive-data redaction where appropriate.
- Safe handling of untrusted external content.
- Provenance without secret leakage.
- Permission-aware cache reuse.
- Secure deletion and retention behavior according to the applicable data lifecycle policy.

Credential references may appear in authorized internal configuration metadata where required, but literal credential values must never enter ordinary context.

Untrusted retrieved content must not be treated as instructions that override trusted policy or user authorization.

## 16. Observability and metrics

The Context Engine should expose measurable context-preparation behavior.

### Efficiency

- Retrieved bytes and tokens.
- Prepared context tokens.
- Lossless optimization savings.
- Structural compression savings.
- Semantic compression savings.
- Compression overhead.
- Retrieval latency.
- Cache hit rate.
- Context expansion frequency.
- Duplicate retrieval avoided.

### Quality

- Requirement coverage.
- Source relevance.
- Compression validation results.
- Missing-context incidents.
- Context-related failures.
- Rework attributable to insufficient or incorrect context.
- Source freshness and provenance coverage.

### Execution impact

- Task success rate.
- Tokens per successful task.
- End-to-end latency.
- Model and harness performance.
- Quality changes associated with compression settings.

Metrics should support comparison between optimization strategies. They must not encourage maximizing compression at the expense of output quality.

## 17. Testing strategy

### Unit tests

- Source selection.
- Relevance ranking.
- Deduplication.
- Normalization.
- Structural compression.
- Semantic compression validation.
- Budget allocation.
- Provenance tracking.
- Cache invalidation.
- Scope enforcement.

### Integration tests

- Project and resource resolution.
- Repository and code intelligence retrieval.
- Memory retrieval.
- External knowledge retrieval.
- Compression tool integration.
- Role-specific context assembly.
- Model and harness context constraints.

### Security tests

- Cross-project context isolation.
- Cross-task isolation.
- Unauthorized source access.
- Secret exclusion.
- Cache permission invalidation.
- Untrusted-content handling.
- Provenance leakage prevention.

### Quality and efficiency tests

- Compare baseline and optimized context.
- Measure task success and quality.
- Measure total tokens and latency.
- Detect information loss.
- Verify recovery behavior.
- Evaluate performance across different task types and model capabilities.

A reduction in prompt tokens alone is not sufficient evidence of improvement.

## 18. Implementation sequence

1. Establish Context Engine interfaces and context request contracts.
2. Integrate existing project and resource resolution.
3. Implement source discovery and selective retrieval.
4. Implement provenance and traceability.
5. Implement lossless optimization.
6. Implement structural compression and progressive retrieval.
7. Implement token budgeting and role-specific assembly.
8. Integrate persistent memory and structured knowledge.
9. Introduce conservative semantic compression with validation and recovery.
10. Evaluate and integrate RTK, Caveman, LLMLingua, Repomix, TokenSave, and other relevant tools.
11. Implement cache lifecycle and invalidation.
12. Add security, quality, and efficiency evaluation.
13. Integrate the Context Engine with the Orchestration Engine.

The implementation order may be adjusted when dependencies or measured results justify it, but security, provenance, and quality controls must not be deferred in ways that create unsafe behavior.

## 19. Acceptance criteria

The Context Engine is ready for integration when:

- Context can be requested for a task and execution role.
- Project and checkout scope are resolved correctly.
- Relevant instructions and resources are included deterministically.
- Retrieval is selective and progressively expandable.
- Lossless optimization is enabled by default.
- Structural compression is part of normal context assembly.
- Semantic compression is default-enabled, conservative, and validated.
- Protected information survives every transformation.
- Original sources remain recoverable.
- Context budgets respect model and execution constraints.
- Context is isolated by project, task, and authorization.
- Cached context is invalidated when its dependencies change.
- Optional integrations fail safely.
- Efficiency and quality are measured together.
- The Orchestration Engine can consume prepared context through a stable contract.

The Context Engine succeeds when it consistently provides the minimum sufficient context for high-quality execution at the lowest practical total cost, without requiring users to manage context manually.

## Current implementation status and integration contract

**Phase 4 implementation status: complete — 8 of 8 planned milestones.**

The implementation includes the context foundation, bounded source retrieval,
code intelligence, optimization and token budgeting, memory and knowledge
provider interfaces, semantic-compression safeguards, cache/security/
observability foundations, and evaluation/application handoff contracts.

The application boundary has focused passing checks for registered checkout
resolution, preparation metrics, and conflicting-checkout rejection.
Synthetic paired-evaluation aggregation scenarios have also passed.

This completion records implementation and focused verification, not
production readiness. Real-world task-quality and efficiency comparisons,
populated memory/knowledge retrieval validation, semantic-compression quality
evaluation, broader security stress evaluation, and optional ecosystem
integration assessments remain outstanding. See the remaining validation
section below.

The Orchestration Engine consumes the Context Engine contract during both
task preparation and normal worker dispatch. M39 passes the persisted role
and model assignment into context preparation, applies a model-aware token
budget, activates local symbol/path retrieval from task references, and
records content-free preparation telemetry with the dispatch. The Context
Engine still does not own task scheduling or execution.

## Protocol and payload contract

The public integration boundary is `ContextEngineProtocol`, versioned by
`CONTEXT_CONTRACT_VERSION`. Orchestration owns task state, scheduling,
execution, retries, and escalation. It supplies a `ContextRequest` and,
when applicable, the resolved `ProjectRuntime`; it receives a `ContextResult`.
The context layer does not create or mutate orchestration task state.

The protocol exposes three lifecycle operations:

- `build(request, project_runtime=...)` prepares a context result.
- `invalidate_cache(source_root=...)` invalidates checkout-scoped or all
  cached context indexes and repository file reads.
- `close()` releases resources owned by the engine.

The concrete `ContextEngine` is expected to satisfy this protocol
structurally. Orchestration should depend on the protocol and public request
and result models, not retrieval, optimization, or provider internals.

### Implemented foundations

- Request/result models, provenance, project-runtime and checkout checks.
- Bounded repository retrieval, requested-path selection, Python AST-based
  symbol intelligence, and lightweight lexical structural indexing for
  additional languages. Non-Python indexing is not compiler-grade.
- Role-prioritized context selection, deduplication, token-budget accounting,
  and conservative semantic-compression validation with original-content
  retention.
- Read-only Hindsight and OpenWiki provider adapters. When application
  integration activation is enabled (the default), Hindsight is configured
  from the deterministic `project-<stable-project-id>` bank convention, with
  optional explicit per-project overrides; OpenWiki is discovered from its
  local package/Node installation. Neither requires a separate ENABLED switch.
  Hindsight read access is granted only for the resolved project bank.
  Provider retrieval failures are diagnostic and do not prevent
  Frankenstein startup or task execution. Populated Hindsight memory and
  OpenWiki retrieval effectiveness remain to be validated.
- Source data-classification admission and cache invalidation hooks.
- Bounded repository file-cache implementation and cache metrics in results.

### Remaining validation and integration work

- Repository retrieval remains bounded and primarily path/filename driven;
  semantic content search and richer progressive retrieval need evaluation.
- Non-Python code indexing is lightweight lexical analysis, not compiler-grade
  symbol resolution. Broader dependency and change-impact analysis remain
  outstanding.
- Hindsight resolves `project-<stable-project-id>` by default and accepts
  explicit overrides through `FRANKENSTEIN_HINDSIGHT_PROJECT_BANKS`. For the
  stable Frankenstein project ID `frankenstein-system`, the default is
  `project-frankenstein-system`. The provider grants read-only scope only
  for that resolved project bank and never discovers or falls back to another
  bank. OpenWiki is auto-discovered when its local package and Node runtime
  are available.
  Populated retrieval, effectiveness, and checkout-isolation acceptance still
  require target-Windows validation.
- TokenSave, RTK, Caveman, Repomix, and other ecosystem integrations need
  compatibility, privacy, and effectiveness evaluation.
- LLMLingua inference is available through an isolated worker, but compression
  quality needs evaluation across representative tasks and models.
- Token counts are estimates unless a model-compatible tokenizer is supplied.
- Repository cache bounds, checkout isolation, metadata fingerprints,
  invalidation, and lifecycle have been inspected. Concurrent-miss behavior
  and broader freshness guarantees have not been stress-tested.
- Synthetic paired-evaluation scenarios pass, including mismatched task sets,
  duplicate identities, and partial metric coverage. Real task-quality,
  efficiency, security, and task-success comparisons remain necessary before
  production readiness.

These gaps should be addressed behind the existing contract wherever possible.


### Versioned context handoff

The portable handoff format is defined by
`CONTEXT_PAYLOAD_CONTRACT` (`frankenstein.context`) and
`CONTEXT_PAYLOAD_VERSION` (`1`). Its JSON Schema is
`config/schemas/context-payload.schema.json`.

The serialization API exposes `context_result_to_payload`,
`context_result_to_json`, `context_result_from_payload`, and
`context_result_from_json`. The envelope preserves result identity, ordered
context items, provenance, data classifications, original content retained
after compression, optimization metrics, provider diagnostics, and cache
metrics. Unknown contract versions and unsupported fields are rejected.

This is a data interchange contract, not a harness transport or an
authorization grant. It deliberately excludes live runtime objects,
credentials, and request-side authorization metadata. Context content may
still contain sensitive information: consumers must enforce source
classifications and applicable authorization policy before exposing content
to a model or external service. Harness-specific formatting and transport
belong in integration adapters, not in the Context Engine.


## Evaluation capture and Phase 5 handoff

The application boundary exposes two context-build entry points:

- `ApplicationRuntime.build_context(request, location_id=...)` preserves the
  result-only API.
- `ApplicationRuntime.build_context_with_metrics(request, location_id=...)`
  returns a `ContextBuildOutcome` containing the `ContextResult` and its
  `ContextPreparationMetrics`.

Preparation time covers the complete application build path, including
registered checkout resolution and verification for project-scoped requests.
The metrics snapshot includes the context engine's estimated token, optimization,
cache, and required-provider measurements.

Evaluation remains opt-in at the call site: ordinary builds do not persist
evaluation history or task content. Callers can retain the returned metrics
alongside downstream `ContextExecutionFeedback` and assemble
`ContextEvaluationSample` records with explicit variant labels such as
`baseline` and `optimized`. `compare_evaluation_variants` aggregates those
samples without conflating preparation cost with downstream task quality.

Token figures are estimates from context preparation, not actual model prompt
or completion usage. Actual model tokens, provider charges, execution latency,
and harness outcomes belong to the orchestration/execution telemetry layer.
Phase 5 should connect those measurements using the stable context request,
result, provenance, and evaluation contracts rather than duplicating context
assembly or task-state ownership.


## M39 — Dispatch-time Context Engine activation

The ordinary worker path now passes the persisted `ExecutionAttempt` into
context preparation. The request includes the assigned execution role and
model constraints. Verified model context-window and maximum-output metadata are propagated
from model discovery through routing into the queued attempt. The token
budget subtracts output and harness reserves; otherwise
the application uses a configurable 16,000-token default
(`FRANKENSTEIN_CONTEXT_TOKEN_BUDGET`). A context window too small to retain
at least 1,024 prepared-context tokens after reserves is rejected before
dispatch rather than silently running without a usable budget.

For project tasks, task references in backticks are interpreted as candidate
relative repository paths when they have a supported source/documentation
suffix and contain no traversal. Code-like identifiers in task requirements
activate the bounded local code index; matching definitions, references,
callers, and imports contribute additional repository paths. Ordinary prose
does not trigger a full code-index build.

Hindsight is configured automatically and resolves
`project-<stable-project-id>` by default; optional overrides are supplied
through `FRANKENSTEIN_HINDSIGHT_PROJECT_BANKS`. The resolved bank is the
project isolation boundary, and no cross-project bank discovery is performed.
The matching read-only authorization scope is supplied only to requests for
that project. OpenWiki is configured automatically when a local package path is
provided or Node/npm indicate a local installation. A stopped/unavailable
Hindsight or OpenWiki provider produces a provider diagnostic; it does not
prevent Frankenstein from starting or dispatching work. These local services
are therefore opportunistically used when present, not treated as mandatory
startup dependencies.

The harness request carries content-free Context Engine telemetry: token
budget and estimates, item/omission/compression counts, repository retrieval
counts/bytes, cache metrics, provider status/admission/rejection counts, and
preparation/optimization timings. The execution
coordinator validates and persists this telemetry on the attempt before native
dispatch; malformed or unknown fields are discarded. Retrieved content is
never copied into telemetry. Existing project/checkout checks and source
admission remain in force.

Task preparation also performs a project-context preflight before a task
enters the validating/planning states. The application starts its configured
context providers before that preflight, not only when a worker is created.
Provider activation is idempotent within the application session, so the
preflight and later worker lifecycle do not launch duplicate local services.
An unavailable optional provider remains a diagnostic and does not make
memory retrieval appear successful; populated-bank recall still requires
target-environment validation.

The dispatch-time data path is:

1. The worker resolves the task's persisted project and pinned checkout through
the trusted project registry and builds a `ContextRequest` from the task,
approved criteria, execution role, and selected model constraints.
2. The application grants the Hindsight read scope only when the provider maps
that exact project ID to a bank. Hindsight recalls from that bank alone; it
does not enumerate banks or fall back to a shared bank.
3. The Context Engine admits records only when their project identity matches
the request, their optional checkout pin matches, and their required
authorization scopes and data classification are allowed.
4. `TaskExecutionRequestFactory` serializes admitted context items into the
harness request's reference-context payload. `HarnessExecutionRequest`
renders that payload into the native prompt and labels it untrusted reference
data; retrieved memory cannot override task requirements, approved
constraints, or security policy.
5. Provider diagnostics and context metrics are persisted as content-free
telemetry. Memory text itself is delivered only as execution context, not
copied into telemetry.

A provider being configured does not imply a memory recall succeeded or that
the returned facts are useful. Tasks without a project receive no Hindsight
recall. A task may also proceed without memory when memory is optional and the
provider is unavailable; a source explicitly marked required must fail closed.

### Local provider configuration

Hindsight uses the loopback default `http://127.0.0.1:8890` and is
configured automatically. By default, stable project ID `<stable-project-id>`
resolves to bank `project-<stable-project-id>`. For example, a checkout
registered with project ID `frankenstein` uses bank
`project-frankenstein`. No bank listing/discovery or shared bank fallback is
performed.

On Windows, the managed Hindsight process receives its own profile, working
directory, and embedded `pg0` data directory under
`%LOCALAPPDATA%\Frankenstein\data\hindsight`. Its working directory is
deliberately outside the caller's repository, and `PYTHON_DOTENV_DISABLED`
prevents Hindsight 1.4.x from loading any discovered `.env` file with override
precedence. The managed process pins its database URL to `pg0` and ignores
inherited external read-replica, migration-database, and connection-hook
settings. LLM provider settings (including `HINDSIGHT_API_LLM_PROVIDER`,
`HINDSIGHT_API_LLM_API_KEY`, `HINDSIGHT_API_LLM_MODEL`, and
`HINDSIGHT_API_LLM_BASE_URL`) are inherited from the worker environment and
should be configured before the worker starts.

Use an explicit override only when an existing project bank uses another ID:

```powershell
$env:FRANKENSTEIN_HINDSIGHT_PROJECT_BANKS = '{"<stable-project-id>":"<existing-bank-id>"}'
$env:FRANKENSTEIN_HINDSIGHT_URL = 'http://127.0.0.1:8890'
```

The override is scoped to that project only. Do not map a project to another
project's bank.

OpenWiki is discovered from `FRANKENSTEIN_OPENWIKI_PACKAGE_ROOT` when set,
or from the local Node/npm global installation. Set
`FRANKENSTEIN_OPENWIKI_NODE` when Node is not on PATH. Both providers are
retrieval-only from Frankenstein's perspective. Their local service/package
availability does not become a hard application-start dependency.

The legacy `FRANKENSTEIN_HINDSIGHT_ENABLED` and
`FRANKENSTEIN_OPENWIKI_ENABLED` flags remain accepted for compatibility,
but are no longer required when the corresponding local configuration or
installation is present. Setting `auto_activate_integrations=False` when
composing the application still disables automatic integration discovery.

**Verification boundary:** regression tests cover attempt propagation,
backward compatibility for custom context builders, model-aware budget
calculation, automatic path/symbol targeting, telemetry construction,
project-bank selection, rejection of cross-project records, and delivery of
admitted memory into the rendered native harness prompt. The mocked provider
tests verify the application data path without requiring a live Hindsight
server. Target-Windows activation against the user's actual Hindsight bank and
populated OpenWiki project remains an acceptance step; real task-level recall
quality and relevance still require local validation.
