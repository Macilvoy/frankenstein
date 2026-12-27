# Model and Harness Routing

- **Status:** Implemented operational baseline; broader validation ongoing
- **Phase:** 5 — Orchestration Engine
- **Related specifications:** `ARCHITECTURE.md`, `CONTEXT_ENGINE.md`, `ECOSYSTEM_AND_INTEGRATION_STRATEGY.md`, `ORCHESTRATION_ENGINE.md`, `SECRET_AND_CREDENTIAL_MANAGEMENT.md`

## 1. Purpose

Model and Harness Routing selects the most appropriate execution capability for each task or subtask.

It determines whether work should be performed through:

- A direct model API.
- An agent harness.
- A specialized execution environment.
- A local model.
- A cloud model.
- A fallback execution path.

Its purpose is to achieve the best practical combination of task quality, reliability, efficiency, privacy, and latency.

**Efficiency is the primary optimization objective. Quality, correctness, reliability, security, and explicit user constraints are mandatory requirements.**

Users should not need to understand model names, provider APIs, harness configuration, context limits, or routing rules to get useful results.

Frankenstein should handle these decisions automatically whenever safe and possible.

## 2. Architectural ownership

Model and Harness Routing owns:

- Model and harness capability discovery.
- Provider and harness availability.
- Capability metadata.
- Model and harness compatibility.
- Execution candidate generation.
- Candidate evaluation and ranking.
- Routing decisions.
- Local-versus-cloud selection.
- Fallback candidate selection.
- Routing policy and constraints.
- Routing performance history.
- Capability and availability monitoring.

The Orchestration Engine owns task planning, role assignment, execution coordination, retries, escalation policy, and task lifecycle.

The Context Engine owns context retrieval, preparation, compression, and budgeting.

Harness adapters own communication with their respective harnesses.

Harnesses retain their native execution loops.

The routing subsystem must not become a second orchestration engine.

## 3. Core principles

1. **Capability over popularity:** Select based on task requirements, not model reputation alone.
2. **Evidence over assumptions:** Use measured performance and verified compatibility where available.
3. **Local-first:** Prefer local execution when it meets requirements.
4. **Quality-constrained efficiency:** Optimize total task cost without compromising acceptance criteria.
5. **Adaptive selection:** Learn from task outcomes and measured performance.
6. **Provider independence:** Avoid unnecessary dependence on a single provider.
7. **Harness independence:** Use stable adapters and capability contracts.
8. **Graceful fallback:** Maintain alternatives when execution capabilities fail.
9. **Security-aware routing:** Respect data-sharing, credential, and permission restrictions.
10. **Transparent uncertainty:** Distinguish verified capabilities from estimates and assumptions.
11. **Minimal configuration burden:** Automatically handle routine technical decisions.
12. **No unnecessary complexity:** Do not invoke a harness when direct model execution is sufficient.

## 4. Routing architecture

Conceptual routing pipeline:

```text
Task / Subtask
      |
      v
Capability Requirements
      |
      v
Candidate Discovery
      |
      v
Compatibility Filtering
      |
      v
Security and Policy Filtering
      |
      v
Capability and Quality Evaluation
      |
      v
Cost / Latency / Resource Evaluation
      |
      v
Candidate Ranking
      |
      v
Selected Execution Capability
      |
      v
Adapter / Provider Dispatch
      |
      v
Execution Result
      |
      v
Outcome and Performance Feedback
```

A candidate that violates a mandatory requirement must be excluded, regardless of its performance score.

## 5. Capability model

Routing must reason about capabilities rather than relying exclusively on model or harness names.

### 5.1 Model capabilities

Potential model metadata includes:

- Reasoning capability.
- Coding capability.
- Instruction following.
- Structured output reliability.
- Tool calling.
- Vision.
- Audio.
- Long-context support.
- Multilingual capability.
- Context window.
- Maximum output tokens.
- Streaming support.
- JSON or schema-constrained output.
- Local availability.
- Provider availability.

### 5.2 Harness capabilities

Potential harness metadata includes:

- Native agent execution.
- Repository understanding.
- File modification.
- Terminal execution.
- Tool integrations.
- MCP support.
- Multi-agent support.
- Persistent session support.
- Context management.
- Permission controls.
- Approval workflows.
- Streaming.
- Headless execution.
- Automation support.
- Local execution.
- Cloud execution.

### 5.3 Execution compatibility

A model and harness must be evaluated as an execution combination when their behavior depends on each other.

For example, a model may support tool calling through an API but not through a particular harness configuration.

Do not infer end-to-end capability from a model's advertised feature alone.

### 5.4 Capability confidence

Every capability should carry an evidence status:

