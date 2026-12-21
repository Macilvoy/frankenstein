# Task Artifact Boundary

**Status:** Codex adapter discovery, durable repository persistence, terminal coordinator collection, task-authorized service retrieval, and bounded CLI listing/export are implemented. Export requires an explicit destination and never overwrites an existing file.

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
  For managed-credential executions, the coordinator keeps the execution's
  secret redactor alive through terminal artifact collection and applies it
  before the deployment redactor for strict UTF-8 `text/plain`, bounded JSON
  (`application/json` and `+json`), and bounded XML (`application/xml`, `text/xml`,
  and `+xml`). Media-type matching is case-insensitive. Plain text is scrubbed as UTF-8 text. JSON is parsed and scrubbed
  structurally across all string values and object keys, then serialized and
  re-identified. JSON rejects duplicate keys, post-redaction key collisions,
  non-finite numbers, invalid UTF-8, inputs over 5 MiB, nesting beyond 64 levels,
  and more than 250,000 JSON nodes. XML parsing forbids DTDs, entities, and
  external resources; text/tail nodes and attribute values are scrubbed. XML
  comments, processing instructions, secret-bearing element/attribute names,
  malformed UTF-8/XML, inputs over 5 MiB, nesting beyond 64 levels, and more
  than 250,000 elements/attributes fail closed. XML is serialized and
  re-identified. Credentialed binary and other unsupported media types fail
  closed; no generic byte replacement is attempted. The execution secret
  redactor is cleared after collection, including collection failures.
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

## Coordinator collection and service retrieval

`create_application(artifact_redactor=...)` passes a deployment-owned
implementation into the shared execution coordinator. The composition layer
validates that it exposes `redact_artifact`; the format-aware implementation
and its verification policy remain deployment responsibilities. No default
identity or text-only redactor is installed.

The execution coordinator accepts an optional, deployment-injected
artifact-specific redactor. On terminal result polling, adapters that expose
both listing and read methods are collected as one bounded set. Frankenstein
validates the complete listing before reads, verifies every raw payload,
redacts and re-identifies every item, and calls the repository only after the
entire transformed set has passed validation. The repository transaction
persists the set atomically and is idempotent for identical retries.

If the redactor is absent, collection is recorded as blocked and no artifact
bytes are stored. Listing, reading, validation, redaction, or persistence
failures are isolated from the already-reconciled task result; only a bounded
failure type is recorded, never adapter exception text, native paths, metadata,
or bytes. A failed collection stages no partial set. Successful and empty
collection states prevent repeated terminal polls from collecting again.
Credentialed executions require the trusted artifact redactor. Their
execution-scoped managed-secret redactor remains available until artifact
collection completes. Managed-secret scrubbing supports strict UTF-8 `text/plain`, bounded JSON
(`application/json` and `+json`), and bounded XML (`application/xml`, `text/xml`,
and `+xml`). XML parsing forbids DTDs/entities/external resources; comments,
processing instructions, secret-bearing element/attribute names, malformed
input, and structural-limit violations fail closed. Binary and other unsupported
formats remain blocked for credentialed executions. The secret redactor is cleared after terminal collection. A
durable attempt marker records that managed-secret artifact redaction is
required. After worker restart, if the in-memory secret redactor cannot be
reattached, credentialed artifact collection is blocked rather than falling
back to the deployment redactor alone.

The orchestration service exposes metadata listing and individual byte
retrieval only after task-scope authorization. The repository independently
enforces its configured project authorization resolver on each operation.

## Remaining boundary

The adapter-side source is not itself authorization to disclose an artifact.
The CLI exposes `frank task artifacts TASK_ID ATTEMPT_ID` for metadata-only
listing and `frank task artifact TASK_ID ATTEMPT_ID ARTIFACT_ID --output PATH`
for one explicit export. Both operations call the task-authorized orchestration
service; repository-level project authorization remains mandatory. Listing
never prints native adapter paths. Export requires an existing parent
directory, rejects symlinked/redirected parent paths, creates the destination
exclusively, and refuses to overwrite existing files. The trusted
artifact-specific redactor must still be supplied by deployment
configuration; without it, collection remains blocked. The CLI cannot make
blocked or uncollected artifacts available.


## Durable repository boundary

Migration 006 adds a separate BYTEA-backed artifact table, bound to both task
and execution attempt. Repository writes require a configured project
authorization resolver, a matching terminal attempt, verified content hashes,
and the shared per-file, per-attempt count, and aggregate size limits. A
conflicting artifact ID cannot overwrite existing bytes. Listing returns
metadata only; content reads revalidate the stored length and SHA-256 digest.
The coordinator, service, and CLI now call this boundary. CLI listing exposes
metadata only; export retrieves one content-verified artifact at a time.
