# Ecosystem and Integration Strategy

- **Status:** Strategy specification; selected harness and context integrations are implemented, broader ecosystem effectiveness evaluation remains outstanding
- **Phase:** 4 — Context Engine; continuing through Phases 5–7
- **Related specifications:** `ARCHITECTURE.md`, `CONTEXT_ENGINE.md`, `ORCHESTRATION_ENGINE.md`, `MODEL_AND_HARNESS_ROUTING.md`, `PROJECT_AND_RESOURCE_SYSTEM.md`, `SECRET_AND_CREDENTIAL_MANAGEMENT.md`

## 1. Purpose

Frankenstein should reuse the strongest available tools, workflows, libraries, and agent capabilities instead of rebuilding everything internally.

The objective is not to accumulate integrations. It is to create a coherent ecosystem in which each capability contributes measurable value to task completion.

Integrations should help Frankenstein:

- Reduce tokens, latency, compute, and cost.
- Improve task quality and reliability.
- Improve repository understanding and context retrieval.
- Simplify user workflows.
- Expand model, harness, and tool capabilities.
- Reduce repetitive manual work.
- Improve local-first execution and privacy.
- Avoid unnecessary implementation and maintenance.

**Efficiency is the primary engineering objective. Simplification is the primary UX objective.** Quality, correctness, security, and reliability remain non-negotiable.

## 2. Core principles

### 2.1 Capability over tool identity

Evaluate what a tool actually provides, not its popularity or branding.

A tool should be considered because it provides a useful capability, such as:

- Command-output reduction.
- Semantic context compression.
- Code intelligence.
- Repository packaging.
- Persistent memory.
- Structured knowledge.
- Workflow execution.
- Specification management.
- Agent or harness execution.

The capability is the architectural unit. The tool is one possible implementation.

### 2.2 Frankenstein remains the coordinator

Frankenstein owns:

- Task state and orchestration.
- Capability selection.
- Context policy.
- Tool activation decisions.
- Permission and authorization coordination.
- Retry and fallback decisions.
- Result validation.
- Integration observability.

External tools retain ownership of their specialized functionality.

No external integration may silently become a competing orchestration or context-management authority.

### 2.3 Integrate rather than duplicate

Before implementing a capability internally:

1. Search the ecosystem for existing solutions.
2. Evaluate available implementations.
3. Identify overlap with existing components.
4. Measure integration and maintenance costs.
5. Prefer the simplest solution that satisfies requirements.

Building internally is justified when existing options are inadequate, unsafe, inefficient, or introduce excessive coupling.

### 2.4 Default-enabled, task-conditional use

Use two activation categories.

**Default-enabled capabilities**

Capabilities that are broadly useful, low-risk, and efficient should operate automatically.

Examples include safe lossless deduplication, context normalization, and useful command-output reduction.

**Task-conditional capabilities**

Capabilities that are only valuable for particular tasks should activate automatically when their conditions are met.

Examples include full repository packaging, specialized semantic compression, broad web research, and advanced code-impact analysis.

Do not force irrelevant integrations into a workflow.

### 2.5 Quality-preserving efficiency

A capability must not be adopted merely because it reduces tokens or execution time.

Measure its effect on complete tasks:

- Output quality.
- Success rate.
- Tokens per successful task.
- End-to-end latency.
- Compute and API cost.
- Retry and rework frequency.
- User effort.
- Maintenance overhead.

Prefer the capability with the best total value, not the highest isolated optimization ratio.

### 2.6 Local-first and privacy

Prefer local execution when it meets quality and performance requirements.

Evaluate:

- Local installation and execution.
- Network requirements.
- Telemetry.
- Data retention.
- External service dependencies.
- Repository and credential exposure.
- Project isolation.
- Offline operation.

Cloud services may be used when explicitly authorized and when their additional value justifies the cost and privacy implications.

## 3. Capability architecture

Integrations should be organized by capability rather than by vendor.

