# Execution Provider Boundary

**Status:** The shared worker is platform- and harness-agnostic. Native harness
adapters accept an optional platform-neutral `HarnessExecutionProvider`.
The ordinary local path uses each harness's native process adapter and does
not require detached supervision or a platform-specific service.

## Product and deployment assumptions

Frankenstein is a single-user, local-first application running on the user's
machine. It is not a multi-tenant SaaS or a distributed worker fleet. Use
local PostgreSQL, local files, and native harness processes where those are
sufficient. Do not introduce infrastructure for hypothetical scale.

## Ownership

- **Orchestrator:** tasks, attempts, authorization, leases, retries, and final
  task state.
- **Worker:** claim work, dispatch through the execution coordinator, maintain
  leases, poll outcomes, and finalize tasks.
- **Execution coordinator:** persist execution identity and status, normalize
  results, and delegate recovery/acknowledgement contracts.
- **Harness adapter:** translate Frankenstein requests to a harness's native
  command and translate native results back. Harness-specific behavior stops
  here.
- **Execution provider (optional):** supply an alternate process/runtime
  implementation, durable output, or live restoration. It is injected through
  `HarnessExecutionProvider`; the worker does not know its operating system
  or implementation.

## Required invariants

1. The orchestration core contains no operating-system, harness, or model
   conditionals.
2. A worker lease expiring does not prove that a native execution stopped.
   Preserve execution identity and reconcile before considering redispatch.
3. Recovery must restore the existing execution; it must never silently call
   `start` again for an ambiguous attempt.
4. Adapter/provider recovery capabilities are explicit. Unsupported recovery
   remains uncertain and fails closed.
5. Completion acknowledgement is optional and is required only when the
   configured provider explicitly declares it. Its durable intent is written
   before task finalization; remote acknowledgement follows finalization.
6. The default local native-process path must not load or initialize optional
   platform-specific supervision infrastructure.
7. Platform-specific process controls belong in an optional provider module.
   Harness adapters receive that provider by injection and do not import it.
8. Generic tests use deterministic fake adapters/providers. Real harness tests
   are smoke tests. Platform-provider acceptance is separate and must not
   impose harness-specific thresholds on generic orchestration tests.

## Current implementation

- `HarnessExecutionProvider` defines the neutral start/result/cancel boundary.
  The execution coordinator persists the adapter-declared recovery capabilities
  with the attempt so lease recovery does not branch on harness or OS. Legacy
  process identities retain a narrowly scoped fallback only when the capability
  field is absent; an explicitly empty capability list disables automatic
  recovery.
- `ExecutionCompletionStore` defines optional durable acknowledgement
  persistence. A provider-specific registry composition injects its store;
  the shared execution coordinator does not import a platform implementation.
- Hermes and OMP adapters accept an optional provider without importing the
  Windows supervisor implementation.
- The Windows detached supervisor remains an opt-in provider composed by
  `build_windows_supervisor_harness_registry`. It is not the default registry
  and is not required for normal local execution.
- The shared worker contains no Windows supervisor imports, supervisor
  metadata parsing, or platform-specific recovery branch.
- Provider restoration is considered supported only when a real restoration
  provider is configured; the presence of an adapter method alone is not
  treated as proof of support.
- Provider-specific persisted execution metadata is serialized by the adapter,
  not by the generic execution coordinator.
- Optional completion persistence is attached to the registry composition and
  is only used when an adapter explicitly declares that it needs a completion
  acknowledgement.

## Deferred

Do not expand the detached Windows provider, add another supervisor layer, or
require OMP restart acceptance unless a concrete local reliability or security
requirement demonstrates that the simpler native process path is insufficient.

## Native request-delivery contract

Every adapter consumes the same Frankenstein-owned request envelope before
starting its native agent loop. `HarnessExecutionRequest.prepare_native_delivery()`
renders the task prompt, reference context, project/checkout identity, approved
capability requirements, and execution constraints into one deterministic
native prompt. Context is JSON-encoded inside a dynamically sized fence and is
explicitly labelled untrusted reference data. Ordinary local Codex, Hermes,
and OMP processes receive the prompt through stdin (Hermes query-file stdin,
OMP print-mode stdin, and Codex stdin), avoiding Windows command-line limits.
The optional detached Windows supervisor retains argv transport and rejects
command lines above a conservative 30,000 UTF-16-code-unit budget. Injected
execution providers receive the prepared request object and must honor its
rendered prompt. Unsupported context values, non-finite numbers, excessive
nesting, and context larger than 4 MiB fail before process launch.

The request carries a content-free delivery fingerprint and bounded counts:
renderer version, prompt SHA-256, prompt/context sizes, context-entry count,
capability/constraint counts, and project-scoped flag. The coordinator stores
these fields with the native execution identity; raw context and prompt content
are not copied into execution metadata. The native process still receives its
verified project working directory independently of the prompt.

Adapter-owned prompt suffixes are included in the final prompt fingerprint and
are separately identified. For example, Codex appends its artifact-destination
instruction because its artifact collector is currently Codex-specific; the
base fingerprint remains available for comparing common Frankenstein-owned
inputs across harnesses.

The approved capability list describes task requirements; it is not a grant of
native tool permissions. Native tools and their approval/sandbox controls
remain owned by each harness. `native_tool_inventory` therefore remains
unknown until a harness-specific discovery provider supplies evidence. This
contract makes Frankenstein-owned input delivery consistent; it does not make
native agent loops, system prompts, or model-server requests identical.
