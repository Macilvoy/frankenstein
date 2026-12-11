# ADR-0001: Orchestration Ownership

Status: Accepted

## Decision

Frankenstein owns orchestration and coordination. Existing coding harnesses retain their native agent execution loops.

## Responsibilities owned by Frankenstein

- Task lifecycle and state.
- Role assignment.
- Model and harness routing.
- Context assembly.
- Delegation and result collection.
- Retry and escalation policies.
- Permissions and execution controls.
- Usage and cost tracking.

## Responsibilities retained by harnesses

- Native agent reasoning and execution loops.
- Native tool integrations.
- Harness-specific session behavior.
- Harness-specific context and interaction mechanisms.

## Rationale

Reimplementing existing coding agents would duplicate substantial functionality and increase maintenance.

A coordination layer allows multiple models and harnesses to work together without binding Frankenstein to one provider.

## Consequences

- Harness adapters are required.
- Harness capabilities must be discovered and represented explicitly.
- Frankenstein must handle different execution and communication capabilities.
- Direct model calls should be supported when a full harness is unnecessary.