- **Verified:** Confirmed through an actual successful test.
- **Detected:** Identified from installed software or provider metadata.
- **Configured:** Configuration exists, but end-to-end operation is not yet verified.
- **Inferred:** Reasonably estimated from available information.
- **Unknown:** No reliable evidence.

Routing must not treat inferred or unknown capabilities as verified.

## 6. Candidate discovery and registry

Maintain a registry of available models, providers, harnesses, and execution combinations.

The registry should support:

- Discovery.
- Registration.
- Capability metadata.
- Availability.
- Compatibility.
- Version information.
- Configuration status.
- Credential references.
- Resource requirements.
- Historical performance.
- Verification status.

Candidate discovery should be incremental and cache stable metadata.

Avoid repeated expensive discovery operations when no relevant configuration or environment changes have occurred.

### 6.1 Candidate lifecycle

Conceptual states:

```text
Discovered
    |
    v
Inspected
    |
    v
Configured
    |
    v
Capability Tested
    |
    v
Available
    |
    v
Monitored
    |
    +----> Degraded
    |
    +----> Unavailable
```

Installation, configuration, availability, compatibility, and verification are distinct states.

The presence of a harness executable does not prove that its model connection works.

## 7. Harness compatibility baseline

The active adapter baseline is:

| Harness | Implementation | Live verification |
|---|---|---|
| Codex | Implemented | End-to-end execution validated |
| Hermes | Implemented | Standalone and coordinator execution validated |
| Oh My Pi (OMP) | Implemented | Standalone and coordinator execution validated |

Claude Code, Pi, Antigravity, and Mistral Vibe are deferred compatibility targets. ChatGPT is not an active adapter target. OpenCode is excluded.

Hermes and OMP use one-shot process adapters. Their native processes are monitored during execution, but automatic recovery across Frankenstein restarts is not guaranteed.

The registry must preserve the distinction between installed, configured, detected, compatible, tested, and verified.

### 7.1 Harness selection

Use a harness when its native execution capabilities materially improve the task.

Examples:

- Repository modification requiring an agentic coding workflow.
- Multi-step terminal and file operations.
- Harness-native tool integrations.
- Persistent interactive development sessions.
- Specialized approval and permission controls.

Prefer direct model execution for tasks that do not need harness functionality.

### 7.2 Harness-native behavior

Frankenstein must not replace a harness's internal agent loop.

It may:

- Start and configure a harness.
- Supply authorized context and instructions.
- Provide task-specific constraints.
- Monitor execution.
- Collect outputs and status.
- Cancel or terminate execution according to policy.

It must not unnecessarily reproduce internal harness planning, tool dispatch, or agent coordination.

## 8. Task requirements and candidate filtering

Every routing request should contain the relevant requirements.

Possible inputs:

- Task and role objectives.
- Required capabilities.
- Required output format.
- Context size.
- Project and checkout scope.
- Privacy constraints.
- Local-only requirements.
- Tool requirements.
- Latency target.
- Resource budget.
- Cost constraints.
- Availability requirements.
- User preferences.
- Execution history.

### 8.1 Hard constraints

Hard constraints must be enforced before ranking.

Examples:

- Local-only execution.
- Required vision or tool capability.
- Mandatory structured output.
- Context-window sufficiency.
- Credential and permission restrictions.
- Provider restrictions.
- Required harness.
- Explicit user choice.
- Data residency or privacy constraints.

A candidate that violates a hard constraint is ineligible.

### 8.2 Soft preferences

Soft preferences may influence ranking:

- Lower latency.
- Lower cost.
- Higher expected quality.
- Greater reliability.
- Lower resource consumption.
- Familiar harness behavior.
- Better historical performance.

Soft preferences must never override hard constraints.

## 9. Candidate ranking

Rank eligible candidates according to expected total task efficiency.

Consider:

- Expected task success.
- Output quality.
- Reliability.
- Latency.
- Input and output token cost.
- Context preparation overhead.
- Harness startup overhead.
- Local compute consumption.
- Cloud API cost.
- Expected retries.
- Expected validation and rework.
- Privacy and operational risk.

Do not optimize only for the cheapest token price or fastest response.

A candidate with lower inference cost but substantially higher failure and rework rates may be less efficient overall.

### 9.1 Quality constraints

Quality must be treated as a constraint, not merely another interchangeable score.

Candidates that cannot reasonably meet required quality should not win solely through lower cost.

Use task-specific evidence wherever available.

### 9.2 Historical performance

Maintain performance evidence by relevant dimensions:

- Model.
- Harness.
- Model-harness combination.
- Task category.
- Role.
- Context size.
- Execution configuration.
- Local or cloud environment.

Avoid treating aggregate benchmark scores as universally predictive of every task.

