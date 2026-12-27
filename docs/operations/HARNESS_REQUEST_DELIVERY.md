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

For a persisted evaluation run, inspect the content-free delivery evidence with:

```powershell
frank evaluation experiments native-attempt EXPERIMENT_ID RUN_ID
```

The returned metadata includes the renderer version, prompt fingerprint,
context counts, approved capability/constraint counts, and project-scoped
flag. It does not include the prompt or context contents.

Each execution records the renderer version, SHA-256 of the rendered prompt,
prompt character count, context entry/character counts, approved capability
and constraint counts, and whether the request is project-scoped. These fields
contain no prompt or context content.

The evidence can establish that Frankenstein prepared the same request
envelope for two routes when their fingerprints match. Different fingerprints
mean the effective Frankenstein-owned inputs differed and should be diagnosed
before interpreting a harness comparison. Matching fingerprints do not prove
identical native system prompts or identical model-server payloads.
