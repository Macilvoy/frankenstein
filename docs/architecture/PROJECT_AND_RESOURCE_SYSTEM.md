# Project and Resource System

## Purpose

Frankenstein manages multiple independent projects with isolated configuration, context, workflows, skills and resource versions.

Project source code remains in its existing location.

## Storage boundaries

### Installation repository

Contains:
- Frankenstein source code.
- Default resource definitions.
- Built-in templates.
- Documentation.
- Integration and harness adapters.
- Tests.

Must not contain user runtime state or project secrets.

### Project configuration

Each project may have a `.frankenstein/` directory containing:
- project.yaml
- instructions/
- workflows/
- skills/
- resource-lock.yaml

These files may be version-controlled with the project.

Existing project files such as AGENTS.md remain supported as external instruction sources.

### Local runtime storage

Default Windows location:

%LOCALAPPDATA%\Frankenstein

The global resource package store defaults to
%LOCALAPPDATA%\Frankenstein\resources\global. Set
FRANKENSTEIN_GLOBAL_RESOURCE_ROOT to override this location. On non-Windows
systems, the default is $XDG_DATA_HOME/Frankenstein/resources/global, falling
back to ~/.local/share when XDG_DATA_HOME is unset. The CLI supplies this
trusted application-owned root when composing the application runtime; it does
not create or modify the directory merely by starting the CLI.

Contains:
- Project registry.
- Task and execution state.
- Logs.
- Caches.
- Local preferences.
- Secret references.

Runtime data must not be committed to project repositories.

## Project identity

Every project has:
- Stable unique ID.
- Human-readable name.
- Source root.
- Project type/profile.
- Configuration version.
- Enabled integrations.
- Role assignments.
- Resource references.

Project IDs must remain stable if the source directory is moved.

## Resource types

Versionable resources:
- Instructions.
- Workflows.
- Skills.
- Project profiles.
- Templates.
- Integration configurations.
- Role configurations.

Each resource has:
- Stable identifier.
- Resource type.
- Version.
- Description.
- Compatibility metadata.
- Optional dependencies.
- Content checksum.

## Resource scopes

### Global
Available to all projects unless restricted.

### Project
Owned by a specific project. May override global defaults.

### Task
Temporary task-specific configuration. Does not modify persistent resources.

## Resolution precedence

Task > Project > Global.

Safety policies are mandatory and cannot be weakened by lower-level configuration.

## Inheritance

Resource inheritance must be explicit.

Currently supported:
- Pin a specific global resource version in a project resource lock.
- Replace a global resource with a project resource using an explicit override reference.
- Disable optional resources.
- Preserve the identity and version of the global resource being overridden.

An override replaces the inherited resource in the active resolved resource set.
The original global resource remains available as provenance, not as an additional
active resource.

### Task-scoped resources

Tasks may carry explicit `TaskResourceReference` pins containing a stable resource ID, type, version, and SHA-256 checksum. The task resource store accepts package content rather than arbitrary caller-supplied filesystem paths, verifies the pinned checksum, and stores packages in task-isolated locations. A task pin takes precedence over project and global resources with the same ID. A missing store, missing package, or checksum mismatch fails closed; the resolver does not silently fall back to a lower-priority resource. Mandatory built-in resources remain protected by the existing collision rules.

Task resource references are persisted with the task request and propagated into both preparation-time and worker-time context requests. This keeps the selected resource identity available across the application and recovery boundary. Task-scoped resources do not mutate persistent project or global resources.

### Resource compatibility enforcement

Resource manifests may declare `compatibility.frankenstein` as a PEP 440 version specifier. `ResourceResolver` validates the constraint against the running Frankenstein package version (with the project package version as the fallback when distribution metadata is unavailable) and rejects malformed constraints or incompatible resources during resolution. The `packaging` library is an explicit runtime dependency for this validation.

Project resources may also declare `compatibility.harnesses`. Once task preparation has selected a verified execution target, the preparation coordinator checks each registered project resource against that target's harness ID before creating the prepared execution. An incompatible resource blocks preparation; it is not silently ignored or replaced. The check is performed against the registered project/checkout runtime, and it is not attempted when no harness target has been selected. This gate does not imply that task-scoped resource manifests carry harness compatibility metadata; that would require an explicit extension of the task-resource reference/store contract.
The default `TaskExecutionRequestFactory` repeats this check immediately before constructing the harness request for dispatch, using the persisted attempt's selected harness ID and a freshly loaded registered project/checkout runtime. If the compatibility check fails or the runtime cannot be validated, request construction fails closed and dispatch is blocked. This closes the interval between preparation and dispatch for the default factory; custom request factories must provide equivalent validation if they are used in production.