### 9.3 Cold-start behavior

When no historical evidence exists:

1. Filter by known capabilities and hard constraints.
2. Prefer verified, available candidates.
3. Consider resource and privacy requirements.
4. Select a conservative candidate.
5. Record the outcome.
6. Update confidence after successful validation.

Do not invent performance measurements.

## 10. Local-first and cloud escalation

Local-first is the default policy, subject to task requirements.

### 10.1 Local execution

Prefer local models and harnesses when they meet:

- Capability requirements.
- Context requirements.
- Quality expectations.
- Reliability expectations.
- Latency and resource constraints.

Account for local hardware utilization, memory, concurrency, and contention.

### 10.2 Cloud execution

Cloud execution is appropriate when it offers a meaningful advantage or local execution cannot meet requirements.

Before sending project information to a cloud provider:

- Apply project privacy policy.
- Check data-sharing restrictions.
- Verify authorization.
- Apply context minimization.
- Redact secrets.
- Use approved credentials.

### 10.3 Escalation

Escalation may be initiated by the Orchestration Engine when:

- Local execution fails.
- Validation indicates insufficient quality.
- A required capability is unavailable.
- The task exceeds local resource limits.
- The expected benefit justifies additional cost.

Routing supplies alternative candidates. The Orchestration Engine decides whether and when to escalate.

Escalation must respect task budgets and approval requirements.

### 10.4 Avoid unnecessary escalation

Do not move to a more expensive model merely because a task is difficult.

First determine whether the problem is caused by:

- Missing context.
- Incorrect instructions.
- Tool failure.
- Harness incompatibility.
- Invalid output constraints.
- Resource exhaustion.
- Actual model capability limitations.

Choose the appropriate recovery action.

## 11. Fallback and availability

Maintain eligible fallback candidates when practical.

Fallback may change:

- Provider.
- Model.
- Harness.
- Execution mode.
- Local versus cloud execution, subject to policy.

Fallback must preserve:

- Task objective.
- Acceptance criteria.
- Project scope.
- Security requirements.
- Required capabilities.
- User constraints.

A fallback is not valid if it silently removes a required capability or weakens a security boundary.

### 11.1 Circuit breaking

Temporarily suppress repeatedly failing candidates when evidence indicates an ongoing outage or persistent incompatibility.

Circuit breakers should:

- Be scoped to the affected provider or execution combination.
- Use bounded recovery checks.
- Avoid permanently excluding recovered candidates.
- Preserve diagnostic information.

### 11.2 Timeouts

Timeouts should be configurable by operation type and task requirements.

Distinguish:

- Discovery timeout.
- Connection timeout.
- Startup timeout.
- First-token timeout.
- Execution timeout.
- Overall task deadline.

A routing timeout must not silently terminate unrelated task work.

## 12. Resource and concurrency awareness

Routing should consider:

- Available system memory.
- GPU memory.
- CPU capacity.
- Model loading requirements.
- Active model instances.
- Context size.
- Concurrency.
- Local inference throughput.
- Provider rate limits.
- API quotas.

Do not assume that a model is usable merely because it appears in a registry.

Avoid loading large local models when another already-loaded candidate can meet the requirements.

Resource measurements should be treated as time-sensitive and refreshed when necessary.

## 13. Context compatibility

Routing must communicate model and harness constraints to the Context Engine.

Relevant metadata includes:

- Input context limit.
- Output token limit.
- Effective available context.
- Context format support.
- System instruction constraints.
- Tool schema compatibility.
- Multimodal input support.

The Context Engine owns context preparation and optimization.

Routing must not independently truncate or compress context.

If context cannot fit safely, request context re-preparation or choose another eligible candidate.

Mandatory requirements and security constraints must never be discarded to fit a context window.

## 14. Credentials and authorization

Routing must use credential references and authorized provider access.

It must not:

- Store raw secrets in routing metadata.
- Expose credentials to unrelated harnesses.
- Reuse credentials across unauthorized project scopes.
- Bypass credential approval or access controls.
- Include secrets in routing logs.

Credential delivery is handled through the credential management subsystem and the relevant adapter.

A candidate without valid authorized access is unavailable for execution.

## 15. Routing configuration

Configuration should expose meaningful user controls without requiring users to understand every technical parameter.

Potential settings:

- Execution policy: automatic, local-only, cloud-allowed.
- Preferred models or harnesses.
- Explicit model or harness overrides.
- Provider restrictions.
- Resource budgets.
- Cost limits.
- Latency targets.
- Concurrency limits.
- Fallback policy.
- Privacy restrictions.
- Capability requirements.

Automatic routing should be the default.

