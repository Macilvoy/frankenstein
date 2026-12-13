# AGENTS.md

## Mission

Frankenstein is a local-first AI orchestration platform.

Its purpose is to simplify AI-assisted work so users can focus on ideas and outcomes rather than technical details.

**Efficiency is the primary engineering objective. Simplification is the primary UX objective.** Quality, correctness, reliability, security, and completeness are non-negotiable constraints.

Optimize total task efficiency: tokens, latency, compute, cost, external calls, redundant work, rework, and user effort. Do not optimize one metric in isolation at the expense of the overall result.

## 1. Before making changes

1. Read the relevant architecture, specifications, and decision records before modifying code.
2. Inspect the existing implementation and tests.
3. Identify the owning subsystem and its established contracts.
4. Search for existing functionality before introducing new modules, dependencies, or abstractions.
5. Check the working tree and preserve all user changes.
6. Identify relevant downstream dependencies and regression risks.
7. Make the smallest coherent change that solves the actual problem.

Do not assume documentation accurately describes implementation status. Verify the code.

## 2. Architecture ownership

- Frankenstein owns orchestration, task state, planning, routing, role assignment, retries, escalation, and result collection.
- External harnesses retain their native execution loops.
- Do not unnecessarily reimplement harness internals.
- Use adapters and explicit contracts to integrate external systems.
- Keep subsystem responsibilities clear.
- Avoid circular dependencies and competing sources of truth.
- Direct model execution remains an option when a harness is unnecessary.
- Project identity must remain independent of checkout paths.
- Preserve project and task isolation across all subsystems.

Do not introduce OpenCode into the planned harness baseline.

The compatibility baseline includes Codex, Claude Code, Pi, Antigravity, ChatGPT, Hermes, Oh My Pi (OMP), and Mistral Vibe. Compatibility does not mean an integration is already implemented or verified.

## 3. Efficiency requirements

Efficiency is the number-one engineering priority.

Prefer solutions that:

- Reduce total tokens and unnecessary context.
- Reduce latency and compute consumption.
- Reduce external calls and API cost.
- Avoid duplicate work, repeated retrieval, and redundant validation.
- Reuse valid results and context where safe.
- Reduce implementation and maintenance complexity.
- Minimize user effort and unnecessary decisions.

Measure efficiency across complete tasks, not isolated prompts or components.

Where relevant, track:

- Task success and output quality.
- Tokens per successful task.
- Prompt, completion, and total tokens.
- Time to first token and total latency.
- Generation throughput.
- Compute and API costs.
- Local versus cloud execution.
- Compression overhead.
- Retries, escalations, and rework.

Distinguish measured values from estimates and unavailable metrics.

## 4. Context optimization

Context optimization is enabled by default.

Apply three levels:

### Lossless optimization

Always use safe optimizations such as:

- Deduplication.
- Safe normalization.
- Removal of unnecessary metadata.
- Elimination of redundant formatting and repeated content.

### Structural compression

Use as normal context-assembly behavior:

- Summaries.
- Selective retrieval.
- References instead of repeated content.
- Hierarchical context assembly.
- Reuse of valid prepared context.

### Semantic compression

Enable conservatively by default, adapting to task type, model, context budget, and quality evidence.

Protect:

- Safety and policy requirements.
- Explicit task requirements and acceptance criteria.
- Exact code, identifiers, paths, and configuration values when needed.
- Schemas and structured data.
- Security constraints and authorization boundaries.
- Important exceptions, dependencies, and caveats.

Preserve source traceability and recoverability. Restore information or reduce compression when validation indicates lost meaning or degraded quality.

Do not pursue maximum compression ratio as an objective by itself.

Avoid duplicate compressors, retrieval systems, and overlapping context tools unless measurable benefit justifies them.

## 5. Integrations and ecosystem tools

Reuse mature tools and integrations when they provide unique, measurable value.

Evaluate relevant capabilities including:

- RTK.
- Caveman.
- LLMLingua / LLMLingua-2.
- Repomix.
- TokenSave.
- Hindsight.
- OpenWiki.
- BMAD-METHOD.
- Instructify.
- OpenSpec.
- Shared agent skills.

Do not assume these integrations are configured, available, or verified.

Before adding or invoking a tool, determine:

1. What capability it provides.
2. Whether an existing component already provides that capability.
3. Whether it materially improves the current task.
4. Its token, latency, compute, privacy, and maintenance costs.
5. Whether it can operate locally.
6. Its failure and fallback behavior.

