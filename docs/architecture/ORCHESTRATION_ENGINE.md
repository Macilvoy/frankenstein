# Orchestration Engine

- **Status:** Substantial operational baseline implemented; explicit CLI preparation available; independent dispatch-to-result workflow and broader validation remain incomplete
- **Phase:** 5 — Orchestration Engine
- **Related specifications:** `ARCHITECTURE.md`, `CONTEXT_ENGINE.md`, `ECOSYSTEM_AND_INTEGRATION_STRATEGY.md`, `MODEL_AND_HARNESS_ROUTING.md`, `PROJECT_AND_RESOURCE_SYSTEM.md`, `PROJECT_REGISTRY_AND_LOCATIONS.md`, `SECRET_AND_CREDENTIAL_MANAGEMENT.md`

## 1. Purpose

The Orchestration Engine is the central coordination subsystem of Frankenstein.

It transforms a user's intended outcome into a coordinated execution, manages task state, assigns roles, selects execution methods, coordinates agents and tools, handles failures, validates results, and produces the final outcome.

Its purpose is to maximize useful work per unit of resource while minimizing unnecessary complexity and user involvement.

**Efficiency is the primary engineering objective. Simplification is the primary UX objective.** Quality, correctness, completeness, reliability, security, and user control are non-negotiable constraints.

Users should express what they want to accomplish. Frankenstein should determine how to accomplish it.

## 2. Architectural ownership

Frankenstein owns:

- Task lifecycle and state.
- Task planning and decomposition.
- Dependency management.
- Role assignment.
- Execution coordination.
- Scheduling and concurrency.
- Model and harness selection requests.
- Context preparation requests.
- Tool and workflow activation.
- Retry and recovery policies.
- Escalation decisions.
- Permission and approval coordination.
- Result collection.
- Validation and review coordination.
- Final result assembly.

External harnesses retain their own execution loops and internal agent behavior.

Frankenstein must not unnecessarily recreate harness-native planning, coding loops, tool dispatch, or internal agent management.

The Orchestration Engine coordinates harness executions through adapters and stable contracts.

Direct model execution remains available when an external harness is unnecessary or inefficient.

## 3. Design principles

1. **Outcome-oriented:** Plan around the user's intended result and acceptance criteria.
2. **Efficiency-first:** Minimize total tokens, latency, compute, cost, external calls, rework, and user effort.
3. **Quality-preserving:** Do not sacrifice correctness or completeness for speed or token savings.
4. **Local-first:** Prefer local execution when it meets task requirements.
5. **Capability-aware:** Select execution methods according to actual task needs and available capabilities.
6. **Adaptive:** Adjust plans based on results, failures, resource budgets, and new information.
7. **Bounded:** Prevent uncontrolled retries, agent loops, tool calls, and resource consumption.
8. **Observable:** Preserve enough execution information for diagnosis and evaluation.
9. **Secure:** Enforce project isolation, credential scopes, authorization, and approval requirements.
10. **Harness-independent:** Coordinate external systems through adapters rather than coupling orchestration to their internals.
11. **Minimal user involvement:** Automate routine technical decisions while preserving meaningful user control.
12. **Recoverable:** Support safe interruption, cancellation, and recovery.

## 4. System boundaries

The Orchestration Engine coordinates other subsystems.

| Subsystem | Responsibility |
|---|---|
| Context Engine | Retrieve, select, compress, and assemble context |
| Model and Harness Routing | Select appropriate models and execution harnesses |
| Project and Resource System | Resolve project identity, configuration, and resources |
| Credential Management | Authorize and deliver credentials securely |
| Policy and Safety | Enforce policy and permission constraints |
| Integrations | Provide specialized tools and capabilities |
| Workflow System | Provide reusable execution procedures |
| Evaluation and Observability | Measure execution quality and efficiency |

The Orchestration Engine consumes these capabilities through defined interfaces. It must not create parallel implementations of their responsibilities.

## 5. Task lifecycle

Every task follows an explicit lifecycle.

Conceptual states:

