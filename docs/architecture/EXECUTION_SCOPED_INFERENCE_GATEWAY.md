# Execution-scoped local inference gateway

Status: transport, optional supervisor lifecycle hook, and credential-leased local HTTP gateway core implemented; default worker integration and harness adapters pending.

## Decision

Hermes and Oh My Pi (OMP) must not receive the stored local-model API key.
A model-facing agent can inspect its own process environment and may use its
tools to disclose or persist environment values. The existing process
adapters therefore continue to reject prepared credentials until a separate,
model-isolated inference path is implemented and verified.

Use a Frankenstein-owned, per-execution inference gateway:

1. The trusted supervisor resolves `local-model-api-key` through the existing
   native OS credential store, credential lease, and authorization flow.
2. The supervisor-side gateway holds the upstream key only in memory and
   forwards a narrowly defined OpenAI-compatible inference protocol to the
   configured local model endpoint.
3. The harness receives no upstream key and no reusable bearer token. It
   connects to an execution-specific local IPC endpoint. The transport
   authenticates the actual client process and binds it to the execution.
4. The gateway is stopped and the endpoint revoked when the harness process
   tree reaches a terminal state, is cancelled, fails to launch, or the
   supervisor shuts down. The credential lease closes at the same boundary.
5. The gateway has no persistence, request-body logging, prompt/completion
   logging, or ability to select an upstream host from client input.

The existing credential store, leases, authorization policy, audit events,
and execution identity remain the source of truth. This design does not add a
second secret vault or broaden the existing Hindsight delivery contract.

## Transport architecture

### Windows

Use a dedicated streaming named-pipe inference transport, hosted by the same
trusted supervisor that owns the native process. Reuse the peer-authentication
primitives and execution binding from
`integrations/windows_broker_ipc.py`: verify the connected process token,
expected user SID, per-execution AppContainer package SID, and membership in
the execution Job Object before accepting inference frames.

Do **not** reuse the existing credential broker request/response protocol for
inference. `core/credentials/broker_protocol.py` intentionally limits
requests to 16 KiB and responses to 64 KiB, and models can return arbitrarily
larger streamed content. Do not return the upstream API key through any broker
operation. The inference pipe needs its own bounded streaming frame protocol,
backpressure, cancellation, and connection lifetime rules.

Do not host the HTTP bridge in the full-trust supervisor: an AppContainer
harness cannot connect to a full-trust loopback listener by default. Do not
weaken AppContainer isolation or add a broad loopback exemption to make that
topology work.

The selected compatibility topology is a small harness wrapper launched as
the execution's AppContainer child. The wrapper connects to the supervisor's
authenticated named pipe, hosts the HTTP-to-pipe bridge on 127.0.0.1 inside
that same AppContainer, then launches the actual Hermes/OMP process as a
sibling in the same package and Job Object. Windows permits same-package
AppContainer sibling loopback communication while denying the full-trust host
in the native acceptance probe. The new wrapper acceptance test exercises
the complete sibling-HTTP-to-supervisor-pipe path; it still requires execution
on the target Windows machine before enabling the topology.

The wrapper receives only the pipe name and a fresh execution-scoped local
bridge capability. It exposes that capability to the harness only as the
local gateway API key. This capability is not the upstream Unsloth key and is
not an authorization boundary between processes in the same AppContainer;
the actual security boundary remains the named-pipe peer authentication,
package SID, Job Object membership, and supervisor-owned credential lease.

### Other platforms

Keep a transport abstraction above the gateway. macOS and Linux must provide
an equivalently restricted local IPC transport with peer identity and
execution-lifetime binding before enabling automatic delivery. Do not silently
fall back to an unauthenticated TCP listener or expose a cross-user socket.

## Harness integration

### Hermes

Hermes supports custom OpenAI-compatible endpoints and environment-based API
keys. Current upstream documentation also describes model-slot-specific
endpoint and key settings for auxiliary tasks. The integration must verify
the installed Hermes 1.0.2 configuration precedence and config-home behavior.
Do not assume that setting `OPENAI_BASE_URL` in the process environment
overrides the installed config, and do not rewrite the user's global
`~/.hermes/.env` or `config.yaml`.

### Oh My Pi

OMP custom providers in `models.yml` support a `baseUrl`, a selected API
transport, and an `apiKey` environment-variable reference. The usual model
registry is `~/.omp/agent/models.yml`. Use a private per-execution config
root and preserve the user's global registry. The gateway client transport
must map OMP's selected HTTP API transport to the local IPC protocol without
exposing the upstream key or using OMP's independent auth broker as a second
credential store.

## Streaming frame protocol

The first transport-independent framing implementation is
`core/inference_ipc_protocol.py`. It defines a versioned binary frame with a
length prefix, frame kind, UUID stream identifier, and opaque payload:

- Control frames (`REQUEST_START`, `RESPONSE_START`, `ERROR`) carry strict
  JSON objects, reject duplicate keys and non-finite numbers, and are limited
  to 64 KiB.