Use tools whenever they materially improve the result. Do not force irrelevant tools into a workflow.

Frankenstein owns orchestration and context policy. External tools provide specialized capabilities.

## 6. Project and resource isolation

- Keep project configuration portable.
- Keep project source in its existing location.
- Store runtime state separately from source.
- Use stable project identity independent of checkout path.
- Support multiple checkouts and worktrees without conflating their identities.
- Pin tasks to their resolved checkout.
- Keep project resources versioned and traceable.
- Make inheritance and overrides explicit.
- Preserve resource provenance.
- Never allow implicit resource merging to silently change instructions.
- Prevent cross-project leakage of context, memory, credentials, or task state.

Do not use personal absolute paths in shared code or configuration. Resolve paths through portable configuration, platform conventions, or explicit environment overrides.

## 7. Security and credentials

Security is mandatory.

- Never hardcode secrets.
- Never store literal secrets in project configuration, resource files, task state, model context, or ordinary logs.
- Use credential references and approved secure providers.
- Do not print, echo, or expose secrets during inspection or debugging.
- Resolve credentials only for authorized executions.
- Deliver only the credentials required by that execution.
- Use explicit allowlists and fail closed.
- Do not allow agents to approve their own permission escalation.
- Redact secrets before persistence or forwarding.
- Keep credentials isolated across projects, tasks, agents, and harnesses.
- Preserve audit integrity without logging secret values.

Do not weaken authorization, redaction, isolation, or security checks to make a test pass.

## 8. Implementation quality

- Prefer simple, maintainable, well-tested solutions.
- Follow existing code style and project conventions.
- Preserve public interfaces and compatibility unless a change is deliberate and documented.
- Use clear types, names, and error handling.
- Avoid unnecessary dependencies.
- Avoid speculative abstractions and premature generalization.
- Avoid duplicate implementations.
- Keep configuration and defaults consistent.
- Make failures explicit and recoverable where possible.
- Use bounded retries; never introduce uncontrolled retry loops.
- Add regression tests for defects and meaningful behavior changes.
- Test security boundaries and failure paths, not only happy paths.

Do not modify unrelated files or broaden the scope without a reason.

## 9. Documentation and decisions

- Treat accepted ADRs as authoritative architectural decisions.
- Update specifications when implementation changes their contracts or status.
- Keep README, architecture, roadmap, and subsystem documentation consistent.
- Distinguish planned, implemented, tested, and verified capabilities.
- Record meaningful architectural decisions.
- Document integration limitations and failure behavior.
- Avoid duplicating the same detailed specification across multiple documents; link to the owning document instead.

Never mark work complete based on intention or code presence alone.

## 10. Testing and verification

- Inspect existing tests before changing behavior.
- Add focused tests for new functionality.
- Run the narrowest relevant test suite first.
- Run broader regression tests when appropriate.
- Report exactly which commands were run and their outcomes.
- Identify tests that were not run.
- Do not claim tests passed unless their successful execution is confirmed.
- Do not infer end-to-end verification from unit tests.
- Keep unresolved test dependencies visible.

If an environment limitation prevents verification, state it clearly.

## 11. User changes and repository safety

- Preserve user modifications.
- Never overwrite unrelated work.
- Inspect before editing.
- Prefer small, reversible changes.
- Back up files before risky or broad edits.
- Do not perform destructive cleanup without explicit approval.
- Do not delete user data, project files, resources, history, or runtime state without authorization.
- Do not commit, push, publish, or create releases unless explicitly requested.
- Do not run commands that modify external systems without the required authorization.

## 12. Execution and communication

- Prefer direct, reproducible commands and concise implementation steps.
- Avoid unnecessary questions when repository evidence is sufficient.
- Ask for clarification only when an essential decision cannot be safely inferred.
- Automate routine technical decisions where appropriate.
- Keep the user informed about consequential changes, limitations, and required approvals.
- Provide concrete next steps and exact commands when user action is required.
- Do not claim direct repository access or execution when work was only proposed or drafted.
- Do not overwhelm the user with repetitive status narration.

## 13. Definition of a good change

A good change:

1. Solves the intended problem.
2. Respects subsystem ownership and existing contracts.
3. Improves or preserves quality and reliability.
4. Reduces total cost or complexity where possible.
5. Preserves security and project isolation.
6. Includes appropriate tests and documentation.
7. Avoids redundant functionality.
8. Is reversible and maintainable.
9. Has accurately reported verification status.

The goal is maximum useful work per unit of resource, with minimum unnecessary complexity and user effort.