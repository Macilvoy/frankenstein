# ADR-0004: Versioned Resource Package Layout

Status: Accepted

## Context

Frankenstein needs reproducible, independently versioned resources across built-in, global and project scopes.

## Decision

Use the following storage boundaries:

1. Built-in resources reside in the installation repository under `resources/`.
2. Global user resources reside under `%LOCALAPPDATA%\Frankenstein\resources` on Windows.
3. Project-owned resources reside under `.frankenstein/resources/` in the project source root.
4. External resources require an explicit location and are not resolved implicitly.

## Package layout

Each resource version has its own directory:

`<resource-root>/<type>/<resource-id>/<version>/`

Each version directory contains:
- `resource.json`
- Resource content files referenced by `content_path`.

Resource versions are immutable after installation.

## Resolution

The resource lock determines the exact resource ID, type, version and source.

The resolver must:
- Resolve only from the storage location associated with the declared source.
- Verify manifest ID, type and version against the lock.
- Validate resource manifests.
- Reject missing resources and version mismatches.
- Verify checksums when provided.
- Never silently substitute another version.

## Security

Resource content paths must remain inside their resource package directory.

Path traversal and unresolved external locations must be rejected.

## Consequences

- Built-in resources can be distributed with Frankenstein.
- Global resources can be shared across projects.
- Project resources remain portable with project configuration.
- Projects can independently pin resource versions.
- Runtime state remains outside project repositories.
