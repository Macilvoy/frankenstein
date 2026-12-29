# Project Registry and Location Management

## 1. Purpose

Frankenstein manages logical project identities independently of their local source checkout locations.

Users must be able to register existing repositories, select their folders, relocate checkouts, and register multiple clones or Git worktrees without creating duplicate logical projects.

Project source code remains in its existing location. Frankenstein stores metadata and references, not copies of project source.

## 2. Stable project identity

The authoritative project ID is defined in:

`<checkout-root>/.frankenstein/project.yaml`

Example:

```yaml
schema_version: 1
id: trendscope
name: TrendScope
project_type: python
```

The ID remains stable when a repository is renamed, moved, cloned, or checked out elsewhere.

Folder names and absolute paths must never determine project identity.

Changing a project ID is a separate migration operation.

## 3. Storage

Portable project configuration remains inside the project repository.

The persistent local registry belongs outside project repositories:

- Windows: `%LOCALAPPDATA%\Frankenstein\registry\projects.json`
- Linux: `$XDG_DATA_HOME/frankenstein/registry/projects.json`, with the standard user data directory fallback.
- macOS: `~/Library/Application Support/Frankenstein/registry/projects.json`

The registry stores project IDs, checkout locations, location IDs, active checkout selection, and local verification metadata.

It must not store credentials or duplicate project configuration.

## 4. Multiple checkouts

One logical project may have multiple registered checkout locations.

Each location has its own stable location ID:

- Generate a UUID when a location is first registered.
- Persist the location ID in the registry.
- Retain the same location ID when relocating that checkout.
- Assign a new location ID when registering another clone or worktree, even when it has the same project ID.

Registering another checkout requires:

- An accessible directory.
- A valid `.frankenstein/project.yaml`.
- A matching project ID.
- A canonical path not already registered anywhere in the registry, including under another logical project. Path comparison normalizes separators and relative segments and is case-insensitive on Windows.

The user explicitly selects the active checkout. Active checkout selection is maintained per logical project.

When a task starts, it captures the selected location ID and resolved checkout path. Changing the active checkout must not redirect or otherwise alter an already-running task.

Switching checkouts must preserve project identity, resources, memory associations, and execution history.

Git remote information may support identification but must not replace manifest identity.

## 5. Relocation

Relocation updates an existing location's path.

The destination must be validated and contain a manifest with the expected project ID.

Relocation preserves both project ID and location ID.

It must not automatically move, copy, rewrite, or delete source files.

It must not delete project resources, execution history, or Hindsight data.

A missing old path must not cause project deletion.

## 6. Registration and lifecycle operations

Support:

- Registering an existing project.
- Creating a new project.
- Adding another checkout.
- Selecting an active checkout.
- Relocating a checkout.
- Unregistering a checkout.
- Removing a logical project.

Unregistering a checkout removes only its registry entry. It does not delete the checkout directory or project data.

Removing a logical project removes its registry record and associated checkout registrations only. It must never delete checkout directories, project resources, execution history, or memory.

Removing a logical project with multiple registered checkouts requires explicit confirmation that all associated checkout registrations will be removed.

## 7. Path handling

The registry stores both:

- The selected/display path, preserving the path chosen by the user.
- A canonical path used for duplicate detection and filesystem validation.

It must:

- Resolve relative path segments.
- Detect duplicate canonical paths.
- Compare paths case-insensitively on Windows.
- Account for symlinks and junctions where practical.
- Support accessible network and removable-drive locations.
- Represent missing paths as unavailable, not deleted.
- Revalidate paths before operations that depend on them.

Canonicalization must account for different path aliases that resolve to the same directory wherever practical. A temporarily unavailable network or removable drive must not cause its registration to be discarded.

## 8. Registry integrity

The registry has an independent schema version.

Updates must be atomic, using a temporary file and safe replacement.

Protect concurrent writes against lost updates.

Maintain a backup of the last valid registry. Validate the primary registry during startup before accepting it.

Recovery must:

- Validate both the registry schema and registry-wide domain invariants before trusting either the primary file or its backup. These invariants include unique location IDs and unique normalized canonical checkout paths across all projects.
- Preserve malformed, unsupported, or domain-invalid registry files.
- Never restore a schema-valid but domain-invalid backup over the primary file.
- Never silently overwrite the only surviving copy of malformed data.
- Restore from a fully validated backup only when the primary registry is invalid.
- Report a clear error if neither the primary registry nor its backup is valid.

