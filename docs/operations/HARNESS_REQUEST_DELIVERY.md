# Native harness request delivery

## What Frankenstein guarantees

Before dispatch, Codex, Hermes, and Oh My Pi receive a common rendered request
containing:

- The task prompt.
- Context supplied by the Context Engine or an evaluation fixture.
- Project and verified checkout identifiers, when present.
- Approved capability requirements.
- Execution constraints.

Context is JSON-encoded and explicitly marked as untrusted reference material.
It cannot override task scope, approved requirements, permissions, or security
policy. The project working directory is separately pinned by Frankenstein.

The ordinary local Codex/Hermes/OMP process paths deliver prompts through
stdin, avoiding Windows command-line length limits. Hermes uses its
`--query-file -` mode; OMP uses headless print-mode stdin; Codex already reads
its prompt from stdin. The optional detached Windows supervisor still launches
with argv and therefore rejects a command line above a conservative 30,000
UTF-16-code-unit budget before creating the native process. Injected execution
providers receive the prepared request object and must honor its rendered
prompt contract.

A 4 MiB context-delivery limit, maximum nesting depth, deterministic JSON
encoding, and content-free SHA-256 delivery fingerprint make the boundary
bounded and inspectable. Unsupported context objects fail closed before native
process launch.

## What Frankenstein does not guarantee

- Identical system prompts, agent loops, reasoning behavior, context windows,
  sampling settings, or model-server requests across harnesses.
- Identical native tool inventories or tool semantics.
- That a required capability is granted merely because it appears in the
  approved task requirements.
- That a native harness obeyed every instruction; the fingerprint proves what
  Frankenstein prepared and dispatched, not what the model internally attended
  to or what tools it invoked.

Native tools, approval prompts, and sandbox behavior remain harness-managed.
Do not describe the adapters as exposing one common tool catalog.

## Delivery evidence

Run `frank task targets` to inspect each harness's adapter capabilities. The
Frankenstein-owned request-delivery capabilities should be marked verified;
native tool inventory, native system-prompt parity, context-window parity,
inference-setting parity, and model-server request parity are explicitly
unknown until a harness-specific source can verify them.

For a persisted evaluation run, inspect the content-free delivery evidence with:

```powershell
frank evaluation experiments native-attempt EXPERIMENT_ID RUN_ID
```

The returned metadata includes the renderer version, base and final prompt
fingerprints, transport, context counts, approved capability/constraint
counts, project scope, and any adapter-owned suffix identifier. It does not
include the prompt or context contents. Codex currently has a verified
Frankenstein artifact collector and therefore appends a Codex-only artifact
destination instruction; compare `frank_request_delivery_base_sha256` for
common-input parity and the final SHA-256 to see adapter-specific prompt
differences. Hermes/OMP artifact collection is not yet verified.

Each execution records the renderer version, SHA-256 of the rendered prompt,
prompt character count, context entry/character counts, approved capability
and constraint counts, and whether the request is project-scoped. These fields
contain no prompt or context content.

The evidence can establish that Frankenstein prepared the same request
envelope for two routes when their fingerprints match. Different fingerprints
mean the effective Frankenstein-owned inputs differed and should be diagnosed
before interpreting a harness comparison. Matching fingerprints do not prove
identical native system prompts or identical model-server payloads.