### Remaining inheritance capabilities

- Complete verification of deterministic composition across all supported Global, Project, and Task combinations and mandatory built-in constraints.
- Explicit resource extension mechanisms, if introduced, must define conflict resolution and preserve provenance. They must never implicitly merge instructions.

Implicit merging of instructions is prohibited. Resource composition must remain explicit, deterministic, inspectable, and traceable.

The resolved configuration must be inspectable, including resource origin,
version, checksum and override provenance.

## Versioning

Use semantic versioning where appropriate.

Projects should pin resource versions for reproducibility.

Updates must be explicit. A global resource update must not silently change existing project behavior.

Maintain resource checksums and support rollback to previously installed versions.

## Project isolation

Project context, instructions, memory references and execution state must not leak between projects.

Shared global resources are allowed.

Cross-project knowledge retrieval must be explicitly authorized.

## Configuration safety

- Never store credentials in project.yaml.
- Use environment variables or secure credential references.
- Validate configuration before execution.
- Reject unknown or invalid resource versions.
- Preserve existing project files.
- Never automatically rewrite project instructions without approval.

## Portability

A project configuration should be usable on another machine when its required resources and integrations are available.

Machine-specific paths and credentials belong in local configuration, not portable project manifests.

## Implementation Status

The project and resource system has foundational implementations in the repository. This section distinguishes established foundations from remaining integration and verification work.

### Implemented foundations

The repository includes implemented foundations and services for:

- Project configuration and runtime handling.
- Stable project identity, project registry, and checkout-location tracking.
- Project discovery and registered-checkout resolution.
- Versioned resource packages, loading, composition, and resource lifecycle
  transitions with validated history/retention inventory.
- Immutable task-scoped resource packages with SHA-256 pin verification,
  task isolation, fail-closed resolution, Task > Project > Global precedence,
  durable task-request serialization, and propagation through preparation-
  time and worker-time context construction.
- Credential references, scoped resolution, authorization, delivery
  preparation, leases, lifecycle, audit, and archive foundations.
- Integration of trusted project/checkout context into task preparation
  and project authorization at persisted-task operation boundaries.

The latest user-reported full suite (2026-12-20) passes 1,349 tests with
18 skipped and 2 expected registry-recovery warnings. This broad regression
result does not replace the remaining real execution-pipeline security and
deployment integration tests.

These foundations should be treated as the current implementation baseline, not proof that every lifecycle, recovery, or end-to-end requirement in this specification is complete.

### Remaining work

The following areas require continued implementation, integration, or verification:

- Continue adversarial and deployment-level verification of relocation,
  missing-checkout recovery, concurrent registry access, and atomic
  persistence across supported filesystems and platforms.
- Complete remaining resource update/rollback/provenance integration gaps and
  verify retention inventory against all reference sources before enabling
  deletion or pruning. Task-scoped content pinning and context propagation are
  implemented; broader lifecycle and retention coverage remain open.
- Complete end-to-end task/worker integration, including dispatch-time
  revalidation of the selected project and checkout.
- Validate project-scoped policy and identity-provider configuration in
  deployment environments; the repository's authorization boundary is
  implemented, but production policy/registry/identity providers are
  deployment-owned.
- Complete real harness execution and output-pipeline security tests,
  including credential redaction and cross-project isolation.

### Architectural decisions

The following decisions are accepted and must remain consistent across implementation:

- Project identity is independent of checkout location.
- One logical project may have multiple registered checkouts.
- Tasks must resolve and pin their intended checkout.
- Project source remains in its existing location.
- Portable project configuration is stored in `.frankenstein/`.
- Machine-specific runtime state is stored separately.
- Resources are versioned, traceable, and explicitly composed.
- Resource precedence is Task > Project > Global, subject to mandatory safety and policy constraints.
- Conflicting resources are not implicitly merged.
- Credentials are represented by references, never literal secrets in project configuration.
- Project boundaries apply to context, task state, resources, memory, and credentials.

See `docs/architecture/PROJECT_REGISTRY_AND_LOCATIONS.md` for the detailed project identity and checkout lifecycle contract, and `docs/architecture/SECRET_AND_CREDENTIAL_MANAGEMENT.md` for credential and security requirements.

