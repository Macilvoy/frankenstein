# Windows detached supervisor adapter integration

This document describes the Windows-only detached supervisor boundary. The harness agent loops remain native; Frankenstein owns task/attempt state, routing, permissions, and durable result reconciliation.

## Current adapter integration boundary

Hermes and Oh My Pi now accept an explicit opt-in detached launch provider and per-execution persistence factory. When both are configured, their existing native command builders produce the child command and the process-local adapter path is bypassed in favor of the detached supervisor bridge for start, poll, and cancel. OMP still prepares and preserves its native UUID session ID; Hermes still uses stream-json and its native resume argument, and extracts the resulting native session ID from terminal output for the worker's session-affinity record. With neither provider configured, both adapters retain their existing process-local execution path unchanged.

The launch provider must return a DetachedSupervisorLaunch only after the restricted-handle bootstrap request, nonce/PID-verified readiness, and one-time capability transfer have completed. The persistence factory must atomically commit redacted output bytes and their through-sequence and return exactly True. Prepared credential deliveries are rejected by the bridge until an explicit deployment-owned credential/redaction transfer provider is implemented. The bridge does not advertise restart recovery, and this opt-in adapter wiring does not by itself establish durable task/attempt result commit ordering or production acceptance.

## Security and lifecycle invariants

- The supervisor is created with an explicit inherited-handle allow-list and receives bootstrap data only over the one-shot pipe.
- The worker obtains the execution-scoped IPC capability only from nonce- and PID-verified readiness.
- Output is persisted before sequence advancement and terminal acknowledgement.
- The native supervisor process handle remains retained until terminal output acknowledgement; startup failures terminate and close an uncommitted launch.
- No automatic approval or bypass flags are added to Hermes or OMP commands.
- Windows-specific launch and ACL behavior stays isolated from harness orchestration and adapter command construction.


## Native harness adapter opt-in

HermesAdapter and OmpAdapter accept `detached_launch` and `detached_persistence_factory` together, with an optional `detached_reconnect_provider` for authenticated restart recovery. Supplying only one is rejected. With neither configured, both adapters retain their existing process-local execution path. With both configured, command construction remains harness-native while start, polling, cancellation, output persistence, and terminal acknowledgement are delegated to `DetachedSupervisorAdapterBridge`.

The bridge continues to require an authenticated `DetachedSupervisorLaunch`; it does not accept supervisor capabilities from task metadata. Persisted recovery identity consists of the supervisor root, endpoint, and process ID. OMP recovery additionally requires its native session ID. Recovery capability claims are advertised only when an explicit authenticated reconnect provider is configured; a launch-only configuration does not imply restart reattachment. When reconnect is enabled, the launch must carry a trusted supervision-root identity from the installer-owned native launch object.
