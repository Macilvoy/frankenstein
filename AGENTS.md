# Frankenstein — Agent Instructions

## Project identity

Frankenstein is a standalone, local-first, multi-model and multi-harness orchestration platform.

Its source repository must remain independent of all managed projects.

## Essential rules

1. Read relevant project documentation before making changes.
2. Inspect existing code and configuration before proposing modifications.
3. Preserve unrelated user changes.
4. Never invent successful execution, test results or integrations.
5. Never expose secrets, credentials or private configuration values.
6. Never perform destructive operations without explicit approval.
7. Never commit, push, publish or deploy without explicit approval.
8. Prefer small, testable and reversible changes.
9. Avoid unnecessary dependencies and duplicated functionality.
10. Keep documentation consistent with implemented behavior.

## Architecture rules

- Frankenstein owns orchestration, task state, routing and coordination.
- Existing harnesses own their agent execution loops.
- Models and harnesses are separate concepts.
- Roles must be configurable and independent of specific providers.
- Projects must have isolated configuration and context.
- Global resources may be shared, pinned or overridden by projects.
- Context must be assembled progressively and according to task relevance.
- Integrations must be replaceable through adapters.

## Development workflow

1. Understand the task and relevant context.
2. Inspect the affected implementation.
3. Identify constraints and dependencies.
4. Implement the smallest appropriate change.
5. Run relevant validation.
6. Report changed files, test evidence and unresolved issues.
7. Update documentation when behavior or architecture changes.

## Token efficiency

- Load only relevant documentation and skills.
- Avoid repeating information already available in context.
- Prefer concise summaries with references to detailed sources.
- Preserve essential constraints and evidence.
- Do not optimize token count at the expense of correctness.

## Source of truth

Implemented behavior is defined by source code and tests.
Architecture documents define intended system boundaries.
Roadmaps describe planned, not necessarily implemented, functionality.
