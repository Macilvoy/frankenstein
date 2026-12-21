# Task Artifact Boundary

**Status:** The first adapter-side discovery boundary is implemented for Codex.
Task-scoped durable registration, listing, and content retrieval through
Frankenstein services and the CLI remain pending. Artifacts are not yet
exposed by \`frank task result\` or another user-facing command.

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
2. Persist validated, redacted metadata and content under the owning task and
   attempt.
3. Revalidate task/project authorization on every list and read operation.
   Retrieval must fail closed if the deployment-owned project authorization
   resolver is not configured; the repository's optional resolver must not be
   mistaken for an always-on default.
4. Enforce artifact-specific ownership, status, size, and content-hash checks.
5. Expose only opaque artifact IDs and safe metadata; never return native paths.
6. Add task-scoped CLI listing and bounded content export, with tests for
   cross-task access, symlink/path attacks, tampering, and size limits.

Until those steps are complete, artifacts remain unavailable through the CLI.
