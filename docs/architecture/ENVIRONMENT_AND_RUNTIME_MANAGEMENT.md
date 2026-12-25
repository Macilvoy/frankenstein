# Environment and Runtime Management

**Status:** Foundational implementation exists; full lifecycle diagnostics, headless application-service operations, and end-to-end verification remain outstanding
**Scope:** Cross-phase platform capability

## 1. Purpose

Environment and Runtime Management allows Frankenstein to prepare and maintain the software environment required for its operation.

Users should not need to manually discover, install, configure, start, or troubleshoot routine dependencies and supporting services.

The subsystem must maximize automation while protecting existing installations, user-owned configuration, system stability, and data.

It is a platform capability, not a prerequisite for using the dashboard. It must operate independently of both user interfaces.

## 2. Design principles

1. **Automatic by default:** Detect missing requirements and prepare them when authorized by policy.
2. **Local-first:** Prefer compatible local software and local execution.
3. **Reuse before installation:** Discover and reuse compatible existing installations.
4. **Non-destructive:** Never silently overwrite user-owned configuration or data.
5. **Compatibility-aware:** Check versions, platforms, capabilities, and dependencies before activation.
6. **On-demand services:** Start only services required by the active operation.
7. **Headless operation:** All essential environment operations must work through the CLI and application services without a browser.
8. **Observable lifecycle:** Installation, startup, readiness, failure, recovery, and shutdown must be inspectable.
9. **Bounded recovery:** Retries and recovery actions must have limits and report unresolved failures.
10. **Explicit authorization:** Consequential system changes must respect security policy and approval requirements.

## 3. Responsibilities

The Environment Manager owns:

- Environment and dependency discovery.
- Compatibility and version checks.
- Installation planning and execution.
- Runtime isolation and environment configuration.
- Service registration and lifecycle management.
- Readiness and health verification.
- Dependency ownership and update tracking.
- Bounded recovery and failure reporting.
- Environment diagnostics and status reporting.

It does not own:

- Task planning or orchestration.
- Model selection or harness execution.
- Application business logic belonging to managed services.
- Project-specific dependency declarations.
- Credential policy or secret storage.
- The user interface.

These responsibilities remain with their respective subsystems.

## 4. Dependency management

### 4.1 Discovery

The manager should discover:

- Installed applications and executable locations.
- Runtime and package-manager versions.
- Existing virtual environments.
- Available local model servers and harnesses.
- Required service endpoints.
- Relevant configuration and capability information.
- Whether an installation is managed by Frankenstein or externally owned.

Discovery must be bounded and must not execute arbitrary discovered programs without an explicit verification policy.

### 4.2 Compatibility

A dependency requirement must define, where applicable:

- Dependency identifier.
- Supported version range.
- Required capabilities.
- Platform constraints.
- Installation alternatives.
- Runtime requirements.
- Verification procedure.
- Ownership and update policy.

Version compatibility alone is insufficient when a required capability is unavailable.

### 4.3 Installation

Installation should follow this order:

1. Reuse a compatible existing installation.
2. Reuse an existing isolated environment when safe.
3. Create an isolated environment for Frankenstein-managed dependencies.
4. Install a compatible version using an approved source.
5. Verify the resulting installation.
6. Record ownership, version, location, and installation metadata.

The manager must not silently upgrade incompatible user-owned software. It should explain the conflict and present a safe resolution.

Installation sources and package integrity must be verified according to security policy.

### 4.4 Isolation

Managed dependencies should use isolated environments when practical.

Isolation must prevent accidental dependency conflicts between Frankenstein and unrelated projects. It must not imply that all external applications or services can be sandboxed.

The manager must preserve project-specific runtime boundaries and must not silently change project dependency configurations.

## 5. Service lifecycle

### 5.1 Service registration

A managed service definition should describe:

- Stable service identifier.
- Executable or launch method.
- Required dependencies.
- Configuration references.
- Startup conditions.
- Readiness checks.
- Health checks.
- Shutdown behavior.
- Restart and recovery policy.
- Ownership.
- Security requirements.

### 5.2 Startup

Services should start on demand when required by an active task or requested operation.

Startup sequence:

1. Resolve the service definition.
2. Check dependency availability and compatibility.
3. Resolve authorized configuration and credentials.
4. Check whether a compatible instance is already running.
5. Start the service when necessary.
6. Perform readiness checks.
7. Report the verified service state.

A successful process launch does not establish service readiness.

### 5.3 Health and recovery

The manager should distinguish:

- Not installed.
- Installed.
- Stopped.
- Starting.
- Ready.
- Degraded.
- Unhealthy.
- Failed.
- Stopping.

Recovery may include bounded retries, process restart, dependency revalidation, and diagnostic collection.

It must not enter infinite restart loops or repeatedly perform destructive recovery actions.

### 5.4 Shutdown

Shutdown must respect service ownership and active consumers.

Frankenstein must not terminate a user-owned service merely because a task or interface has closed.

Managed services may be stopped when no longer needed, subject to configured persistence and lifecycle policies.

## 6. Ownership and updates

Every discovered or managed dependency should have an ownership classification:

- User-owned.
- System-managed.
- Frankenstein-managed.
- Unknown.

Unknown ownership must be treated conservatively.

Updates must be explicit policy-controlled operations. The manager should support compatibility checks, staged updates, verification, and rollback where technically possible.

It must not assume that every dependency can be safely rolled back.

## 7. Configuration and credentials

Secrets must never be embedded in ordinary service definitions, logs, command output, or diagnostic reports.

Configuration should reference the credential-management subsystem rather than duplicate secret storage.

Service configuration must be scoped to its intended project, environment, or application.

Environment operations must respect authorization scopes and approval requirements.

## 8. CLI and Control API

All essential Environment Manager capabilities must be available without the dashboard.

The CLI and Control API should expose operations for:

- Environment inspection.
- Dependency status and compatibility.
- Installation planning and execution.
- Service listing and status.
- Service startup and shutdown.
- Health and readiness checks.
- Diagnostics.
- Update inspection and execution.
- Recovery and failure reporting.

Exact command names and API serialization contracts belong to the implementation design.

## 9. Observability

Record structured lifecycle events for:

- Discovery.
- Compatibility decisions.
- Installation attempts and results.
- Service startup and shutdown.
- Readiness and health transitions.
- Recovery actions.
- Update operations.
- Authorization and approval outcomes.

Logs must be bounded, redact secrets, and preserve enough diagnostic information to explain failures.

Useful metrics include startup duration, readiness duration, installation duration, restart count, failure rate, resource consumption, and time spent preparing environments.

## 10. Failure handling

Failures must be explicit and actionable.

The manager must:

- Identify the affected dependency or service.
- Preserve the original failure information.
- Distinguish missing dependencies from incompatible or unhealthy ones.
- Avoid silently substituting incompatible versions.
- Apply bounded recovery policies.
- Report when manual intervention or approval is required.
- Avoid leaving partially installed or untracked environments where cleanup is safe.

Failure to prepare an optional integration must not prevent unrelated Frankenstein functionality from operating.

Failure of a required dependency must prevent dependent operations from proceeding as if they were healthy.

## 11. Security and privacy

Environment operations can execute programs, modify files, install packages, start network services, and access credentials.

Therefore:

- Installation sources must be trusted and verifiable.
- Executable paths and arguments must be validated.
- Privileged operations require explicit authorization.
- Network services should bind to loopback by default unless remote access is explicitly configured.
- Service credentials must follow the credential-management architecture.
- Diagnostic collection must avoid exposing secrets and unrelated user data.
- User-owned installations and configurations must be protected.
- Destructive cleanup requires ownership verification and authorization.

## 12. Implementation sequence