```text
Created
  |
  v
Validated
  |
  v
Context Resolution
  |
  v
Planning
  |
  v
Ready
  |
  v
Executing
  |
  +------> Waiting
  |          |
  |          v
  |       Executing
  |
  +------> Review
  |          |
  |          +----> Executing (revision)
  |          |
  |          v
  |       Completed
  |
  +------> Escalation
  |          |
  |          +----> Executing
  |          |
  |          v
  |       Waiting for Approval
  |
  +------> Failed
  |
  +------> Cancelled
```

This is a conceptual lifecycle. The implementation must define valid transitions, terminal states, and recovery rules.

### 5.1 Task creation

Capture:

- User request.
- Intended outcome.
- Explicit requirements.
- Acceptance criteria when available.
- Project and checkout scope.
- User constraints.
- Relevant authorization requirements.

Do not require users to supply technical details that Frankenstein can safely determine.

Ask for clarification only when a missing decision materially affects correctness, safety, or execution.

### 5.2 Validation

Before planning:

- Validate the task request.
- Resolve project identity and checkout location.
- Verify relevant configuration and resources.
- Identify sensitive or consequential actions.
- Identify missing permissions.
- Check resource and execution constraints.

Do not start an execution with unresolved mandatory security or authorization requirements.

### 5.3 Planning

Construct an execution plan appropriate to task complexity.

A plan may contain:

- One direct execution.
- Sequential steps.
- Parallel independent subtasks.
- Specialized agent roles.
- Tool operations.
- Research and implementation stages.
- Review and validation stages.

Simple tasks should remain simple. Do not introduce multi-agent workflows or extensive planning when a direct execution is sufficient.

### 5.4 Execution

Execute according to dependencies and resource constraints.

The Orchestration Engine manages:

- Dispatch.
- Scheduling.
- Task state.
- Execution timeouts.
- Cancellation.
- Result collection.
- Progress tracking.
- Dependency readiness.

The harness retains its own internal execution behavior.

### 5.5 Review and validation

Validate results against explicit requirements.

Depending on task risk and complexity, validation may include:

- Automated tests.
- Static checks.
- Structured-output validation.
- Acceptance-criteria checks.
- Independent review.
- Security review.
- Evidence verification.

Do not require redundant review steps that add cost without meaningful quality improvement.

### 5.6 Completion

A task is complete only when its acceptance conditions are satisfied or its outcome is explicitly reported as partial.

The final result should distinguish:

- Completed work.
- Verified work.
- Unverified work.
- Remaining limitations.
- Required user action.

Never claim successful execution without evidence.

## 6. Task decomposition

Decompose tasks only when doing so improves execution.

### 6.1 Decomposition criteria

Consider:

- Task complexity.
- Number of independent deliverables.
- Dependencies.
- Different required capabilities.
- Parallelization opportunities.
- Context-window limitations.
- Risk and verification requirements.
- Expected coordination overhead.

Avoid decomposition when a single execution is simpler, faster, and sufficiently reliable.

### 6.2 Subtask contract

Each subtask should define:

- Unique task identity.
- Parent task identity.
- Objective.
- Inputs and required context.
- Acceptance criteria.
- Execution role.
- Dependencies.
- Resource budget.
- Permission requirements.
- Expected outputs.
- Validation requirements.

Subtasks must have explicit ownership and bounded scope.

### 6.3 Parallel execution

Parallelize independent work when the expected time or quality benefit exceeds coordination overhead.

Requirements:

- Explicit dependency graph.
- Project and task isolation.
- Controlled concurrency.
- Resource budgets.
- Clear output ownership.
- Conflict detection.
- Deterministic result collection where practical.

Do not parallelize operations that mutate the same resources without an appropriate coordination strategy.

### 6.4 Result integration

Subtask outputs must be validated before integration.

The parent task must detect:

- Missing outputs.
- Contradictory conclusions.
- Duplicate work.
- Unresolved dependencies.
- Conflicting file modifications.
- Unsupported claims.

Agent outputs are evidence and proposals, not automatically trusted truth.

