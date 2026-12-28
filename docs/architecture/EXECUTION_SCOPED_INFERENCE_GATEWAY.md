# Execution-scoped local inference gateway

Status: accepted design; implementation not yet enabled.

## Decision

Hermes and Oh My Pi (OMP) must not receive the stored local-model API key. A
model-facing agent can inspect its own process environment and may use its
tools to disclose or persist environment values. The existing process adapters
therefore continue to reject prepared credentials until a separate,
model-isolated delivery path is implemented and verified.

Use a Frankenstein-owned, per-execution inference gateway as that path:

1. The trusted worker resolves `local-model-api-key` from the existing native
   OS credential store through the existing credential lease and authorization
   flow.
2. A gateway owned by the execution supervisor holds the upstream key only in
   memory and forwards a narrowly defined OpenAI-compatible inference API to
   the configured local model endpoint.
3. The harness receives only a cryptographically random, execution-specific
   bearer token and the gateway's loopback URL. The token authorizes inference
   through this gateway; it is not valid at the upstream model server.
4. The gateway is closed and its token invalidated when the harness process
   tree reaches a terminal state, is cancelled, or fails to launch. The
   credential lease is closed at the same boundary.
5. The gateway has no persistence, request-body logging, token logging, or
   ability to select an upstream host from client input.

The existing credential store, leases, authorization policy, audit events,
and execution identity remain the source of truth. This design does not add a
second secret vault or broaden the existing Hindsight delivery contract.

## Harness integration

### Hermes

Hermes supports custom OpenAI-compatible endpoints using
`OPENAI_BASE_URL` and `OPENAI_API_KEY`. The managed launch must point the
active model provider at the execution gateway without rewriting the user's
global configuration or `~/.hermes/.env`. Configuration precedence and
auxiliary-model routing must be verified against the installed Hermes version
before enabling the adapter.

### Oh My Pi

OMP custom providers support an OpenAI-compatible `baseUrl` and an
`apiKey` that resolves an environment-variable name. Its active
`models.yml` is normally under the agent config directory, and
`PI_CONFIG_DIR` can isolate that directory. The managed launch should use a
private per-execution config root and point its custom provider at the gateway;
the config may contain the environment-variable *name*, never the token value.
Do not configure OMP's independent auth broker as a second Frankenstein
credential store.

## Gateway security contract

- Bind only to IPv4 loopback on an OS-assigned ephemeral port. Never bind
  wildcard, LAN, or public interfaces.
- Generate at least 256 bits of token entropy per execution. Compare bearer
  tokens in constant time. Do not reuse tokens across retries or executions.
- Keep the upstream URL fixed by trusted configuration (currently the local
  OpenAI-compatible Unsloth endpoint). Reject absolute-form request targets,
  redirects, alternate hosts, and client-controlled upstream URLs.
- Initially allow only the inference routes proven necessary by Hermes and OMP.
  Reject every other path and HTTP method. In particular, do not expose
  arbitrary proxying, filesystem access, credential-management APIs, or
  provider discovery outside the required model-list route.
- Bound header size, body size, concurrent requests, connection lifetime, and
  upstream timeout. Reject malformed content lengths and unsupported transfer
  encodings. Do not buffer unbounded streaming responses.
- Strip hop-by-hop headers and upstream authentication from responses. Never
  forward the per-execution bearer token upstream.
- Do not log authorization headers, request bodies, prompts, completions, or
  upstream key material. Diagnostics may record route, status, duration, and
  bounded error categories only.
- Clear references to the upstream secret and close the credential lease when
  the gateway stops. Python cannot guarantee secure zeroization of immutable
  strings; minimize copies and lifetime, and do not claim memory zeroization.
- Treat same-user local processes as a threat to the upstream key, but not as
  fully isolated from the short-lived proxy token if they can inspect the
  harness process. The proxy token is a narrow, temporary capability, not a
  replacement for OS process isolation.
- The gateway must be started and owned by the same supervisor that owns the
  native process lifetime. A detached worker must not depend on a transient
  CLI parent process.
- On Windows AppContainer, explicitly verify loopback connectivity and policy.
  Do not silently weaken AppContainer isolation or add a broad loopback
  exemption. If loopback cannot be made compatible with the existing
  confinement model, keep automatic credential delivery disabled and design a
  restricted broker transport before proceeding.

## Required implementation and verification gates

1. **Protocol inventory:** capture the actual model and inference routes used
   by the installed Hermes and OMP versions, including streaming behavior,
   model discovery, and any auxiliary calls. Keep the allowlist minimal.
2. **Gateway core:** implement an independently testable gateway with fixed
   upstream routing, per-execution bearer auth, bounded I/O, streaming
   support where required, redacted diagnostics, and deterministic shutdown.
3. **Lifecycle integration:** create the gateway only after credential
   authorization and lease preparation; attach it to the supervisor's
   execution record; revoke it on every terminal/error/cancel path and during
   worker shutdown/recovery.
4. **Hermes adapter:** use an execution-private environment/config overlay;
   preserve user config and do not place the upstream key in Hermes env,
   config, command line, task data, or logs.
5. **OMP adapter:** use an execution-private config root; keep only the proxy
   token environment-variable reference in provider config; preserve user
   config and avoid OMP's independent credential store for this endpoint.
6. **Confinement tests:** prove loopback access under the actual Windows
   AppContainer/job configuration, and prove a process outside the execution
   cannot use the gateway token after termination.
7. **Regression tests:** cover wrong/missing token, cross-execution token
   reuse, disallowed route/method, alternate-host attempts, oversized bodies,
   timeouts, upstream errors, stream cancellation, launch failure, process
   crash, cancellation, worker restart, and redaction.
8. **Operational proof:** run a real Hermes and OMP inference against the local
   Unsloth endpoint and confirm the upstream key is absent from both process
   environments, all harness config files, task records, command lines, and
   captured output.

Until all gates pass, Hermes and OMP must continue to reject automatic
local-model credential delivery. Hindsight remains a separate trusted managed
child-process consumer under its already implemented child-only environment
delivery.

## Upstream interface references

- Hermes environment variables: https://github.com/hermes-agent-org/hermes/blob/main/website/docs/reference/environment-variables.md
- Hermes configuration: https://github.com/hermes-agent-org/hermes/blob/main/website/docs/user-guide/configuration.md
- OMP provider configuration: https://github.com/can1357/oh-my-pi/blob/main/docs/providers.md
- OMP auth broker and gateway: https://github.com/can1357/oh-my-pi/blob/main/docs/auth-broker-gateway.md