Explicit user choices and mandatory security policies take precedence over automatic ranking.

Avoid excessive configuration options that create unnecessary user decisions.

## 16. Feedback and continuous improvement

Routing decisions should be evaluated against actual task outcomes.

Collect:

- Selected candidate.
- Eligible alternatives.
- Selection rationale.
- Capability confidence.
- Execution outcome.
- Validation outcome.
- Latency.
- Token usage.
- Resource consumption.
- Cost.
- Retry and escalation history.
- Final task quality.

Use these observations to improve future routing.

Do not allow noisy or insufficient evidence to produce unstable routing behavior.

Changes to ranking policies should be measurable and reversible.

Avoid routing changes that improve one benchmark while degrading overall task success or efficiency.

## 17. Observability

Routing diagnostics should expose:

- Candidate discovery status.
- Capability evidence.
- Compatibility status.
- Availability.
- Eligibility filtering.
- Selected model and harness.
- Selection rationale.
- Fallback decisions.
- Escalation events.
- Resource estimates.
- Actual execution measurements.
- Routing failures.

Sensitive information must be redacted.

The system should explain decisions in concise, user-understandable terms without requiring users to inspect technical logs.

## 18. Testing strategy

### Unit tests

- Capability metadata.
- Candidate filtering.
- Hard constraints.
- Candidate ranking.
- Confidence handling.
- Fallback selection.
- Circuit breakers.
- Resource eligibility.
- Configuration precedence.

### Integration tests

- Provider discovery.
- Model availability.
- Harness discovery.
- Adapter compatibility.
- Credential authorization.
- Context Engine integration.
- Orchestration Engine integration.
- Local and cloud execution.
- Fallback behavior.

### Security tests

- Unauthorized provider access.
- Credential isolation.
- Project privacy restrictions.
- Secret leakage.
- Invalid permission escalation.
- Cloud data-sharing restrictions.

### Performance tests

- Discovery overhead.
- Routing latency.
- Candidate ranking overhead.
- Local resource contention.
- Model loading overhead.
- Fallback latency.
- Total task efficiency.

### Evaluation tests

Use representative tasks to compare:

- Direct model execution.
- Harness-based execution.
- Local execution.
- Cloud execution.
- Different model-harness combinations.
- Automatic versus fixed routing.

Measure quality, successful completion, total cost, latency, and rework.

## 19. Implementation sequence

1. Define model, provider, harness, and execution capability contracts.
2. Implement registry and discovery interfaces.
3. Implement capability confidence and availability tracking.
4. Add hard-constraint filtering.
5. Add basic candidate selection.
6. Implement direct model and harness adapter dispatch.
7. Integrate credentials and security policies.
8. Integrate Context Engine constraints.
9. Integrate Orchestration Engine requests.
10. Add local resource awareness.
11. Add fallback and circuit breakers.
12. Add performance history and evidence-based ranking.
13. Implement adaptive routing.
14. Add comprehensive compatibility and security testing.

Begin with deterministic, explainable routing. Introduce adaptive ranking only after sufficient evidence is available.

## 20. Acceptance criteria

Model and Harness Routing is ready when:

- Models, providers, and harnesses can be discovered and registered.
- Capability metadata includes evidence and confidence.
- Installed, configured, available, compatible, tested, and verified states are distinct.
- Hard constraints are enforced before ranking.
- Routing selects candidates based on task requirements.
- Direct model execution is supported.
- Harness execution is supported through adapters.
- Native harness execution loops remain intact.
- Local-first behavior works within user and security constraints.
- Cloud escalation respects privacy and authorization.
- Resource availability is considered.
- Context constraints are communicated to the Context Engine.
- Fallback behavior preserves task requirements.
- Credential access remains isolated and authorized.
- Routing decisions are observable and explainable.
- Actual outcomes inform future routing.
- End-to-end tests demonstrate quality-preserving efficiency.

The routing subsystem succeeds when Frankenstein consistently selects the simplest, most efficient execution capability that can reliably satisfy the user's requirements, without exposing the user to unnecessary technical decisions.

## Native model identifier translation

Frankenstein routing targets are harness-qualified (for example,
`codex/<model>`, `hermes/<provider-model>`, and `omp/<provider-model>`).
The Codex, Hermes, and OMP adapters remove only their own leading harness
segment before invoking the native CLI. Provider/model selectors remain intact.
This keeps routing identity namespaced while ensuring the native harness
receives the identifier it understands. Regression tests cover all three
translations.

A shared request fingerprint proves parity only for Frankenstein-owned task
inputs. Native system prompts, tool inventories, context windows, inference
parameters, and actual model-server payloads remain harness/provider-owned
and are explicitly reported as unknown until separately inspected.
