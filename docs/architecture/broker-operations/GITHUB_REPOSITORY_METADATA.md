# Broker Operation: GitHub Repository Metadata

**Status:** Internal trusted handler implemented; Windows local tests pending; not exposed to harnesses  
**Operation ID:** `github.repository.read_metadata.v1`  
**Effect:** Read-only  
**Credential:** One trusted project-configured GitHub token reference  
**Endpoint:** Fixed GitHub REST API repository endpoint

## 1. Why this operation

Private repository metadata is a real input to Frankenstein's GitHub-backed development workflow. This operation is a deliberately small first broker proof: it authenticates to one fixed API, performs one GET, and returns a small allowlisted metadata object. It does not create, update, merge, or delete GitHub resources.

It is not a general GitHub integration and does not provide arbitrary API access.

## 2. Trusted registration

The operation registration is deployment/application-owned and immutable while the broker is running. `BrokerOperationRegistry` snapshots explicit registrations at construction; the trusted dispatcher resolves only exact operation IDs. The GitHub handler is not installed globally or by default: trusted application composition must bind the configured handler to this ID. It binds:
- One project ID.
- One repository owner and repository name.
- One logical credential reference ID.
- One operation ID/version.
- One fixed endpoint template: `https://api.github.com/repos/{owner}/{repo}`.

The owner, repository, project, and credential reference are not model arguments. They are loaded from trusted project/deployment configuration and validated before registration. A project cannot override the binding through task text or operation arguments.

The first implementation supports a single configured binding per registration. Multiple repositories require distinct trusted registrations or a separately reviewed trusted mapping.

## 3. Model-visible request and result

Request arguments are exactly an empty object. Unknown fields are rejected. The model selects only the registered operation ID; it cannot supply a repository, credential ID, URL, HTTP method, headers, query parameters, or request body.

The result is exactly:
- `repository_id`: positive integer.
- `full_name`: bounded string matching the trusted owner/repository binding.
- `private`: boolean.
- `default_branch`: bounded non-empty string.
- `archived`: boolean.
- `visibility`: one of `public`, `private`, or `internal`.

No raw response body, links, owner profile, permissions, token scopes, or authentication data are returned. Unknown or missing response fields may exist in GitHub's upstream payload, but only the explicit allowlist is copied into the result.

## 4. Authorization and credential resolution

The trusted orchestrator supplies execution identity: requester ID/kind, execution ID, role, harness, project ID, and task ID. The broker constructs the credential authorization request itself, setting:
- `credential_id` from the trusted registration.
- `operation` to `github.repository.read_metadata.v1`.
- Remaining identity fields from the authenticated orchestration context.

The existing four-layer credential authorizer must explicitly permit user, project, task, and harness policy. Missing policy layers deny access. Resolution uses only the trusted project's permitted credential scopes and the existing resolver's expiry/lifecycle checks. No general harness credential lease is created.

A missing project binding, mismatched project identity, invalid credential reference, expired/revoked credential, or authorization denial blocks the request before network access.

## 5. HTTP restrictions

- HTTPS only; fixed host `api.github.com`; fixed path derived only from validated trusted registration values.
- Fixed `GET` method; no redirects.
- Fixed GitHub API version and media-type headers.
- Bearer token is attached only inside trusted handler code and is never logged, audited, returned, or passed to the harness.
- Bounded connection/read timeout and maximum response size (64 KiB).
- Require HTTP 200 and JSON content type.
- Strict UTF-8 and JSON parsing with duplicate-key rejection.
- No retries in the first implementation; a timeout or ambiguous result is a safe failure.
- No caller-controlled URL, host, port, path, query, header, method, or body.

## 6. Output and audit

The handler validates the upstream object, copies only the declared output fields, and applies the execution's secret-protection check before returning. A secret match, malformed result, oversized response, unexpected status, redirect, timeout, or audit failure fails closed. Error messages are stable categories and never include upstream response bodies, exception text, headers, or the credential.

Audit records use the existing append-only credential audit storage and record the operation ID as a safe reason code, plus credential reference identity, project owner, requester, execution, harness, outcome, and timestamp. Raw arguments and response bodies are not persisted. The audit schema may need a dedicated broker-operation event type before implementation; do not overload unrelated lifecycle event semantics.

## 7. Required tests

- Trusted registration rejects malformed owner/repository/project/credential identifiers and mutable/untrusted bindings.
- Empty argument object accepted; every additional field rejected.
- Model-supplied repository, credential, URL, method, headers, and body cannot influence the request.
- Every missing/denied/throwing authorization layer blocks provider resolution and network access.
- Project mismatch, scope mismatch, expiry, revocation, and missing credential block network access.
- Verify the exact HTTPS host/path, GET method, fixed headers, bearer token placement, and redirect rejection.
- Verify response size, timeout, status, content type, UTF-8, duplicate JSON keys, field types, repository identity, and allowlisted output.
- Inject secret values into unexpected response fields and allowed output fields; no secret may reach results, errors, logs, audit, or persisted output.
- Inject audit failures before and after the request; no success result may be returned without the required audit barrier.
- Verify the operation is not registered as a harness tool and cannot be called directly by model-controlled process code.

## 8. Enablement boundary

Selecting and implementing this operation does not authorize exposing it to Codex, Hermes, or Oh My Pi. It remains an internal trusted handler until the orchestrator-side mediation, authenticated IPC, and process-identity controls in the broker architecture are implemented and verified on Windows. If a harness can directly reach the broker endpoint, this operation must remain disabled.


## 9. Current implementation boundary

The internal handler is implemented in `core/credentials/broker_github.py`.
It composes the existing four-layer credential authorizer/resolver, a
short-lived execution lease, project-scoped append-only audit storage, a
fixed HTTPS GET, strict bounded JSON parsing, repository identity validation,
an allowlisted result, and secret-result rejection.

The handler requires a resolver configured with a lease registry and a
project audit store matching the registration. It is not registered in any
harness adapter, tool catalog, or model-callable interface. Its trusted
execution context must be constructed by orchestration code; callers must
not map model-provided identity fields into it.

The operation currently uses the existing project-scoped credential
reference and resolver lifecycle checks. It does not establish the separate
trusted IPC/process-identity boundary. Do not expose it to Codex, Hermes, or
Oh My Pi until that boundary is implemented and verified.