Registry corruption must never silently result in an empty registry or loss of registrations.

## 9. Source root semantics

The checkout root is the directory containing `.frankenstein/`.

The portable `source_root` property identifies the effective source directory relative to the directory containing `project.yaml`.

Since the manifest is inside `.frankenstein/`, the default should be `..`, resolving to the checkout root.

For example:

- `..` resolves to the repository root.
- `../backend` resolves to the backend directory.

The project schema and manifest loader use `..` as the default, resolving to the checkout root.

The resolved source root must be validated and exposed separately from the checkout root.

Paths that resolve outside the checkout root are rejected by default. Supporting external source directories requires a separate explicit design decision and validation policy.

Existing explicit manifest values must retain their intended meaning and must not be silently rewritten.

## 10. Compatibility

Preserve existing APIs where practical:

- The existing `ProjectRegistry.discover()` continues filesystem discovery.
- The existing `ProjectRegistry.get(project_id)` continues stable-ID lookup.
- Filesystem discovery remains separate from persistent registration and must not modify the persistent registry.
- The new persistent registry uses a separate implementation named `ProjectLocationRegistry`.
- Existing project manifests, role files, and resource locks remain compatible.

Do not overload the existing filesystem discovery class with persistent storage responsibilities.

## 11. Integration

The registry provides resolved project identity and checkout information to:

- Orchestrator.
- Context Engine.
- Resource Resolver.
- Hindsight adapter.
- Harness adapters.
- Execution history.

All project-specific execution must use the explicitly selected checkout, not an inferred working directory.

Each task must retain its captured checkout location even if the project's active checkout changes later.

Memory and project resources remain associated with stable project identity rather than an absolute checkout path.

## 12. Security

Validate manifests and paths before registration and use.

Prevent path traversal, avoid executing commands during registration, do not trust Git remotes automatically, and never store credentials in the registry.

Require explicit confirmation for destructive lifecycle operations.

## 13. Implementation phases

1. Finalize registry schemas and data models.
2. Define path normalization, canonicalization, and validation.
3. Implement platform-aware registry storage, atomic writes, and recovery.
4. Implement registration, lookup, and duplicate detection.
5. Implement multiple checkout support and active selection.
6. Implement relocation and safe unregister operations.
7. Integrate registry resolution with project runtime.
8. Resolve and validate `source_root`.
9. Integrate task checkout pinning with orchestration, context, and memory.
10. Implement the project management interface. The standalone CLI now provides `project create`, `project register`, and `project list`; creation uses the atomic registry operation. A dedicated dashboard project-management workflow remains future work.



## 15. Project authorization consistency and freshness contract

Project authorization combines PostgreSQL task state with trusted state held
outside PostgreSQL: the project-location registry, checkout filesystem and
manifest, authenticated-principal/session provider, and deployment-owned
project access policy. These systems do not share one atomic transaction.
The following contract defines the guarantees and limitations.

### Authorization is a point-in-time decision

- Every protected operation must resolve the task's persisted project and
  checkout selectors from the trusted registry and revalidate the current
  checkout/manifest state. Task-supplied paths are never authority.
- For an existing task, the repository, worker, or control operation locks
  the persisted task row and performs authorization before mutation, using
  the same PostgreSQL transaction and connection. Cooperating operations
  therefore cannot change that task row between selector read, authorization,
  and the protected database mutation.
- The registry, filesystem, principal provider, and policy are external to
  PostgreSQL. Their state is observed during authorization but cannot be
  atomically locked or committed with the task transaction. The result is a
  point-in-time authorization decision, not a distributed transaction.
- A deployment must not claim instantaneous revocation or filesystem
  immutability from the PostgreSQL row lock. External changes may occur
  immediately after their observation.

### Required freshness behavior

- Resolve the current authenticated principal for each protected operation;
  do not reuse a principal or authorization result indefinitely across
  requests. Enforce expiry and the configured maximum authentication age.
- Resolve the project and checkout from the current registry state for each
  protected operation. Reject unknown, unavailable, unregistered, or
  mismatched checkouts and manifest fingerprint changes.
- Evaluate the deployment access policy for the current principal and
  logical project on each protected operation. Only literal `True` grants
  access; provider errors, policy exceptions, invalid values, and missing
  dependencies fail closed.