- Data frames (`REQUEST_DATA`, `RESPONSE_DATA`) carry opaque bytes and are
  limited to 256 KiB per frame, allowing incremental streaming without
  base64 expansion or requiring a complete response in memory.
- End and cancellation frames carry no payload.
- Unknown versions/kinds, truncated frames, mismatched lengths, and oversized
  payloads fail with bounded error codes that do not include untrusted bytes.

The companion `core/inference_stream_state.py` validates a single stream's
legal transition sequence (request start/data/end, response start/data/end,
cancellation, and terminal errors) and enforces aggregate request/response
byte budgets in addition to per-frame limits. A transport dispatcher must
create one validator per stream ID and apply it to every decoded frame.

The Windows transport implementation is
`integrations/windows_inference_ipc.py`. It creates an execution-named,
message-mode pipe with a DACL for the trusted user and per-execution package
SID, authenticates the connected process token and Job Object membership
before reading frames, and uses the separate inference frame protocol. It
supports bounded multiplexed streams, request/response direction checks,
aggregate byte budgets, cancellation, and full-duplex client I/O. Writes are
synchronous and bounded by the pipe buffer, allowing the kernel pipe to apply
backpressure rather than accumulating an unbounded application queue.

`integrations/windows_inference_http_bridge.py` is a loopback HTTP-to-pipe
adapter. It is intended to run inside the AppContainer wrapper, not in the
full-trust supervisor. It enforces the execution-scoped local capability,
accepts only the two initial OpenAI-compatible routes, bounds request and
response queues, and streams responses with cancellation/backpressure.

The detached Windows supervisor lifecycle accepts an explicitly injected
trusted frame-handler factory. It creates the handler before launching the
child (so credential/lease preparation can fail closed), passes only the
execution-specific pipe name in `FRANKENSTEIN_INFERENCE_PIPE`, binds the pipe
to the created child's package SID and Job Object, starts it before child
resume, and cancels/joins it on terminal, launch failure, or shutdown. The
handler must implement `handle_frame(frame, send_frame)` and `close()`;
the latter owns cancellation of any upstream work and release of its lease.
The factory is a trusted composition dependency, never a bootstrap payload
field. No default handler factory is configured, and the installed Hermes/OMP
worker path does not yet enable this hook.

`integrations/windows_inference_harness_wrapper.py` is the AppContainer-side
HTTP adapter entrypoint. It opens `WindowsInferencePipeClient`, hosts
`WindowsInferenceHttpBridge` inside the AppContainer, and launches the
harness as a sibling process with the per-execution local API base URL and
scoped capability. The bridge removes the local Authorization header before
sending request metadata over the named pipe. The upstream key is still added
only by the supervisor gateway. The wrapper is a launch building block only:
the installed worker does not yet wrap Hermes/OMP commands with it.

Opt-in native Windows AppContainer acceptance tests are provided in
`tests/test_windows_inference_ipc_native.py`; they must still be executed on
the target Windows machine. The lifecycle hook has portable fake-transport
tests, but the upstream gateway, credential lease integration, timeout policy,
harness configuration overlays, and end-to-end operational proof remain
required before use.


## Trusted local-model HTTP gateway core

`integrations/local_model_inference_gateway.py` now provides the supervisor-side
frame handler and factory:

- Resolve `local-model-api-key` through the existing OS credential provider,
  four-layer authorization policy, persistent lifecycle record, and an
  execution-bound `CredentialLease`. A legacy stored key with no lifecycle
  record is registered through the authorized initialization operation; a
  revoked record fails closed.
- The lease is held only in the trusted supervisor handler. Each upstream
  request retrieves the value through the lifecycle guard; the harness never
  receives the key in an environment variable, request metadata, or pipe
  frame. Lease creation, resolution, and closure are recorded in the existing
  append-only credential audit store.
- The HTTP origin is fixed to a loopback address by trusted factory
  configuration. The initial route allowlist is exactly
  `POST /v1/chat/completions` and `GET /v1/models`. Only JSON content and
  minimal Accept metadata are accepted; caller-supplied authorization,
  arbitrary headers, absolute URLs, query paths, and other routes are rejected.
- Request bodies are bounded to 16 MiB, active streams are bounded, responses
  are forwarded in 64 KiB chunks, and HTTP timeouts/cancellation produce
  fixed error codes. Prompts, completions, upstream headers, and key material
  are not logged.

The route set is an initial safe subset, not yet a claim that installed Hermes
and OMP traffic is fully compatible. Real protocol capture is still required.
The factory is not yet configured in the installed worker bootstrap. The
HTTP-to-pipe bridge and AppContainer harness wrapper now exist, with portable
bridge/wrapper tests and an opt-in native sibling-process acceptance test.
The installed worker composition now exposes an explicit
`enable_local_model_inference` opt-in. When enabled, the detached supervisor
creates the existing credential-leased handler and wraps the original harness
command with this AppContainer wrapper. The option remains false by default
until target-Windows acceptance and actual Hermes/OMP protocol capture pass.

