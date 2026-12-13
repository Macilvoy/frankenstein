# ADR-0003: Project and Resource Storage

- **Status:** Accepted
- **Decision owners:** Frankenstein architecture
- **Related decisions:** ADR-0002 (Project Isolation), ADR-0004 (Versioned Resource Package Layout)

## Context

Frankenstein needs a consistent storage model for projects, resources, and runtime state.

The design must support:

- Portable project configuration.
- Stable project identity independent of checkout location.
- Multiple checkouts and worktrees for one logical project.
- Versioned, reusable resources.
- Explicit resource inheritance and overrides.
- Project isolation.
- Reproducible task execution.
- Secure separation of project configuration, runtime state, and credentials.
- Relocation and recovery without modifying or deleting project source.

The storage design must also avoid coupling project identity to a machine-specific absolute path or requiring users to move existing repositories into a Frankenstein-managed directory.

The project and resource specifications resolve the storage and lifecycle decisions that were previously open.

## Decision

Frankenstein uses a **project-local configuration model with separately managed runtime state and versioned resources**.

### 1. Project-local configuration

Each project stores its portable Frankenstein configuration in:

```text
<project-checkout>/
  .frankenstein/
    project.yaml
    instructions/
    workflows/
    skills/
    resource-lock.yaml
```

The project source remains in its existing location.

Project configuration must not contain:

- Machine-specific runtime paths where portable references are possible.
- Literal credentials or secrets.
- Machine-specific execution state.
- Unnecessary copies of project source.

The project manifest defines a stable logical project identity. That identity is independent of the checkout path.

### 2. Project identity and checkout locations

A logical project may have multiple checkout locations, including worktrees and separate clones.

The runtime registry stores project and checkout-location metadata separately from the project-local manifest.

The registry:

- Tracks stable project IDs.
- Tracks individual checkout locations.
- Records the active checkout where applicable.
- Supports relocation and re-registration.
- Validates the manifest and expected project identity.
- Allows tasks to pin a specific checkout location.

A relocation or registration operation must not silently move, copy, rewrite, or delete project source.

The detailed contract is defined in:

`docs/architecture/PROJECT_REGISTRY_AND_LOCATIONS.md`

### 3. Runtime state

Machine-specific and execution-specific data is stored outside the project source.

The platform runtime directory contains appropriate data such as:

- Project and checkout registries.
- Task state and execution history.
- Logs and audit records.
- Caches and temporary artifacts.
- User preferences.
- Credential references and related metadata.

Runtime storage follows platform conventions, including Windows Local AppData, macOS Application Support, and Linux XDG directories.

Runtime state must not be treated as portable project configuration.

### 4. Resource storage and versioning

Resources are reusable, versioned units.

Supported resource categories include:

- Instructions.
- Workflows.
- Skills.
- Roles.
- Templates.
- Integration configuration.
- Other explicitly defined resource types.

Resources have explicit identity, versioning, provenance, and dependency information.

Project configurations may reference and pin resource versions. Updates must be explicit and must not silently change an existing project's resolved resources.

The detailed package format and versioned layout are defined in ADR-0004.

### 5. Resource composition

Resource inheritance and overrides are explicit.

The supported scope model is:

- Global.
- Project.
- Task.

Precedence is:

**Task > Project > Global**, subject to mandatory safety and policy constraints.

The system must preserve:

- Resource provenance.
- Explicit version references.
- Explicit override relationships.
- Deterministic resolution.
- Reproducibility of task configuration.

Conflicting instructions must not be implicitly merged. An explicit override replaces the active inherited resource while retaining its provenance.

### 6. Project isolation

Project configuration, task state, resources, memory, and credentials must respect project boundaries.

A project must not gain access to another project's private context or credentials merely because both projects are registered on the same machine.

This decision extends the isolation principles in ADR-0002.

### 7. Credential separation

Project configuration stores credential references, never literal secrets.

Credential storage and execution delivery are governed by:

`docs/architecture/SECRET_AND_CREDENTIAL_MANAGEMENT.md`

Credentials must remain separate from project resources, resource packages, and portable configuration.

### 8. Storage safety and recovery

Storage operations must be safe and recoverable.

Requirements include:

- Atomic writes where applicable.
- Backup and recovery behavior for registries.
- Validation before accepting project identity or location changes.
- Explicit handling of missing or unavailable checkouts.
- Path traversal protection.
- Safe handling of symlinks and platform-specific paths.
- Concurrency protection for shared runtime registries.
- No implicit destructive operations.

Unregistering a checkout removes registry metadata only. Removing a logical project from the registry must not delete its source, resources, history, or memory.

## Consequences

### Positive

- Project configuration remains portable.
- Existing repository locations are preserved.
- Multiple checkouts can share one logical project identity.
- Runtime state is separated from source control.
- Resource versions can be pinned and reproduced.
- Explicit composition reduces ambiguity.
- Credentials remain outside portable configuration.
- Project isolation can be enforced consistently.

### Trade-offs

- Project registration requires a runtime registry.
- Multiple checkouts require location-aware task resolution.
- Resource versioning and composition require explicit lifecycle management.
- Registry and resource recovery need dedicated validation.
- Some end-to-end guarantees depend on later orchestration and harness integration.

## Implementation status

The repository contains foundations for project configuration and runtime handling, project registry and checkout locations, versioned resource packages, resource composition, and credential management.

Acceptance of this ADR records the architectural decision. It does not declare every associated feature complete.

Remaining implementation and verification work is tracked in `ROADMAP.md`, particularly Phase 3. Cross-system tests that depend on future harness execution pipelines remain outstanding until those pipelines exist.

## Related specifications

- `docs/architecture/PROJECT_AND_RESOURCE_SYSTEM.md`
- `docs/architecture/PROJECT_REGISTRY_AND_LOCATIONS.md`
- `docs/architecture/SECRET_AND_CREDENTIAL_MANAGEMENT.md`
- `docs/decisions/0002-project-isolation.md`
- `docs/decisions/0004-versioned-resource-package-layout.md`
- `ROADMAP.md`

## Decision

**Accepted.**

The project-local configuration, separate runtime registry, explicit project identity and checkout-location model, and versioned resource storage model are the approved architectural direction for Frankenstein.