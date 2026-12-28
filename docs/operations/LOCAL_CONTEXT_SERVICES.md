# Local context provider lifecycle

Frankenstein owns the lifecycle of local context processes that it starts. It
does not install software implicitly, take ownership of a healthy service that
was already running, or stop a process it did not start.

## Worker startup and shutdown

When `ApplicationRuntime.create_worker_service()` is called, it first validates
worker composition, then starts required managed services (including the
configured Frankenstein-managed PostgreSQL cluster), and then activates the
Context Engine's local providers for that worker application session. Hindsight reuses an existing healthy endpoint
only when `FRANKENSTEIN_HINDSIGHT_URL` explicitly configures it; otherwise it
starts its Frankenstein-managed executable on the reserved loopback endpoint
or reports a diagnostic if startup is unavailable. OpenWiki starts one Node
bridge when its package is installed and discoverable. Both
remain available across tasks in that session. On shutdown, the Context Engine
closes before the environment manager; only child processes created by that
application are stopped.

Context-provider activation is an optional worker-startup step. A provider
failure is retained as an application diagnostic and does not prevent the
worker from becoming ready or dispatching tasks that do not require that
provider. Required memory/knowledge sources still fail the individual request
when unavailable; they are never represented as successfully retrieved.
Unexpected exceptions from a custom Context Engine startup hook are likewise
contained at the application boundary and are recorded by exception type only.

`frank doctor` remains read-only. It inspects services; it does not start,
stop, install, or repair them. Provider startup failures are recorded as
application diagnostics. They do not prevent unrelated tasks from running.
A task that declares a provider source as required must still handle a missing
provider as a request failure rather than treating an empty result as success.

## Hindsight

Hindsight is optional and is installed explicitly into Frankenstein's isolated
Python environment:

```powershell
frank environment plan hindsight
frank environment install hindsight
```

The package is installed under the Frankenstein runtime root, not into another
project's virtual environment. On Windows the managed executable is resolved
from:

```text
%LOCALAPPDATA%\Frankenstein\runtime\python\hindsight-api\Scripts\hindsight-api.exe
```

The default API endpoint is `http://127.0.0.1:8890`, intentionally separate
from Hindsight's conventional port so Frankenstein does not collide with an
unrelated local Hindsight installation. Override it with
`FRANKENSTEIN_HINDSIGHT_URL` or the executable with
`FRANKENSTEIN_HINDSIGHT_EXECUTABLE`. Automatic startup never searches the ambient
PATH for a Hindsight executable; it uses only the executable installed in
Frankenstein's managed runtime or an explicit override.

When no healthy endpoint exists, Frankenstein starts the configured executable
with a loopback-only bind and waits up to 90 seconds for
`/health/ready`; the child must remain alive through a short readiness-stability
window before the endpoint is accepted. The API inherits the configured Hindsight LLM provider
environment. Frankenstein does not invent or copy API credentials. Configure
the Hindsight LLM provider and any required key before relying on memory
operations. Managed child stdout and stderr are captured at
`%LOCALAPPDATA%\Frankenstein\logs\hindsight-api.log`; startup failures
include that path in the diagnostic. The log is replaced on each managed
startup and is not included in task context or sent to a model.

The process's home directory is isolated under
`%LOCALAPPDATA%\Frankenstein\data\hindsight\profile`. Hindsight's embedded
pg0 database therefore stays outside other projects' directories. The provider
uses the deterministic `project-<stable-project-id>` bank convention and
read-only recall scope already enforced by the Context Engine.

If Hindsight is not installed or is not configured, startup emits a diagnostic
and unrelated tasks remain available. A task that explicitly requires memory
must not silently proceed as if memory had been retrieved.

## OpenWiki

OpenWiki remains optional and is discovered from the configured package root or
the global npm package installation. Node.js and the OpenWiki read-only
retrieval module must be present. Optional overrides are
`FRANKENSTEIN_OPENWIKI_PACKAGE_ROOT` and
`FRANKENSTEIN_OPENWIKI_NODE`.

The bridge is started once during worker application startup. It imports the
retrieval module once and serves serialized JSONL requests for the lifetime of
the session. The bridge is reused across tasks; it is not relaunched for every
retrieval. When the application closes, Frankenstein closes its stdin and
waits for the child to exit, escalating to termination only if graceful
shutdown fails.

OpenWiki retrieval remains read-only and bound to the verified project checkout.
It does not start a permanent Windows background service and is not launched at
machine boot.

## Ownership rules

- A healthy Hindsight endpoint is reused and treated as user-owned only when
  `FRANKENSTEIN_HINDSIGHT_URL` explicitly configures that endpoint. The default
  `127.0.0.1:8890` endpoint is reserved for the Frankenstein-managed process;
  an arbitrary listener on that port is never adopted.
- Frankenstein stops only the Hindsight child process it launched.
- Frankenstein stops only the OpenWiki bridge child process it launched.
- Existing PostgreSQL ownership and safe startup rules remain unchanged.
- No provider package is installed automatically during ordinary task startup.
- Provider absence is visible in diagnostics; required context must not be
  silently fabricated or treated as successfully retrieved.
