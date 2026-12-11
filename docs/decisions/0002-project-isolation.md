# ADR-0002: Independent Project Workspaces

Status: Accepted

## Decision

Frankenstein supports multiple independent managed projects.

Each project has its own configuration, source root, instructions, workflows, knowledge references, role assignments and resource versions.

## Resource inheritance

Configuration precedence:

Task overrides > Project overrides > Global defaults.

Mandatory global safety policies cannot be weakened by project or task configuration.

## Source isolation

Project source code remains in its existing location.

Frankenstein stores project metadata and references rather than copying project source into its own repository.

## Versioning

Projects can pin shared resources to known versions and update them deliberately.

Project-specific changes must not silently alter global resources.