1. Define dependency and service contracts.
2. Implement environment discovery and ownership classification.
3. Implement compatibility evaluation.
4. Implement isolated installation and verification.
5. Implement service registration and lifecycle management.
6. Add readiness and health checks.
7. Add bounded recovery and diagnostics.
8. Expose operations through application services and the Control API.
9. Integrate standalone CLI operations.
10. Integrate selected services incrementally.
11. Add lifecycle metrics, security enforcement, and operational documentation.

## 13. Initial managed-service integration

Hindsight is an initial integration candidate.

Its integration must:

- Discover an existing compatible installation.
- Reuse the existing service when authorized.
- Verify readiness before use.
- Preserve explicit memory-bank and project isolation.
- Avoid creating banks or writing memories without an established write policy.
- Report service and integration failures independently.

Hindsight must not be treated as a mandatory dependency for basic Frankenstein operation.

## 14. Acceptance criteria

- Frankenstein can inspect its environment without manual dependency preparation.
- Compatible existing installations can be discovered and reused.
- Missing dependencies can be installed through controlled procedures.
- User-owned software and configuration are protected.
- Managed services can be started, checked, and stopped through headless operations.
- Readiness is verified independently of process launch.
- Recovery is bounded and observable.
- Credentials and sensitive configuration remain protected.
- Optional integration failures do not unnecessarily disable unrelated capabilities.
- Dependency and service ownership is inspectable.
- The subsystem operates independently of the dashboard.


## 15. Aggregated service diagnostics

ServiceManager.diagnose_services() performs a health check for each registered
service and returns a deterministic result for every entry. A missing platform
adapter is reported as unknown; an adapter exception is isolated to that
service and reported as failed using only the exception type, not arbitrary
exception text that may contain paths or configuration data. The CLI doctor
consumes this aggregate so one unavailable optional adapter does not prevent
diagnostics for other services. Unknown or failed service health produces a
non-zero doctor result.


## 16. Read-only environment snapshot and application boundary

EnvironmentManager.diagnose_environment() returns a typed immutable snapshot
of registered dependency inspections, integration statuses, service health,
and manager closure state. Inspection failures are isolated per dependency or
integration and sanitized to exception types. The operation performs no
installation, activation, restart, or cleanup.

ApplicationRuntime exposes headless operations for environment inspection,
service listing/inspection, startup, and shutdown. Startup and shutdown return
the adapter operation result alongside a separately observed service state;
a successful process-level operation is not treated as proof of readiness or
shutdown. The CLI and future Control API should use this application boundary
rather than duplicate lifecycle rules.


## 17. Standalone environment CLI

The headless CLI exposes `frank environment inspect`, `frank environment plan`,
and `frank environment install`. Inspection is read-only and uses the shared
ApplicationRuntime snapshot when available. Planning is a dry run. Installation
is an explicit operator action, supports a local wheelhouse and offline mode,
and returns a non-zero exit code if any selected integration fails. Installation
never changes integration activation policy.


## 18. Application-service ownership of CLI operations

Environment inspection, service listing/inspection/diagnostics, service
startup/shutdown, installation planning, and explicit integration installation
are exposed through ApplicationRuntime. The CLI delegates to these methods
when running with a composed application. Direct EnvironmentManager fallback
is retained only for narrow command-dispatch tests and non-composed utility
contexts; it is not a second lifecycle implementation.

Runtime adapter exceptions are sanitized to exception types during environment
diagnostics so arbitrary exception text cannot disclose local paths or
configuration details.


## 19. Bounded non-destructive startup recovery

ServiceManager.recover() supports an explicit, bounded retry of transient
startup failures (one to three attempts). It retries only when the adapter
returns an explicit unsuccessful operation and inspection confirms the service
remains in a startable state. Adapter exceptions and failed readiness checks
stop recovery immediately. Recovery never kills, stops, or implicitly restarts
a running process, and user-owned services are never recovered automatically.
The operation is exposed as `frank services recover ID --attempts N`.
