# Local model credential operations

The local-model API key is stored in the operating system's native credential
store, under the logical identifier `local-model-api-key`. The secret is
never written to Frankenstein configuration files and is never accepted as a
command-line argument.

Use the credential utility from the repository virtual environment:

```powershell
.\\.venv\\Scripts\\frank.exe credentials local-model set
.\\.venv\\Scripts\\frankenstein-credentials.exe local-model status
.\\.venv\\Scripts\\frankenstein-credentials.exe local-model revoke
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

Hermes and Oh My Pi remain disabled for automatic key injection until their
native process and model-isolation contracts are verified. Their existing
provider configuration remains unchanged. Do not copy the key into global
environment variables, configuration files, task descriptions, or logs.