- Do not cache positive authorization decisions across operations unless a
  separately specified bounded cache includes explicit invalidation and
  revocation semantics. No such cache is implied by this contract.

### Execution and deployment obligations

- Revalidate at each security boundary, including task creation,
  execution preparation, worker claim/recovery, and any later operation
  that can expose project data or mutate project-scoped state.
- Bind an execution attempt to the verified project and checkout snapshot
  used to prepare it. Before dispatch or reopening a checkout after a
  restart, verify that the checkout is still registered, available, and
  consistent with the captured identity. If it is not, stop and require
  reauthorization/re-preparation rather than silently redirecting execution.
- Deployments are responsible for making principal/session and policy
  providers sufficiently fresh for their revocation requirements, and for
  protecting registry and checkout metadata from untrusted writes.
- If a deployment requires stronger guarantees than point-in-time checks
  (for example, immediate revocation or immutable checkout contents during
  execution), it must add a coordinated lease/version protocol or equivalent
  mechanism spanning those external systems. This implementation does not
  claim that guarantee.
- Project authorization remains opt-in. Production use requires a trusted
  registry, checkout validation, principal/session provider, and explicit
  access policy to be configured and operational.

## 16. Acceptance criteria

- Register an existing TrendScope folder as project `trendscope`.
- Relocate its checkout without changing project or location identity.
- Register another clone with the same project ID and a distinct location ID.
- Switch between registered checkouts.
- Ensure running tasks remain pinned to their original checkout.
- Preserve resources, history, and memory associations.
- Detect duplicate paths and identity conflicts.
- Recover safely from registry corruption without losing the only valid copy.
- Keep machine-specific paths out of portable project configuration.
- Preserve existing discovery and lookup compatibility.
- Never silently modify or delete project source files or project data.

## Implementation Status

The repository contains foundational implementations for project registration, project discovery, stable project identity, and checkout-location handling.

The implementation now includes stable project identity, registry and
checkout-location services, validated registered-checkout resolution,
atomic persistence/recovery protections, and task-row transaction binding
for project authorization on persisted-task operations. M28.10's live
PostgreSQL authorization/worker integration and concurrency checks have
passed as recorded in `ROADMAP.md`. The latest user-reported full suite
passes 1,349 tests (18 skipped, 2 expected registry-recovery warnings).
This does not make deployment-owned identity, registry, or access-policy
providers production-ready; those remain explicit operational prerequisites.

Application composition now accepts one deployment-owned
`project_authorization_resolver` and passes the same resolver to both
`PostgresTaskRepository` and `OrchestrationService`. This closes the
previous composition gap where the resolver could be implemented but was not
available through the standard `create_application()` path. The setting
remains opt-in for backward compatibility; deployments handling project
data must explicitly provide a trusted resolver. Artifact retrieval will
additionally fail closed unless repository-level project authorization is
configured.

### Established foundations

- Project configuration and manifest handling.
- Project registry foundations.
- Project discovery and lookup.
- Stable logical project identity.
- Checkout-location tracking.
- Separation of project configuration from machine-specific runtime state.

### Remaining implementation and verification

The following requirements remain part of the Phase 3 completion scope unless implementation and test evidence establishes that they are already complete:

- Complete registration, unregistration, and logical-project removal behavior.
- Verify multiple checkouts and worktree handling.
- Verify active-checkout selection and task checkout pinning.
- Complete and test relocation validation.
- Verify missing and unavailable checkout handling.
- Verify canonical path handling, symlinks, case sensitivity, and network or removable locations.
- Verify atomic registry persistence, backup, recovery, and concurrent access.
- Verify path traversal protection and safe handling of untrusted manifests.
- Verify that registry operations never move, copy, rewrite, or delete project source.
- Complete integration with task lifecycle and orchestration.

### Implementation dependencies

Some end-to-end behaviors depend on task lifecycle and orchestration capabilities introduced in later roadmap phases. These dependencies must remain visible and must not be treated as completed merely because the underlying registry functionality exists.

### Status policy

This specification defines the required behavior. Its acceptance criteria remain authoritative.

Do not mark a requirement implemented, tested, or verified without evidence from the corresponding implementation and tests.

Phase 3 remains in progress until its applicable project and resource lifecycle requirements are satisfied. Later-phase integration tests should be completed when their dependencies become available.