## Gateway security contract

- Bind each endpoint to one execution and one authenticated harness process
  tree. Reject peers outside the expected AppContainer, user/package identity,
  or Job Object.
- Use a fresh unguessable endpoint identity per execution. The endpoint name
  is not itself authorization; peer authentication is mandatory.
- Keep the upstream URL fixed by trusted configuration (currently the local
  Unsloth OpenAI-compatible endpoint). Reject absolute-form request targets,
  redirects, alternate hosts, and client-controlled upstream URLs.
- Initially allow only inference routes proven necessary by protocol capture.
  Reject every other path and method. Do not expose arbitrary proxying,
  filesystem access, credential-management APIs, or unrelated provider routes.
- Bound frame size, aggregate request size, header size, concurrent streams,
  connection lifetime, and upstream timeout. Implement backpressure; do not
  buffer unbounded streaming responses.
- Authenticate the IPC peer before reading request content. Bind every stream
  to the fixed task, attempt, harness, and execution context established by
  trusted composition, not by model-controlled payload fields.
- Strip hop-by-hop headers. The upstream credential is added only by the
  trusted gateway and never forwarded back to the harness.
- Do not log authorization data, request bodies, prompts, completions, or
  upstream key material. Diagnostics may record route, status, duration, and
  bounded error categories only.
- Clear references to the upstream secret and close the credential lease when
  the gateway stops. Python cannot guarantee secure zeroization of immutable
  strings; minimize copies and lifetime, and do not claim memory zeroization.
- The gateway must be owned by the supervisor that owns the native process
  lifetime. A detached worker must not depend on a transient CLI parent.
- If the platform cannot provide authenticated IPC and execution-lifetime
  binding, automatic credential delivery stays disabled on that platform.

## Required implementation and verification gates

1. **Protocol capture:** capture actual routes, methods, transports, content
   types, streaming framing, tool-call round trips, model discovery, auxiliary
   calls, and cancellation from the installed Hermes 1.0.2 and OMP 19.8.6.
   Fixtures must exclude prompts, completions, and credentials.
2. **Transport protocol:** implemented with bounded streaming frames,
   per-stream sequencing/budgets, authenticated Windows named pipes,
   cancellation, and optional supervisor lifecycle ownership. Target-Windows
   native acceptance remains pending.
3. **Gateway core:** implement fixed upstream routing, authenticated IPC,
   bounded I/O, streaming, redacted diagnostics, and deterministic shutdown.
4. **Lifecycle integration:** the optional trusted handler hook,
   credential-leased handler factory, HTTP-to-pipe bridge, AppContainer
   wrapper, private Hermes/OMP config overlays, and explicit installed-worker
   opt-in are implemented. Keep the opt-in disabled until target-Windows
   wrapper acceptance, installed Hermes/OMP configuration validation, and
   real inference pass; close must stop upstream work and release the lease on
   terminal, error, cancellation, launch-failure, and shutdown.
5. **Hermes adapter:** use an execution-private configuration overlay and
   gateway client; preserve user config and never place the upstream key in
   Hermes environment, config, command line, task data, or logs.
6. **OMP adapter:** use an execution-private config root and gateway client;
   preserve user config and do not use OMP's independent credential store for
   the Frankenstein-managed local endpoint.
7. **Confinement tests:** prove that only the intended AppContainer process
   tree can connect, that cross-execution access fails, and that the endpoint
   becomes unusable after termination.
8. **Regression tests:** cover unauthorized peers, cross-execution identity,
   disallowed routes/methods, alternate-host attempts, oversized frames,
   backpressure, timeouts, upstream errors, stream cancellation, launch
   failure, process crash, cancellation, worker restart, and redaction.
9. **Operational proof:** run real Hermes and OMP inference against the local
   Unsloth endpoint and confirm the upstream key is absent from both process
   environments, all harness config files, task records, command lines, and
   captured output.

Until all gates pass, Hermes and OMP must continue to reject automatic
local-model credential delivery. Hindsight remains a separate trusted managed
child-process consumer under its already implemented child-only environment
delivery.

## References

- Protocol inventory:
  [Hermes and OMP inference protocol](HERMES_OMP_INFERENCE_PROTOCOL.md)
- Hermes environment variables:
  https://github.com/hermes-agent-org/hermes/blob/main/website/docs/reference/environment-variables.md
- Hermes model and auxiliary endpoint configuration:
  https://github.com/hermes-agent-org/hermes/blob/main/website/docs/user-guide/configuration.md
- OMP custom provider configuration:
  https://github.com/can1357/oh-my-pi/blob/main/docs/providers.md
- Frankenstein Windows broker IPC:
  `integrations/windows_broker_ipc.py`
- Frankenstein bounded credential broker protocol:
  `core/credentials/broker_protocol.py`
