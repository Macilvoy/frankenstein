# Project Management CLI

The project registry is a local, per-user index of logical project identities
and their checkout locations. Project source remains in its selected directory;
the registry stores metadata and checkout references, not source copies.

## Create and register a project

From the repository root, run:

```powershell
.\.venv\Scripts\frank.exe project create .\my-project --id my-project --name "My Project" --type python --harness hermes
```

The command creates the requested leaf directory when it does not exist (its
parent directory must already exist), writes the project manifest, starter
executor role, and safety-baseline resource lock, then registers the checkout
using the same `ProjectLocationRegistry.create_project()` operation. A
successful command prints the stable project ID, checkout path, and generated
location ID.

The project ID must be 3–64 lowercase characters and may contain letters,
numbers, dots, underscores, and hyphens; it must start with a letter or number.
The display name defaults to the project ID. Supported project types are
`generic`, `python`, `python-ai`, `web`, `uefn-verse`, and `game-dev`.
The initial executor harness defaults to `direct`; select `codex`, `hermes`,
or `omp` when that is the intended starting point.

Creation does not initialize Git, create source files, install dependencies,
or configure model credentials. It does not start PostgreSQL or the full
application runtime. If metadata creation or registration fails, the registry
operation rolls back only metadata it created; the CLI also removes a newly
created empty leaf directory. Existing checkout contents are never removed.

## Register an existing checkout

An existing checkout must already contain a valid
`.frankenstein/project.yaml` manifest:

```powershell
.\.venv\Scripts\frank.exe project register .\existing-project
```

Use `--inactive` to add another checkout without changing the active checkout:

```powershell
.\.venv\Scripts\frank.exe project register .\another-checkout --inactive
```

Registration validates the manifest and canonical path and rejects duplicate
checkout registrations. It does not modify the project manifest.

## Inspect registered projects

```powershell
.\.venv\Scripts\frank.exe project list
```

The active checkout is marked with `*`. A project may have multiple
registered checkouts, but only one active checkout at a time. Changing the
active checkout does not redirect tasks that already captured a checkout
snapshot.

For the full identity, storage, relocation, integrity, and authorization
contracts, see
[Project Registry and Location Management](../architecture/PROJECT_REGISTRY_AND_LOCATIONS.md).