See ADR-0002 for project isolation, ADR-0003 for project and resource storage, and ADR-0004 for the versioned resource package layout.

### Status interpretation

A documented requirement is not automatically an implemented feature. A feature should only be marked implemented, tested, or verified when supported by the corresponding code and test evidence.

Phase 3 of `ROADMAP.md` remains in progress until its remaining implementation and verification criteria are satisfied. Cross-system tests that require future harness pipelines remain tracked for the appropriate later phases.

### Resource retention inventory safety boundary

The project resource retention inventory is a read-only reference report, not
a garbage-collection authorization mechanism. It examines each registered
checkout independently, reads its active resource lock, and includes the
before/after snapshots of validated canonical history entries. A malformed
lock, unavailable checkout, invalid history record or snapshot, unresolved
prepared transition, missing/non-committed parent, cyclic provenance graph, or discontinuous
parent/child snapshot checksum makes the overall inventory incomplete. A prepared
transition remains unresolved until explicit recovery finalizes it against the
recorded after snapshot or abandons it against the recorded before snapshot.
After reconciliation, committed and abandoned entries are both valid terminal
history states; both snapshots remain inventoried for auditability. Cycle
detection is performed across the complete recorded parent graph, in addition
to validating each individual parent link. For every linked
transition, the parent's recorded resulting checksum must equal the child's
recorded starting checksum. Root transitions without a parent are permitted,
including a new provenance branch after a schema-valid out-of-band lock edit.
Each history entry must contain exactly the required `before.yaml`,
`after.yaml`, and `record.json` files, plus only the recognized
`committed.json` or `resolution.json` terminal marker where applicable.
Missing required files and unexpected files or directories make the history
invalid and the retention inventory incomplete; untracked payloads are never
silently ignored. A regression verifies that an unexpected file fails closed.
The focused resource regression set passed 73 tests with 3 skipped on
2026-12-23. The inventory retains both snapshots of every validated history entry. The lifecycle regression also verifies rollback of the current committed head followed by reactivation: rollback is recorded as a child of the transition being reversed, its before/after checksums reverse that transition's state boundary, and the subsequent activation links to the rollback entry as the current provenance head. Rollback refuses a stale active lock and validates the historical target before replacing the lock. Interrupted rollback is also covered at both persistence boundaries: failure before active-lock replacement is reconciled as `not_applied` and abandoned, while failure after replacement but before the commit marker is reconciled as `applied_uncommitted` and finalized. The focused resource regression set passed 71 tests with 3 skipped on 2026-12-23. These tests establish recovery behavior for those injected interruption points; they do not establish cross-process concurrency or authorize pruning.

`ApplicationRuntime.resource_retention_inventory()` is the application-facing entry point for this report. It forwards the runtime's configured task repository and the same task resource store used by context construction. If exactly one of those task-reference sources is configured, the inventory is incomplete rather than silently omitting task pins. The focused application/resource-retention regression set passed 38 tests with 2 skipped on 2026-12-23.



Task package publication failure is also covered at the store boundary. A
failure-injection regression forces the atomic staging-directory rename to
fail, then verifies that no final package was published, the temporary
`.staging-*` directory was removed, and a subsequent task-store inventory
reports no orphan package or inventory problem. The focused resource suite
passed 76 tests with 3 skipped on 2026-12-23. This covers a handled publication
exception and its cleanup path; it is not a hard process-crash simulation.
A process that terminates before cleanup may leave staging behind, which the
inventory deliberately reports as a problem rather than silently accepting.
A package successfully installed before a separate task-row persistence
failure remains an identifiable unreferenced package. There is not yet a
transaction spanning filesystem package installation and task-row persistence;
the inventory is diagnostic only and does not authorize automatic cleanup.

When task-resource retention sources are supplied, the same report also enumerates persisted task resource pins through the task repository and scans the task resource store without following symlinks. Referenced packages are resolved against their exact task/type/ID/version pin and checksum. Valid packages with no persisted task reference are listed separately as unreferenced,
including an older version when a newer version of the same task/resource is pinned; staging directories, malformed package layouts or manifests, checksum mismatches, unexpected entries, symlinks, and missing referenced packages make the inventory incomplete. Repository enumeration or store-scan failures also fail closed. A regression installs two versions of one task resource,
pins the newer version, and verifies the older package is reported as unreferenced
while the pinned version still resolves. The focused resource regression set
passed 74 tests with 3 skipped on 2026-12-23. This scan is read-only and does not infer that an unreferenced package is safe to delete. A
failure in one checkout does not prevent inspection of other registered
checkouts.

