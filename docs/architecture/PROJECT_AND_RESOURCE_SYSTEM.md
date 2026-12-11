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

Not yet implemented:
- Resource extension and composition.
- Task-level resource overrides.
- Automatic resource merging.

Implicit merging of instructions is prohibited.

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

## Implementation status

This document describes the target architecture. The following foundations are implemented:

- Project configuration loading from `.frankenstein/project.yaml`.

- Role and resource-lock loading from YAML files within `.frankenstein/`.

- Project configuration path validation, including rejection of paths escaping the configuration directory.

- Filesystem-based project discovery through `ProjectRegistry`.

- Stable project ID validation and lookup independent of directory names.

- Duplicate project ID detection during discovery.

- Project runtime construction from project configuration and resolved resources.

- Resource-lock validation, including mandatory built-in resources, explicit project overrides, disabled optional resources and dependency validation.

- Resource provenance through source, version, checksum and override metadata.

- Immutable project resource selection and project context organization.


The following capabilities remain planned or incomplete:

- Persistent project registry and ID-to-path tracking.

- Project creation, registration, relocation, removal and lifecycle management.

- Task-level resource overrides.

- Resource extension and composition.

- Automatic resource merging.

- Full context precedence and content composition across task, project, global and built-in scopes.

- Runtime secret-reference resolution and credential management.

- Resource update management and rollback workflows.


The current `ProjectRegistry` performs filesystem discovery; it is not yet a persistent registry or a complete project manager.

Implementation status should be updated as these capabilities are delivered. This document remains the architectural specification, not a claim that every described capability is available.
