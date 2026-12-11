# Frankenstein Architecture

## 1. System overview

Frankenstein is an orchestration and coordination layer around existing AI models, coding harnesses and development tools.

It is not initially intended to replace their internal agent execution loops.

## 2. Main components

### Core orchestrator
- Receives and decomposes tasks.
- Assigns roles and delegates work.
- Tracks task lifecycle and dependencies.
- Coordinates workers and reviews.
- Collects results and determines completion.

### Context engine
- Assembles role-specific context.
- Loads project instructions progressively.
- Retrieves relevant source files, skills and knowledge.
- Deduplicates and prioritizes context.
- Estimates token usage and respects model budgets.

### Model router
- Registers available models and providers.
- Assigns models to roles.
- Supports local and hosted models.
- Tracks usage, latency and cost where available.

### Harness adapters
- Integrate existing coding harnesses.
- Normalize launch, communication, progress and result collection.
- Preserve each harness's native execution loop.

### Project manager
- Registers independent projects.
- Maintains project-specific configuration and state.
- Supports resource inheritance, overrides and version pinning.
- Keeps project source code outside the Frankenstein repository.

### Policy and safety engine
- Enforces execution permissions.
- Controls approval requirements.
- Protects project boundaries and credentials.
- Governs retries, escalation and autonomy.

### Integration layer
Connects external knowledge, planning, instruction and development tools through replaceable integrations.

## 3. Role-based execution

Roles describe responsibilities, not specific models or harnesses.

Initial roles:
- Orchestrator
- Architect
- Researcher
- Executor
- Debugger
- Reviewer
- Tester
- Documentarian

Multiple models or harnesses may be assigned to a role.

## 4. Execution flow

1. Receive task.
2. Identify project and task type.
3. Resolve policies and configuration.
4. Assemble context.
5. Select role, model and harness.
6. Delegate execution.
7. Monitor progress and collect results.
8. Validate output.
9. Retry or escalate when necessary.
10. Update task state and relevant project knowledge.

## 5. Project isolation

Each managed project has:
- A unique identity and source root.
- Its own profile and configuration.
- Project-specific instructions and workflows.
- Skills and knowledge references.
- Role and model overrides.
- Version pins.
- Independent task history.

Global resources may be inherited, but project overrides must not silently modify global resources.

## 6. Resource versioning

Versionable resources include:
- Project profiles.
- Instructions.
- Workflows.
- Skills.
- Integration configurations.
- Templates.

Projects should be able to pin known-good versions and update deliberately.

## 7. Context strategy

Context loading uses progressive disclosure:

1. Essential global policies.
2. Relevant project profile and instructions.
3. Task-specific context and skills.
4. Additional source material and memory on demand.

The system optimizes successful outcomes per token, not merely minimum prompt size.

## 8. Integration principles

Integrations must be modular and replaceable.

Frankenstein should not require OpenWiki, Hindsight, BMAD, Instructify, OpenSpec or a particular harness to function at its core.

## 9. Architectural constraints

- No dependency on a single model provider.
- No dependency on a single harness.
- No assumption that all models support the same capabilities.
- No mixing of project-specific context.
- No implicit autonomous destructive operations.
- No unnecessary duplication of existing tools.

## 10. Implementation status

This document describes the intended architecture. It does not imply that these components have already been implemented.
