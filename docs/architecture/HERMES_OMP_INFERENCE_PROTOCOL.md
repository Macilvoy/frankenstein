# Hermes and OMP inference protocol inventory

Status: interface research complete; runtime capture against the installed Windows
versions is still required before enabling credential delivery.

## Findings from upstream interfaces

### Hermes

The current Hermes environment-variable reference documents
`OPENAI_API_KEY` and `OPENAI_BASE_URL` for custom OpenAI-compatible
endpoints. Its configuration guide also supports per-model-slot custom
`base_url` and `api_key` values, including auxiliary tasks. A gateway
integration must therefore account for more than the primary chat model:
auxiliary vision, compression, and fallback model slots can be independently
configured and must either be deliberately routed or explicitly left
uncredentialed.

The current upstream docs describe `config.yaml` as the configuration source
for model endpoint settings in newer revisions, while the environment reference
continues to document the API key as a secret. Do not assume that overriding
`OPENAI_BASE_URL` in the process environment wins over the installed version's
config. Validate the actual Hermes 1.0.2 resolution order and config path in the
target Windows installation before building the overlay.

### Oh My Pi

OMP custom providers in `models.yml` support `baseUrl`, an API selector
(`openai-completions` or other supported transports), and an `apiKey` that
can name an environment variable. `authHeader: true` enables bearer-header
authentication. The normal config path is `~/.omp/agent/models.yml`; current
documentation describes provider configuration and keyless local providers.
An isolated per-execution config root is preferable to editing the user's
global model registry.

OMP may select different transports depending on the model/provider entry.
The gateway must not assume that configuring an OpenAI-compatible base URL
means every request uses the same route. The exact routes and streaming framing
must be captured from the installed OMP 19.8.6 process.

## Transport decision for Windows confinement

Do not make the HTTP loopback gateway the default Windows design.

Frankenstein already has an AppContainer-authenticated named-pipe broker
transport. It verifies the connected process is in the expected AppContainer,
has the expected user and package SIDs, and belongs to the execution Job
Object before accepting a request. That is a stronger fit for the existing
Windows confinement boundary than relying on AppContainer loopback exemptions.

However, the current credential broker protocol is deliberately a one-request,
bounded JSON RPC protocol (16 KiB request / 64 KiB response). It is suitable
for bounded broker operations, not token streaming or large inference payloads.
Do not route model inference through the existing credential broker operation
frame, and never return the upstream API key through that broker.

The Windows inference transport should therefore be a separate, streaming
named-pipe protocol that reuses the existing peer-authentication and Job Object
membership checks, but has its own bounded framing and cancellation contract.
The trusted supervisor-side gateway owns the upstream key and makes the fixed
HTTP connection to the local Unsloth endpoint. The AppContainer harness gets
only access to its per-execution pipe endpoint; the supervisor authenticates
the peer at connection time and binds the connection to the one execution.
No upstream key or reusable bearer credential is sent to the harness.

A cross-platform transport abstraction can be retained above this boundary.
Windows uses the authenticated named-pipe transport. Other platforms must
provide an equivalently restricted local IPC transport before enabling
automatic delivery; do not silently fall back to an unauthenticated TCP
listener.

## Required protocol capture

Before implementing the transport, capture requests from the installed
versions using a non-secret local test endpoint:

- Hermes 1.0.2: primary model discovery, chat completion request, streaming
  response, tool-call round trip, cancellation, and any auxiliary-model call
  made by the test scenario.
- OMP 19.8.6: configured provider/model discovery, primary inference request,
  streaming response, tool-call round trip, and cancellation.
- Record only method, route, selected transport, content type, framing, and
  bounded payload shape. Do not retain prompts, completions, authorization
  values, or model credentials in the fixture.
- Confirm whether either harness requires `GET /models`, `GET /v1/models`,
  `POST /v1/chat/completions`, `POST /v1/responses`, or additional routes.
  Do not infer this allowlist from documentation alone.

## Sources

- Hermes environment variables:
  https://github.com/hermes-agent-org/hermes/blob/main/website/docs/reference/environment-variables.md
- Hermes model and auxiliary endpoint configuration:
  https://github.com/hermes-agent-org/hermes/blob/main/website/docs/user-guide/configuration.md
- OMP custom provider configuration:
  https://github.com/can1357/oh-my-pi/blob/main/docs/providers.md
- Frankenstein Windows broker IPC:
  `integrations/windows_broker_ipc.py`
- Frankenstein bounded broker message protocol:
  `core/credentials/broker_protocol.py`
