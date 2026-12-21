# Task Artifact Boundary

**Status:** Codex adapter discovery and the repository persistence boundary are implemented. Coordinator collection, service-level retrieval, and CLI export remain pending. Artifacts are not yet exposed by a user-facing command.

## Contract

Adapters may implement the optional \`HarnessArtifactSource\` capability:

- \`list_artifacts(execution_id)\` returns immutable \`HarnessArtifact\` metadata.
- \`read_artifact(execution_id, artifact_id)\` returns bytes for one listed item.
- Metadata contains only an opaque SHA-256 identifier bound to both the safe basename and content digest, safe basename, media
  type, byte length, and SHA-256 content digest. It never contains a native
  path.
- Frankenstein must validate every returned metadata object and verify the
  content length and digest again before persistence or delivery.
- Artifact bytes require a separate, format-aware redaction boundary. The
  text-output `SecretRedactor` is not suitable for arbitrary binary formats.
  A trusted implementation must expose `redact_artifact(artifact, content)`
  and return `ArtifactRedactionResult(content, verified=True)`. The shared
  `redact_and_validate_artifact` helper rejects missing/unverified results,
  rechecks the transformed size, and derives a new content hash and opaque ID.
  A redactor must preserve the declared media format; Frankenstein does not
  assume that arbitrary byte replacement leaves a valid PDF, archive, image,
  or other structured file.
- An adapter without this capability has no artifact support. Missing or
  invalid capability evidence fails closed; consumers must not infer artifacts
  from arbitrary adapter metadata, output text, process logs, or native paths.

## Limits

The shared contract currently bounds a single artifact to 50 MiB, one
execution to 100 artifacts, and aggregate execution artifacts to 200 MiB.
Artifact names must be single safe filename components. The Codex adapter
enumerates only direct regular files in its dedicated per-execution
\`artifacts\` directory; it rejects symbolic links, non-file entries,
execution-root escapes, Windows junctions, hard links, non-terminal manifests,
and files that change while being read. Reads are revalidated against the
listed size and digest.

Codex receives the per-execution directory through
\`FRANKENSTEIN_ARTIFACTS_DIR\` and a prompt convention to place final
deliverables there. The directory is separate from the native output,
event log, and manifest. It is not a general workspace scan. Whether the
native harness can write there depends on its configured sandbox and
filesystem permissions; the adapter does not silently weaken the sandbox.

## Remaining boundary

The adapter-side source is not itself authorization to disclose an artifact.
Before any user-facing retrieval is enabled, Frankenstein must:

1. Integrate the artifact-specific redaction contract into the execution
   coordinator. Until a trusted redactor is configured and verification is
   explicit, artifact persistence must remain disabled.
2. Collect and redact artifacts in the execution coordinator as one atomic set.
3. Add service-level retrieval and CLI export.
4. Preserve the repository's fail-closed project authorization requirement.

Until those steps are complete, artifacts remain unavailable through the CLI.


## Durable repository boundary

Migration 006 adds a separate BYTEA-backed artifact table, bound to both task
and execution attempt. Repository writes require a configured project
authorization resolver, a matching terminal attempt, verified content hashes,
and the shared per-file, per-attempt count, and aggregate size limits. A
conflicting artifact ID cannot overwrite existing bytes. Listing returns
metadata only; content reads revalidate the stored length and SHA-256 digest.
The repository API is implemented, but the coordinator does not yet call it,
so artifacts remain unavailable to users until the next integration step.
