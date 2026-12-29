# Local context provider acceptance

Use this read-only smoke test after Hindsight and OpenWiki have been installed
and configured. Run it from the Frankenstein repository root:

    .\\.venv\\Scripts\\python.exe scripts\\accept_context_providers.py

The script starts the Context Engine's optional providers for this process,
builds a context request against the registered `frankenstein` checkout, and
reports the records actually admitted from both providers. It does not write
to Hindsight, modify the OpenWiki wiki, start a worker, or change routing.
Only processes started by the application are closed at exit.

The Hindsight request uses the deterministic `project-frankenstein` bank
(unless `FRANKENSTEIN_HINDSIGHT_PROJECT_BANKS` explicitly overrides it) and
the project's read-only `memory:read` authorization scope. OpenWiki retrieval
is bound to the verified registered checkout. A provider that starts but
returns no records is reported as empty; startup readiness alone is not
acceptance.

To inspect short excerpts locally, add `--show-content`. Do not share those
excerpts if they contain private project or personal information.

Hindsight recall may take longer on a slow local model. The script makes one
bounded retrieval request per provider; it does not perform memory retention,
wiki generation, or benchmark workloads. A successful exit requires at least
one admitted record from each provider and both required-source checks to pass.
