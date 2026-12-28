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

The `set` command prompts twice using masked input. Re-running it replaces
the existing value. `status` reports only whether a value is present;
`revoke` deletes it. On Windows the provider uses Windows Credential
Manager. macOS and Linux use their explicitly selected native keychain or
Secret Service backends; there is no plaintext fallback.

The Frankenstein-managed Hindsight child process receives this credential
through a private child-only environment overlay. It is configured to use the
local OpenAI-compatible endpoint `http://127.0.0.1:49994/v1` and model
`unsloth/Qwen4-35B-A3B-GGUF`. The parent process environment, task records,
configuration files, command lines, and logs do not receive the key. An
explicitly reused external Hindsight endpoint does not receive the credential.

Hermes and Oh My Pi remain disabled for automatic key delivery. Their
supervised process adapters reject prepared credentials because model-facing
agents can inspect their own environments. The approved design is an
execution-scoped inference gateway that keeps the upstream key inside the
trusted supervisor and gives each harness only an authenticated, per-execution
local IPC endpoint; no upstream key or reusable proxy token is exposed.

The bounded streaming protocol and Windows named-pipe transport primitives
are implemented, including AppContainer/user/Job Object peer checks. They are
not yet wired into supervisor lifecycle or Hermes/OMP configuration, and
automatic delivery remains disabled. See
[Execution-scoped local inference gateway](../architecture/EXECUTION_SCOPED_INFERENCE_GATEWAY.md)
for the security contract and remaining implementation gates. Do not copy the
key into global environment variables, harness configuration files, task
descriptions, or logs.