Temporary `.pending-*` history directories are not canonical history entries.
They may represent an interrupted transition and therefore cause the inventory
to fail closed rather than being treated as committed history. No resource
version or task package is currently considered safe to prune: external consumers
and other references may exist outside the inventory's scope. `safe_to_prune()`
therefore remains empty; inventory completeness is evidence quality, not deletion
authorization.

Checkout identity and lock-path components are revalidated before service
operations. Symlink components in the configured lock path are rejected.
For the active resource lock and its history, retention inventory also acquires
the same per-checkout transition lock used by activation, rollback, and recovery.
A separate-process regression verifies that inventory waits while this lock is
held, preventing a mixed snapshot across Frankenstein-managed transitions.
This does not serialize arbitrary external filesystem edits or mutations that
do not use the transition lock. The focused resource regression set passed
72 tests with 3 skipped on 2026-12-23.

Builtin and global resource roots are trusted application configuration.
Their paths are resolved to canonical locations during service construction;
symlinks are permitted for these roots under the current trust model.
Project-controlled resource lock paths remain subject to the stricter
symlink and containment checks described above.

Retry and parent/child task behavior is deliberately task-scoped. A retry
creates another execution attempt for the existing task, so it retains the
same request-level resource pins and does not create a second package owner.
A child task is a separate persisted task row: its resource pins are read from
its own request, independently of the parent's pins. The `parent_task_id`
relationship does not implicitly copy resource references or share the
parent's task-store namespace. The retention inventory enumerates both rows
and preserves repository result order; it does not infer resource inheritance
from task lineage. A user-reported regression covering separate parent and
child pins passed as part of a 75-passed, 3-skipped focused resource suite on
2026-12-23. This verifies inventory accounting, not an automatic child-resource
installation or inheritance workflow.


There is currently no dedicated child-task creation or resource-inheritance
service. If a future workflow intentionally reuses a parent's task resource,
it must explicitly resolve and verify the parent's package, install the
verified content under the child's task ID, and persist the exact reference
in the child's request. Copying only the reference is insufficient because
the task store enforces task-ID isolation. The workflow must also define
failure handling for a package installed before child-task persistence (the
read-only inventory will classify such a package as unreferenced). Until that
workflow exists, callers must provide and install child-owned resources
explicitly; no implicit inheritance or cross-task fallback is supported.

### Task terminal states and resource retention

The current task repository has no task-row deletion or archival operation.
Terminal outcomes are recorded as task status transitions. Task-resource
retention enumerates all persisted task rows, including terminal tasks, by
reading only task IDs and request JSON; it does not filter by task status.
Consequently, a completed, failed, or cancelled task continues to protect its
pinned task-resource packages from being classified as unreferenced. A
regression asserts the inventory query has no status predicate and does not
return task descriptions. User-reported focused resource regression passed
74 tests with 3 skipped on 2026-12-23. Any future archival or deletion feature
must define an explicit retention policy and update the authoritative reference
inventory before resource cleanup is considered. This behavior does not
authorize pruning; `safe_to_prune()` remains empty.


### Coordinated task-resource submission

The explicit `OrchestrationService.create_task_with_resources(request, resources)`
submission path coordinates task-owned package publication with task-row creation
without changing the existing `create_task()` behavior. It validates the task
request and requires a configured task resource store; the supplied content
mapping must contain exactly the resource IDs pinned by the request, with
string keys and text content. Project authorization is performed before any
package is installed. The service then allocates the task identity, installs
each checksum-verified package into that task's isolated namespace, and only
after all package installations succeed persists the task row and initial
event through the task repository.

This ordering avoids persisting a task whose required package installation has
not completed. It does not create a transaction across the filesystem and
PostgreSQL: a failure after one or more packages have been published but before
the task row is persisted leaves valid unreferenced packages, which the
read-only retention inventory reports separately. A partial installation
failure has the same orphan-evidence behavior. No automatic deletion or
compensating filesystem cleanup is attempted. Conversely, the existing
`create_task()` path remains available for requests that do not use this
coordinated content-submission API; callers using it with task-resource pins
must ensure the pinned packages are already installed. The user-reported
combined submission/resource/retention/context/authorization regression passed
**105 tests with 2 skipped in 6.38s on 2026-12-23**. This verifies the
submission success and failure paths plus the separate-process retention-lock
regression; it does not establish cross-system atomicity or authorize pruning.
