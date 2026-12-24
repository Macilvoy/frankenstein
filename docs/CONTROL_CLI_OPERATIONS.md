# Control CLI Operations

The Control CLI is the current operator interface for durable Control operations.
It uses the shared transport-neutral Control API and PostgreSQL operation store;
it does not implement a second lifecycle path.

## Prerequisites

- Run on Windows. The current CLI identity adapter reads the current process
  access token's user SID. It identifies the process account; it is not an
  interactive sign-in or a fresh credential prompt.
- Configure the local PostgreSQL runtime and apply the repository migrations
  before using durable operation commands.
- Start Frankenstein through the normal `frank` CLI entry point. The
  application lifecycle starts and verifies configured required services.

## Commands

List recent operations:

```powershell
frank control operations list
frank control operations list --state running --limit 25
```

Inspect a snapshot or read its event history:

```powershell
frank control operations get OPERATION_ID
frank control operations events OPERATION_ID
frank control operations events OPERATION_ID --after-sequence 12 --limit 100
```

Reconnect from an event cursor. The response contains a fresh operation
snapshot, the events after the exclusive cursor, the next sequence, and
whether another page is available:

```powershell
frank control operations reconnect OPERATION_ID --after-sequence 12 --limit 100
```

Request cancellation or evidence-based reconciliation:

```powershell
frank control operations cancel OPERATION_ID --confirm
frank control operations reconcile OPERATION_ID --confirm
```

The CLI help distinguishes queued-only cancellation from evidence-based reconciliation of running operations. Both state-changing commands require the explicit `--confirm` flag. They are
also added to the per-invocation command allowlist only when that flag is
present. All commands are authorized through the shared Control API.

## Lifecycle and safety boundaries

- **Cancellation:** the generic Control store cancels queued operations only.
  It does not mark a running operation cancelled without a safe interruption
  signal from its owning execution subsystem.
- **Reconciliation:** only running operations with uncertain outcomes can be
  reconciled. The resolver must obtain authoritative service or integration
  state and return explicit evidence. Reconciliation never replays the original
  command or retries its side effect.
- **Supported automatic evidence resolvers:** managed service start, stop,
  and recover operations, plus managed integration installation. Other
  operation types remain unresolved until an authoritative resolver exists.
- **Concurrency:** operation execution, cancellation, and reconciliation are
  serialized by the durable per-operation lock. Lifecycle changes remain
  version-checked and event-backed.
- **Identity:** the Windows process-token provider creates short-lived
  principal assertions from the current process SID. The authorizer checks
  issuer, provider, actor/subject binding, expiry, and assertion freshness.
  The command policy is immutable and explicitly allowlists command names.
- **Output:** Control API serialization recursively redacts credential-bearing
  fields and local filesystem paths before CLI output.

## Deferred interfaces

HTTP transport and the optional web dashboard are deferred. Future interfaces
must consume the same Control API and authorization boundary rather than
creating parallel operation or lifecycle logic.


Identity acquisition is fail-closed: native token errors, malformed SID/provider output, and adapter failures all produce the same concise denial. No command is dispatched when the current process identity cannot be established.


## Optional local HTTP interface and dashboard

The CLI remains the primary headless operator interface. An optional local
HTTP listener and browser dashboard can be started explicitly:

```powershell
$env:FRANKENSTEIN_CONTROL_HTTP_TOKEN = "<locally-generated-URL-safe-secret>"
frank control serve --port 8765
```

Use a cryptographically random URL-safe token of 32–512 characters. Keep it
in the process environment or an approved local secret store; do not commit it,
paste it into logs, or share it. The dashboard prompts for the token and keeps
it only in page memory. It does not write the token to localStorage or
sessionStorage.

Open `http://127.0.0.1:8765/`. The server refuses non-loopback bind addresses
and rejects requests whose peer or Host header is not loopback. It exposes
`GET /health` and `POST /v1/commands`; the command envelope contains
`command_id`, `name`, and `payload`. Actor identity is derived from the
authenticated listener configuration, never from client JSON. The command envelope
may include `confirmed: true` for a consequential action; the shared Control
API rejects unconfirmed mutations before authorization. The shared
Control authorizer independently checks the actor against the current
Windows process-token principal and its explicit allowlist.

The initial dashboard supports operation listing/inspection, event history,
queued cancellation, service listing, and environment inspection. Cancellation
is still limited to queued operations. Evidence-based reconciliation remains
in the CLI because the dashboard does not yet collect and present authoritative
reconciliation evidence. Streaming event delivery and broader task/project/
worker workflows are still planned. The HTTP interface is not remotely
accessible and is not started automatically.