| Capability category | Responsibility |
|---|---|
| Context optimization | Reduce unnecessary context while preserving meaning |
| Command-output optimization | Reduce low-value terminal and tool output |
| Repository intelligence | Understand files, symbols, dependencies, and impact |
| Repository packaging | Produce reproducible repository snapshots |
| Persistent memory | Preserve useful historical information |
| Structured knowledge | Store and retrieve organized project knowledge |
| Instructions and prompting | Improve instruction quality and efficiency |
| Workflows and methodology | Provide reusable task execution methods |
| Specification lifecycle | Manage requirements and implementation changes |
| Harness execution | Execute tasks through existing agent systems |
| Evaluation | Measure quality, efficiency, and reliability |

The Context Engine owns context collection and preparation. Specialized tools may perform individual operations within that pipeline.

The Orchestration Engine owns when and why capabilities are activated.

## 4. Integration lifecycle

Every integration follows a controlled lifecycle.

### Stage 1: Discovery

Identify candidate tools through:

- Existing installed software.
- User-provided tools and preferences.
- Existing project dependencies.
- Relevant open-source projects.
- Established ecosystem integrations.
- Existing harness capabilities.

Do not assume a tool is installed or configured because it appears in this specification.

### Stage 2: Capability assessment

Document:

- Unique capabilities.
- Supported platforms.
- Execution requirements.
- Local and cloud modes.
- Input and output contracts.
- Integration interfaces.
- Dependencies.
- Security and permission requirements.
- Maintenance and compatibility.
- Known limitations.

### Stage 3: Overlap assessment

Compare the candidate against existing capabilities.

Identify:

- Exact duplication.
- Partial overlap.
- Complementary capabilities.
- Shared infrastructure.
- Competing ownership.
- Duplicate context retrieval or compression.
- Additional token and metadata overhead.

Do not integrate overlapping systems without a clear division of responsibility.

### Stage 4: Value assessment

Measure expected and actual effects on:

- Quality.
- Efficiency.
- Reliability.
- Privacy.
- User effort.
- Maintenance.

A capability with a large integration cost must demonstrate sufficient long-term value.

### Stage 5: Security assessment

Review:

- Permissions.
- Credential requirements.
- Data exposure.
- Network access.
- Telemetry.
- File-system access.
- Process execution.
- Project isolation.
- Auditability.
- Failure behavior.

Untrusted integrations must not receive unrestricted access to projects, credentials, or execution environments.

### Stage 6: Integration design

Define:

- Owning subsystem.
- Adapter or interface.
- Activation conditions.
- Configuration.
- Input and output schemas.
- Permission boundaries.
- Fallback behavior.
- Observability.
- Test requirements.

### Stage 7: Verification

Run:

- Functional tests.
- Integration tests.
- Security tests.
- Performance tests.
- Quality comparisons.
- Failure and fallback tests.

Compatibility and installation alone do not constitute successful integration.

### Stage 8: Continuous evaluation

Monitor:

- Usage.
- Value.
- Performance.
- Reliability.
- Maintenance burden.
- Version compatibility.

Disable, replace, or remove an integration when it no longer provides sufficient value.

## 5. Integration classifications

Every capability should have one of these classifications.

| Classification | Meaning |
|---|---|
| Core | Required platform capability |
| Default integration | Automatically available and enabled where broadly beneficial |
| Conditional integration | Activated when task requirements justify it |
| Optional integration | User-configurable capability |
| Experimental | Under evaluation; not relied on for critical operations |
| Unsupported | Explicitly excluded or incompatible |

An integration may move between classifications as evidence changes.

Classification must distinguish capability availability from actual installation, configuration, and verification.

## 6. Initial ecosystem baseline

The following tools and systems are initial evaluation targets. Inclusion does not imply installation, integration, or verified compatibility.

### 6.1 RTK

<badge color="success">High-priority evaluation</badge>

**Primary capability:** Command and tool-output token reduction.

Potential benefits:

- Less repetitive terminal output.
- More efficient command execution context.
- Reduced unnecessary tool-result tokens.
- Harness-specific output optimization.

Integration strategy:

- Evaluate its command wrappers and supported integrations.
- Use its dedicated OMP and Hermes initializer targets where applicable.
- Keep output reduction transparent and recoverable.
- Preserve errors, exit codes, important diagnostics, and exact values.
- Avoid processing already optimized output a second time without measurable benefit.

