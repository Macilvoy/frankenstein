# Local model credential operations

The local-model API key is stored in the operating system's native credential
store, under the logical identifier `local-model-api-key`. The secret is
never written to Frankenstein configuration files and is never accepted as a
command-line argument.

Use the credential utility from the repository virtual environment:

```powershell
.\.venv\Scripts\frank.exe credentials local-model set
.\.venv\Scripts\frank.exe credentials local-model status
.\.venv\Scripts\frank.exe credentials local-model revoke
```

The `set` command prompts twice using masked input. Re-running it rotates the
credential through the lifecycle manager and invalidates prior execution
leases. `status` reports whether the provider value and lifecycle state are
active without displaying the value. `revoke` marks the lifecycle record
revoked, invalidates leases, and deletes the provider entry. Lifecycle state
and append-only audit events are stored under
`%LOCALAPPDATA%\\Frankenstein\\credentials\\lifecycle` and
`%LOCALAPPDATA%\\Frankenstein\\credentials\\audit` on Windows. On macOS
and Linux the provider uses their explicitly selected native keychain or
Secret Service backends; there is no plaintext fallback.

The Frankenstein-managed Hindsight child process receives this credential
through a private child-only environment overlay. It uses the local OpenAI-compatible endpoint at
`http://127.0.0.1:8888/v1`. Frankenstein detects the model currently served
by that endpoint instead of pinning a model ID in this document. The parent process environment, task records,
configuration files, command lines, and logs do not receive the key. An
explicitly reused external Hindsight endpoint does not receive the credential.

Hermes and Oh My Pi use the execution-scoped inference gateway rather
than receiving the upstream key. Their wrapper exposes only a fresh,
execution-scoped local capability; the trusted supervisor retains the stored
credential and adds it to requests sent to the fixed loopback endpoint.

The bounded streaming protocol, authenticated Windows named-pipe transport,
AppContainer-local HTTP bridge, supervisor lifecycle integration, and private
Hermes/OMP configuration overlays are implemented behind the explicit
`enable_local_model_inference` option, which remains disabled by default.
The gateway resolves the key through all four credential policy layers into
an execution-bound lease, permits only `/v1/chat/completions` and
`/v1/models`, streams responses, and does not log prompts or credentials.

The installed Hermes/OMP worker composition does not yet configure the
handler factory, and the harness-side HTTP-to-pipe adapter and private
configuration overlays are not implemented. Native AppContainer loopback and
streaming acceptance tests are opt-in and still require target-Windows
execution. Automatic delivery remains disabled.

Hindsight currently receives the key in its child environment at process
startup. Rotating or revoking the stored value affects future starts, but does
not erase a key already present in a running Hindsight process; stop that
service to discard its launch-time copy. Managed Hindsight re-discovers the
active local model before each recall and restarts its own child when the model
changes. Hermes/OMP requests re-discover the active model before each
completion, so a model swap takes effect on the next request.
See
[Execution-scoped local inference gateway](../architecture/EXECUTION_SCOPED_INFERENCE_GATEWAY.md)
for the security contract and remaining implementation gates. Do not copy the
key into global environment variables, harness configuration files, task
descriptions, or logs.


### AppContainer inference bridge status (2026-12-28)

The HTTP-to-pipe bridge and AppContainer harness wrapper are implemented but
are not enabled by the installed Hermes/OMP worker. The wrapper is designed
to run inside the same AppContainer and Job Object as the harness: it connects
to the supervisor's authenticated inference named pipe and serves the
OpenAI-compatible HTTP endpoint on AppContainer-local loopback for the
harness sibling process. The wrapper's local API key is a fresh
execution-scoped capability, not the stored Unsloth API key. The upstream key
remains only in the supervisor gateway.

Do not run the bridge in the full-trust supervisor and expect an AppContainer
harness to reach it over loopback. Do not add a machine-wide loopback
exemption. The target-Windows acceptance test
`test_native_appcontainer_harness_wrapper_hosts_http_bridge_for_sibling`
remains a required native gate. Private Hermes/OMP configuration overlays are
implemented; actual installed-harness protocol and real inference verification
remain target-machine gates.


The installed Windows worker now has an explicit
`enable_local_model_inference` composition option. It is **false by default**.
When enabled, the supervisor creates the credential-leased gateway, starts
the authenticated inference pipe, and launches Hermes/OMP through the
AppContainer-local wrapper. The wrapper creates a persistent task-scoped profile under the task AppContainer profile's private LocalState directory at
`Frankenstein/harness-state/<harness>/<task-hash>` containing a minimal
`HERMES_HOME/config.yaml` or `PI_CODING_AGENT_DIR/models.yml` pointing to
the local bridge. The same profile is reused across attempts for that task,
so native session IDs remain valid; different tasks use separate persistent AppContainer package profiles. It does not copy the user's global profile or
any cloud credentials. Profile state remains in the task AppContainer LocalState; an explicit
profile deletion helper exists, but automatic profile pruning is not yet
wired into task completion.

For inference-enabled launches, the supervisor also grants the package SID a
temporary, execution-scoped read/execute ACL lease for the wrapper Python
runtime and selected harness runtime. Hermes receives traversal-only access
through its installation parents, read access to its Python entry-point file,
and read/execute access to its embedded runtime; its global config/data is not
made readable. OMP receives read/execute access only to its installation
directory. All grants are revoked after the process Job Object closes; a
revocation failure is treated as a teardown failure, not silently ignored.

Do not enable this option until the native acceptance command below passes on
the target Windows machine and real Hermes/OMP inference has been verified.


### Real Hermes/OMP acceptance

After syncing the branch and confirming the Unsloth endpoint is running on
`127.0.0.1:8888`, run this from the repository root:

```powershell
.\.venv\Scripts\python.exe scripts\accept_m39_local_inference_windows.py --harness all
```

The runner resolves the existing `local-model-api-key` from Windows
Credential Manager; it never prompts for or prints the key. It launches the
installed Hermes and OMP binaries inside task-scoped AppContainer profiles with per-execution Job Objects, routes
their actual requests through the named-pipe gateway, and verifies a minimal
`PONG` response. It reuses the same project/task-scoped harness profile
between acceptance runs and suppresses all prompt, completion, and raw
process output.
Use `--harness hermes` or `--harness omp` to isolate a failing harness, or
pass `--hermes-executable` / `--omp-executable` if the executable is not on
`PATH`.

This is the final target-machine compatibility gate. Do not enable
`enable_local_model_inference` in the installed worker composition until
both harnesses pass.


### Automatic model detection

Frankenstein reads the authenticated `GET /v1/models` catalog from the local
endpoint using the existing OS credential. The detected model ID is supplied
to Hindsight and to the private Hermes/OMP config overlays; advertised context
and output limits are applied when available. The gateway refreshes discovery
before every completion and rewrites the request's model field, so changing
the loaded model in Unsloth does not require editing Frankenstein config or
restarting an active Hermes/OMP task.

`frank credentials local-model status` now reports the detected model while
keeping the API key hidden. If the endpoint reports several models without
identifying one as active, set `FRANKENSTEIN_LOCAL_MODEL_ID` to one of the
advertised IDs; invalid or unavailable selections fail closed.