## 7. Roles and agent coordination

Roles describe responsibilities, not necessarily separate models or processes.

Possible roles include:

- Planner.
- Implementer.
- Researcher.
- Reviewer.
- Tester.
- Architect.
- Security reviewer.

The system should assign only the roles required for a task.

A single agent may perform multiple roles when that is efficient and sufficiently reliable.

Separate agents are justified when independent reasoning, specialized capabilities, parallelism, or reduced bias provide meaningful value.

### 7.1 Role assignment

Select roles based on:

- Task requirements.
- Required capabilities.
- Available harnesses.
- Context needs.
- Security scope.
- Cost and latency.
- Evidence of role effectiveness.

### 7.2 Agent isolation

Each execution must have explicit:

- Task scope.
- Project scope.
- Context scope.
- Permission scope.
- Credential allowlist.
- Resource budget.

Agents must not inherit unrestricted permissions or credentials from other agents.

Reviewers should not receive executor credentials by default.

### 7.3 Communication

Agent communication should minimize unnecessary context transfer.

Prefer:

- Structured results.
- Relevant evidence.
- File and symbol references.
- Explicit unresolved questions.
- Concise progress updates.

Avoid repeatedly transmitting entire conversations or repositories.

## 8. Model and harness routing

The Orchestration Engine requests execution capability from Model and Harness Routing.

It provides:

- Task objective.
- Role requirements.
- Capability requirements.
- Context constraints.
- Security requirements.
- Latency and resource constraints.
- Execution mode preferences.

Routing determines the appropriate model or harness.

The Orchestration Engine remains responsible for task-level execution policy and result coordination.

Routing details are defined in `MODEL_AND_HARNESS_ROUTING.md`.

## 9. Context coordination

The Orchestration Engine requests context from the Context Engine for each execution role.

It provides:

- Task and subtask requirements.
- Project and checkout identity.
- Role.
- Acceptance criteria.
- Model or harness constraints.
- Context budget.
- Source restrictions.
- Security metadata.

The Context Engine decides what information is needed and prepares it.

The Orchestration Engine must not independently assemble a competing context representation.

If execution reveals missing information, it requests additional context through the Context Engine.

Context expansion must be bounded and should not repeatedly retrieve unchanged information.

## 10. Tool and workflow activation

The Orchestration Engine determines which specialized capabilities are useful for a task.

Examples include:

- Repository and code intelligence.
- Terminal execution.
- Web research.
- Memory retrieval.
- Specification workflows.
- Test and validation tools.
- RTK command-output optimization.
- Repository packaging.
- Semantic compression.

Use broadly useful, safe capabilities by default. Activate task-specific tools only when they materially improve the result.

Before invoking a tool, consider:

- Expected value.
- Execution cost.
- Permissions.
- Side effects.
- Failure behavior.
- Whether its result is already available.

Avoid redundant tool calls and repeated work.

## 11. Scheduling and resource management

Execution scheduling must account for:

- Dependencies.
- Priority.
- Model and harness availability.
- Local compute capacity.
- Cloud resource limits.
- Token budgets.
- API budgets.
- Latency targets.
- Concurrency limits.
- User deadlines where available.

Resource limits must apply across the task and its subtasks.

### 11.1 Efficiency decisions

The system should choose execution plans that minimize expected total cost.

Relevant considerations include:

- Context preparation overhead.
- Model inference cost.
- Harness startup time.
- Tool invocation cost.
- Parallelization overhead.
- Validation cost.
- Expected rework.
- Failure probability.

A faster individual operation is not necessarily a more efficient task plan.

### 11.2 Local-first policy

Prefer local execution when quality, capability, and reliability requirements are met.

Escalate to cloud execution when:

- Required capabilities are unavailable locally.
- Local execution cannot meet quality requirements.
- Resource or time constraints justify escalation.
- A cloud model offers a meaningful expected improvement.

Cloud escalation must follow authorization and data-sharing requirements.

## 12. Retry and recovery

Retries must be bounded and evidence-driven.

Before retrying:

1. Classify the failure.
2. Determine whether it is transient or persistent.
3. Check whether the failure is recoverable.
4. Identify what must change.
5. Confirm that the retry remains within task budgets.

Do not repeat identical failing operations without a reason.

### 12.1 Retry categories

Examples:

- Transient provider or network failure.
- Temporary harness unavailability.
- Tool timeout.
- Invalid structured output.
- Failed validation.
- Missing context.
- Execution environment failure.

Each category should have an appropriate recovery strategy.

### 12.2 Escalation

Escalation may involve:

- More capable model.
- Different harness.
- Additional context.
- Specialized tool.
- Human review.
- Explicit user approval.

Escalation must not silently increase permissions, change credential identity, or bypass security controls.

### 12.3 Recovery

Persist enough task state to recover from:

- Process interruption.
- Application restart.
- Provider failure.
- Harness failure.
- Temporary network loss.

Recovery must prevent duplicate destructive operations and unsafe repeated side effects.

## 13. Approvals and user control

Routine technical decisions should be automated.

Explicit approval is required when an action crosses an applicable authorization boundary, including sensitive, destructive, financial, privacy-related, or otherwise consequential operations.

The system must:

- Explain the action and its consequences.
- Identify relevant scope.
- Request the appropriate approval.
- Record the decision.
- Avoid proceeding before approval.
- Never treat an agent's own approval as user authorization.

Approval state must be associated with the relevant action and task.

An approval for one operation must not automatically authorize unrelated operations.

## 14. Task state and persistence

Task state must support:

- Creation and validation.
- Planning and dependencies.
- Execution progress.
- Role and agent assignments.
- Tool operations.
- Approval state.
- Retry and escalation history.
- Intermediate results.
- Final artifacts.
- Completion and failure status.

State must be persisted safely and associated with the correct project and checkout.

Secrets and raw credential values must never be stored in task state.

The task lifecycle should be recoverable without treating partial results as completed work.

## 15. Result validation

Validation should be proportional to risk and complexity.

Possible validation layers:

1. Structural validity.
2. Requirement coverage.
3. Functional correctness.
4. Test results.
5. Security checks.
6. Independent review.
7. Final acceptance evaluation.

The system should reuse trustworthy validation results where their inputs have not changed.

Avoid running the same expensive check repeatedly without a meaningful reason.

A task may be reported as complete only when its defined acceptance conditions are satisfied.

## 16. Observability and metrics

The Orchestration Engine should record task-level metrics.

### Task outcomes

- Completion rate.
- Success rate.
- Partial completion rate.
- Failure categories.
- Validation results.
- User acceptance where available.

### Efficiency

- Total tokens.
- Tokens per successful task.
- Model and harness execution cost.
- Local versus cloud usage.
- Total latency.
- Time to first token.
- Generation throughput.
- Tool and retrieval overhead.
- Compute consumption.
- API cost.
- Retry and rework cost.

### Coordination

- Number of subtasks.
- Number of agents and roles.
- Parallel execution efficiency.
- Coordination overhead.
- Duplicate work.
- Escalation frequency.
- Context expansion frequency.

### Reliability

- Provider and harness availability.
- Timeout frequency.
- Recovery success.
- State consistency.
- Unresolved task count.

Metrics must distinguish measured values, estimates, and unavailable values.

## 17. Security and isolation

The Orchestration Engine must enforce:

- Project isolation.
- Checkout pinning.
- Task ownership.
- Role-level authorization.
- Explicit tool permissions.
- Credential isolation.
- User approval requirements.
- Secret redaction.
- Auditability.
- Safe cancellation and recovery.

Agents cannot independently expand their permissions.

External harnesses and tools must receive only the access required for their specific execution.

Security decisions remain authoritative even when they conflict with efficiency or convenience.

## 18. Failure handling

The Orchestration Engine must define safe behavior for:

- Invalid task requests.
- Missing project context.
- Missing resources.
- Unavailable models or harnesses.
- Failed tool operations.
- Invalid agent outputs.
- Context preparation failure.
- Budget exhaustion.
- Conflicting subtask results.
- Approval denial.
- Process interruption.
- Cancellation.
- Persistence failure.