RTK complements semantic prompt compression. It should not replace the Context Engine.

### 6.2 Caveman

**Primary capability:** Token-efficient interaction and prompting.

Potential benefits:

- Reduced conversational overhead.
- More compact task instructions.
- Improved information density.

Integration strategy:

- Identify the exact transformation and execution boundary.
- Evaluate compatibility with harnesses and other prompt optimizers.
- Avoid stacking overlapping transformations.
- Verify that task requirements and important nuance survive.

### 6.3 LLMLingua / LLMLingua-2

<badge color="success">High-priority evaluation</badge>

**Primary capability:** Semantic context and prompt compression.

Potential benefits:

- Reduced context size.
- Lower token consumption.
- More efficient long-context execution.

Integration strategy:

- Integrate through the Context Engine.
- Use conservative task-aware compression by default.
- Protect exact code, identifiers, schemas, constraints, and safety requirements.
- Validate compressed context.
- Retain original source references.
- Restore information when validation or task results indicate information loss.

The objective is better total task efficiency, not maximum compression.

### 6.4 Repomix

**Primary capability:** Repository packaging and snapshots.

Potential benefits:

- Model-friendly repository representation.
- Broad architectural review.
- Reproducible external handoff.
- Convenient repository context for tasks that require wide coverage.

Integration strategy:

- Use for broad repository analysis and handoff when useful.
- Configure exclusions for secrets, generated files, irrelevant binaries, and sensitive data.
- Preserve file and source references.
- Avoid replacing selective retrieval with full repository packaging for ordinary coding tasks.
- Evaluate overlap with TokenSave.

### 6.5 TokenSave

<badge color="success">High-priority evaluation</badge>

**Primary capability:** Code intelligence and context construction.

Potential benefits:

- Semantic code search.
- Symbol relationships.
- Definitions and references.
- Callers and callees.
- Dependency analysis.
- Change-impact analysis.
- MCP-based context retrieval.

Integration strategy:

- Evaluate its complete capability surface.
- Expose only useful tools to agents and workflows.
- Keep retrieval coordinated by the Context Engine.
- Review local execution, privacy, telemetry, and indexing behavior.
- Avoid duplicate repository indexes and unnecessary MCP descriptions.
- Measure whether it reduces retrieval time, context size, and coding rework.

TokenSave is a potentially important code-intelligence layer, not a replacement for project management or orchestration.

### 6.6 Hindsight

**Primary capability:** Persistent memory.

Potential benefits:

- Relevant historical information.
- Reusable lessons and decisions.
- Reduced repeated explanations.
- Better continuity across tasks.

Integration strategy:

- Use as a memory provider.
- Keep retrieval task-aware.
- Enforce project isolation.
- Distinguish durable facts from temporary task state.
- Preserve provenance and freshness.
- Avoid treating stale memory as authoritative over current instructions or source files.

### 6.7 OpenWiki

**Primary capability:** Structured knowledge.

Potential benefits:

- Organized project knowledge.
- Reusable technical references.
- Knowledge relationships.
- Better retrieval than unstructured historical transcripts.

Integration strategy:

- Define its ownership relative to Hindsight and project documentation.
- Avoid maintaining duplicate copies of the same knowledge.
- Preserve source references and project boundaries.
- Evaluate update and consistency behavior.

### 6.8 BMAD-METHOD

**Primary capability:** Structured development methodology and workflows.

Potential benefits:

- Reusable development processes.
- Structured planning and implementation.
- Role-based workflows.
- Repeatable project practices.

Integration strategy:

- Reuse applicable workflows and methods.
- Keep Frankenstein responsible for task lifecycle and orchestration.
- Adapt workflow execution to task requirements.
- Avoid mandatory methodology steps when they add no value.
- Measure total workflow cost and quality.

### 6.9 Instructify

**Primary capability:** Instruction and context optimization.

Potential benefits:

- Improved instruction clarity.
- Reduced redundant prompt content.
- Better information density.

Integration strategy:

