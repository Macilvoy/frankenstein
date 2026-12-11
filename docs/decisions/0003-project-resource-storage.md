# ADR-0003: Project Configuration and Resource Storage

Status: Proposed

## Context

Frankenstein must manage multiple independent projects while keeping its own source repository clean.

Projects need independently versioned instructions, skills, workflows and configurations.

## Decision

Separate storage into three scopes:

1. Installation repository: application code and built-in resources.
2. Project configuration: portable project-specific configuration.
3. Local runtime storage: machine-specific state, caches and execution history.

Project configuration may live in a `.frankenstein/` directory in the project source repository.

Runtime state defaults to `%LOCALAPPDATA%\Frankenstein` on Windows.

## Resource inheritance

Task overrides take precedence over project configuration, which takes precedence over global defaults.

Mandatory safety policies cannot be overridden.

Inheritance and extension must be explicit.

## Versioning

Resources have stable identifiers and versions.

Projects can pin versions and update deliberately.

## Consequences

- Project configuration can be shared through Git.
- Runtime data remains outside project repositories.
- Multiple projects can use different versions of the same workflow.
- Frankenstein installations can be upgraded independently of project configurations.
- The resolved configuration must be inspectable and reproducible.

## Outstanding decisions

- Exact project manifest schema.
- Resource registry implementation.
- Resource package format.
- Migration and compatibility policy.