Failure handling must preserve task state and report incomplete work accurately.

Never silently substitute an execution method that violates requirements or security constraints.

## 19. Testing strategy

### Unit tests

- Task state transitions.
- Planning and decomposition.
- Dependency management.
- Role assignment.
- Scheduling.
- Budget enforcement.
- Retry policies.
- Escalation decisions.
- Result aggregation.
- Validation coordination.

### Integration tests

- Context Engine integration.
- Model and Harness Routing integration.
- Project and resource resolution.
- Credential authorization.
- Tool activation.
- Harness adapter dispatch.
- Result and artifact collection.
- Task persistence and recovery.

### Security tests

- Project isolation.
- Task isolation.
- Agent permission boundaries.
- Credential allowlists.
- Approval enforcement.
- Secret leakage.
- Unauthorized tool invocation.
- Recovery after interruption.

### Efficiency tests

Compare execution strategies across representative tasks.

Measure complete-task quality, cost, latency, and rework.

Verify that parallelization, additional agents, and validation steps provide sufficient value to justify their overhead.

## 20. Implementation sequence

1. Define task and execution state contracts.
2. Implement task creation, validation, and persistence.
3. Integrate project and checkout resolution.
4. Implement basic planning and direct execution.
5. Integrate Context Engine requests.
6. Integrate Model and Harness Routing.
7. Implement role assignment and execution dispatch.
8. Add dependency graphs and bounded parallel execution.
9. Implement result collection and validation.
10. Add retries, recovery, and escalation.
11. Integrate approval and permission coordination.
12. Integrate workflows and specialized tools.
13. Add task-level observability and efficiency measurement.
14. Complete security and end-to-end integration tests.

Implementation should begin with the simplest useful execution path and expand only when additional coordination provides measurable value.

## 21. Acceptance criteria

### Current implementation status

The repository implements durable task lifecycle and PostgreSQL persistence,
typed task analysis, explicit approval/revocation, evidence-backed target
discovery, role/routing configuration, planning bridges, project-context
validation, atomic READY preparation, worker claims/leases/checkpoints,
authorization rechecks, execution coordination, and recovery boundaries.
The CLI exposes target discovery, structured submission, task inspection,
and explicit preparation.

The preparation command does not dispatch work. The reusable
`WorkerService` process boundary exists and is independent of the CLI, but
host installation/supervision, operator-facing worker controls, and complete
adapter-independent recovery are not finished. Codex supports documented
reconciliation/Windows reattachment paths; Hermes/OMP process handles are
memory-local and are not automatically redispatched after restart. Managed
credential delivery remains disabled pending a trusted isolated broker and
real output-sink verification.

The latest user-reported local regression suite passes 1,349 tests with
18 skipped and 2 expected registry-recovery warnings. Live PostgreSQL
integration evidence is recorded separately in `ROADMAP.md`. Neither result
alone establishes complete real-world task lifecycle validation.

The Orchestration Engine is ready when:

- A user request can become a tracked task.
- Tasks have explicit lifecycle states.
- Project and checkout scope are resolved correctly.
- Simple tasks can execute without unnecessary decomposition.
- Complex tasks can be decomposed with explicit dependencies.
- Roles are assigned according to required capabilities.
- Models and harnesses are selected through the routing subsystem.
- Context is prepared through the Context Engine.
- External harnesses retain their native execution loops.
- Tool and workflow activation is task-aware.
- Resource budgets and retries are bounded.
- Failures and interruptions are recoverable where possible.
- Sensitive actions require appropriate user approval.
- Credentials and project data remain isolated.
- Results are collected and validated against acceptance criteria.
- Task efficiency and quality are measurable.
- The user receives an accurate account of completed, partial, and unverified work.

The Orchestration Engine succeeds when Frankenstein can reliably coordinate the simplest effective path from user intent to a validated outcome, using the minimum practical resources and requiring the minimum necessary user involvement.