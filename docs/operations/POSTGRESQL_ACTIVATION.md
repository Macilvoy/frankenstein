# PostgreSQL application activation

Frankenstein starts its persistent PostgreSQL service as part of CLI application
activation whenever the configured application has PostgreSQL orchestration.
This happens before the command proceeds to database-backed task operations.

## Activation contract

1. The application checks the PostgreSQL service through the managed-service
   adapter.
2. A healthy Frankenstein-managed cluster is reused; activation does not start
   a second process.
3. A stopped, initialized Frankenstein-managed cluster is started with
   `pg_ctl` and the process manager waits for PostgreSQL readiness.
4. The application performs a separate health/readiness check. Commands do not
   proceed with database-backed orchestration unless PostgreSQL is healthy.
5. If a PID file remains after an unclean shutdown, startup verifies that its
   PID is definitively absent, that the file identifies this exact managed data
   directory and configured port, and that the PostgreSQL port is free. Only
   then does it remove the stale file and proceed with normal `pg_ctl` startup.
   A live PID, occupied port, mismatched/malformed file, or ambiguous process
   state is left untouched and activation fails closed. Frankenstein never
   kills a process or launches a competing instance.

PostgreSQL is not started when database orchestration is not configured.
Database installation, cluster initialization, credential configuration,
connections, and migrations remain separate operations; activation only starts
an existing initialized managed cluster.

## Ownership boundary

Automatic start/stop is restricted to the Frankenstein-managed PostgreSQL
runtime and data directory. For registered Windows services, ownership is
derived from the executable portion of the service's `ImagePath` (which may
include quoted paths and trailing arguments) and checked as a path-component
boundary beneath the managed runtime. A similarly prefixed sibling directory
does not count as managed. A healthy user-owned PostgreSQL service may be
observed/reused where supported, but Frankenstein will not start or modify a
stopped user-owned service. This avoids taking lifecycle ownership of an
unrelated database installation.

## Operator verification

On the target Windows machine, verify:

- `frank doctor` and `frank services list` report the managed PostgreSQL
  process as ready after activation.
- With the managed cluster stopped cleanly, the next database-backed
  `frank` command starts it and waits for readiness.
- With PostgreSQL already healthy, another `frank` command reuses it without
  creating another postmaster process.
- With a verified stale `postmaster.pid` (dead PID, matching managed data
  directory/port, free port), activation removes only that stale file and starts
  PostgreSQL. If any check is ambiguous, it leaves the file untouched.

Hosted unit tests cover activation policy and service-manager behavior. The
last three machine-level checks require the user's Windows PostgreSQL runtime
and are not represented as hosted-CI evidence.
