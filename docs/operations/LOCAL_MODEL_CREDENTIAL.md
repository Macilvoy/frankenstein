# Local model credential operations

The local-model API key is stored in the operating system's native credential
store, under the logical identifier `local-model-api-key`. The secret is
never written to Frankenstein configuration files and is never accepted as a
command-line argument.

Use the credential utility from the repository virtual environment:

```powershell
.\\.venv\\Scripts\\frankenstein-credentials.exe local-model set
.\\.venv\\Scripts\\frankenstein-credentials.exe local-model status
.\\.venv\\Scripts\\frankenstein-credentials.exe local-model revoke
```

The `set` command prompts twice using masked input. Re-running it replaces
the existing value. `status` reports only whether a value is present;
`revoke` deletes it. On Windows the provider uses Windows Credential
Manager. macOS and Linux use their explicitly selected native keychain or
Secret Service backends; there is no plaintext fallback.

This is the storage-management foundation only. It does not yet wire the
credential into Hindsight, Hermes, or Oh My Pi. Consumers must be integrated
through explicit, service-scoped delivery before the stored value is used.
Do not copy the key into environment variables globally, configuration files,
task descriptions, or logs.