- Evaluate overlap with the Context Engine and semantic compression.
- Identify unique capabilities before integration.
- Avoid sequential prompt rewriting by multiple tools unless each step adds measurable value.
- Preserve exact requirements and constraints.

### 6.10 OpenSpec

**Primary capability:** Specification-driven change lifecycle.

Potential benefits:

- Structured change proposals.
- Requirements and design artifacts.
- Traceability between specification and implementation.
- More predictable change execution.

Integration strategy:

- Evaluate its lifecycle and artifact model.
- Align it with Frankenstein's project and resource system.
- Keep task state and orchestration owned by Frankenstein.
- Avoid competing sources of truth for project requirements.

### 6.11 Shared agent skills

**Primary capability:** Reusable agent capabilities and workflows.

Potential benefits:

- Less repeated instruction authoring.
- Consistent task execution.
- Shared domain knowledge.
- Harness portability where supported.

Integration strategy:

- Use explicit resource versions and provenance.
- Resolve skill dependencies.
- Enforce project and task scope.
- Review security and external execution requirements.
- Avoid duplicate skills that provide equivalent behavior.

## 7. Harness compatibility strategy

The active implemented integrations are:

- Codex — live end-to-end validated.
- Hermes — live coordinator validated.
- Oh My Pi (OMP) — live coordinator validated.

Claude Code, Pi, Antigravity, and Mistral Vibe are deferred compatibility targets. ChatGPT is not an active adapter target. OpenCode is excluded.

Harness integrations should preserve native execution behavior. Frankenstein coordinates harnesses through adapters and common contracts.

Integration work must distinguish:

- Detected.
- Installed.
- Configured.
- Available.
- Compatible.
- Tested.
- Verified.

These statuses must never be conflated.

User-installed software is not proof of a functioning Frankenstein integration.

## 8. Token and context efficiency policy

The ecosystem must avoid accumulating optimization layers that collectively make execution more expensive.

### 8.1 Assign ownership

| Operation | Primary owner |
|---|---|
| Source discovery and selection | Context Engine |
| Context deduplication | Context Engine |
| Context budgeting | Context Engine |
| Semantic compression policy | Context Engine |
| Command-output reduction | RTK or equivalent |
| Repository snapshot creation | Repomix or equivalent |
| Code intelligence | TokenSave or equivalent |
| Persistent memory | Hindsight or equivalent |
| Structured knowledge | OpenWiki or equivalent |
| Task coordination | Orchestration Engine |

These are ownership assignments, not mandatory dependencies.

### 8.2 Avoid redundant processing

Before invoking an optimizer:

- Determine whether the content is already optimized.
- Check whether another component has performed the same transformation.
- Reuse valid results.
- Avoid repeatedly summarizing summaries without a reason.
- Preserve original content for recovery.
- Measure transformation overhead.

### 8.3 Optimize the complete task

A reduction in prompt tokens is useful only if the full task becomes more efficient without unacceptable quality loss.

Evaluate:

- Preparation cost.
- Transformation cost.
- Execution cost.
- Validation cost.
- Rework.
- Final task quality.

## 9. Configuration and activation

Integrations should be managed through consistent configuration.

Conceptual configuration properties include:

- Integration identity and version.
- Classification.
- Enabled state.
- Activation conditions.
- Supported projects and task types.
- Execution mode.
- Required capabilities.
- Permission requirements.
- Resource limits.
- Timeout and retry behavior.
- Fallback strategy.
- Telemetry and privacy settings.

Project-specific configuration may override optional integration preferences where permitted.

Security and authorization rules cannot be weakened by project configuration or agent decisions.

Defaults should minimize user configuration. Advanced controls should remain available without becoming mandatory setup work.

## 10. Failure handling and fallbacks

Integrations must not become unnecessary single points of failure.

Each integration must define:

- Availability checks.
- Timeout behavior.
- Failure classification.
- Bounded retries.
- Safe fallback.
- Partial-result handling.
- Version compatibility.
- Recovery behavior.

Examples:

- If RTK is unavailable, use normal command execution.
- If semantic compression fails validation, use less-compressed or original context.
- If TokenSave is unavailable, use ordinary repository search and file retrieval.
- If Repomix is unavailable, use selective retrieval or another supported packaging method.
- If persistent memory is unavailable, continue with current task and project context.
- If a workflow integration fails, use a simpler approved workflow where possible.

Fallbacks must not bypass permissions, security, or explicit task requirements.

## 11. Security and privacy requirements

Every integration must follow Frankenstein's security architecture.

Requirements:

- Least-privilege access.
- Explicit authorization.
- Project and task isolation.
- Secure credential references.
- No secret exposure through prompts or ordinary logs.
- Output redaction.
- Controlled network and file-system access.
- Review of telemetry and data retention.
- Safe treatment of untrusted content.
- Auditability for consequential operations.

An integration must not receive unrestricted access simply because it is installed.

Cloud-based integrations require appropriate authorization and data-sharing controls.

## 12. Testing and evaluation

Every integrated capability must be evaluated independently and as part of a complete task.

### Functional tests

- Installation and discovery.
- Configuration.
- Capability invocation.
- Input and output contracts.
- Version compatibility.
- Failure handling.

### Security tests

- Credential isolation.
- Permission enforcement.
- Project boundaries.
- Secret leakage.
- Network and file access.
- Untrusted-content handling.

### Performance tests

- Token savings.
- Preparation latency.
- Execution latency.
- Compute use.
- Memory consumption.
- Integration overhead.

### Quality tests

- Task success.
- Requirement preservation.
- Output correctness.
- Compression information loss.
- Regression and rework.

### Combined evaluation

Compare:

1. Baseline execution without the integration.
2. Execution with the integration.
3. Execution with other relevant optimizations enabled.

The combined configuration must be evaluated because individually beneficial integrations can become counterproductive when stacked.

## 13. Integration priority

Initial evaluation priority:

| Priority | Integration | Primary reason |
|---|---|---|
| High | RTK | Broad command-output token savings |
| High | TokenSave | Code intelligence and context retrieval |
| High | LLMLingua / LLMLingua-2 | Context compression |
| High | Hindsight | Persistent memory |
| Medium | Repomix | Broad repository analysis and handoff |
| Medium | Caveman | Interaction efficiency |
| Medium | OpenWiki | Structured knowledge |
| Medium | Shared agent skills | Reusable capabilities |
| Medium | OpenSpec | Specification lifecycle |
| Medium | BMAD-METHOD | Structured development workflows |
| Evaluate overlap | Instructify | Instruction optimization |

These priorities indicate evaluation order, not guaranteed adoption. Evidence may change them.

Harness integration work is coordinated with Phase 6, while capability evaluation can begin during earlier phases.

## 14. Implementation sequence

1. Establish integration capability and ownership contracts.
2. Inventory existing project tools and installed harnesses.
3. Evaluate RTK, including OMP and Hermes integration targets.
4. Evaluate TokenSave and its useful MCP capabilities.
5. Integrate context optimization through the Context Engine.
6. Evaluate LLMLingua and other semantic compression approaches.
7. Define memory and structured-knowledge ownership.
8. Evaluate Hindsight and OpenWiki.
9. Evaluate repository packaging and Repomix.
10. Evaluate Caveman and Instructify for overlap.
11. Evaluate BMAD-METHOD, OpenSpec, and shared skills.
12. Integrate useful capabilities with the Orchestration Engine.
13. Complete security, performance, and quality testing.
14. Continuously reassess integrations based on measured value.

## 15. Acceptance criteria

The integration strategy is successful when:

- Every integration has a defined capability and owner.
- Duplicate capabilities and overlapping processing are controlled.
- Default-enabled capabilities provide broad value without unnecessary overhead.
- Task-conditional capabilities activate automatically when useful.
- User configuration is minimized.
- Integrations respect project and task isolation.
- Credentials and sensitive information remain protected.
- Failures have safe and bounded fallbacks.
- Token, latency, compute, quality, and maintenance costs are measurable.
- Combined integration configurations are tested.
- Unsupported or unverified capabilities are clearly identified.
- Integrations that no longer provide sufficient value can be disabled or replaced.

The objective is a coherent, high-value ecosystem that gives Frankenstein more useful capabilities without turning the platform into a collection of redundant tools.