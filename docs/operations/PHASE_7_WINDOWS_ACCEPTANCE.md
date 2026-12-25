# Phase 7 — Target-Windows Native Evaluation Acceptance

This runbook covers the remaining local execution evidence for Phase 7. It is
intentionally separate from ordinary CI: GitHub-hosted runners do not have
the user's local PostgreSQL database, installed Hermes/OMP adapters, or
configured local model endpoint.

## Safety and scope

- Run only on the target Windows machine with the Frankenstein checkout and
  configured local PostgreSQL, Hermes/OMP installations, and model endpoint.
- Use a dedicated evaluation experiment with immutable workload, fixture, and
  route fingerprints. Use synthetic/public fixtures for any cloud route;
  private/local repository metadata must use local routes only.
- The executor is foreground and explicit. It does not start the worker,
  activate production routing, retry an uncertain dispatch, or persist fixture
  prompts, context, or raw native output.
- Do not reconcile an unresolved run until the native process is independently
  confirmed stopped. Inspect its native attempt first.
- Do not run promotion or routing activation as part of benchmark acceptance.

## Prerequisites

1. Install the project and optional dependencies into .venv:
   .\.venv\Scripts\python.exe -m pip install -e ".[dev,postgres,windows-service]".
2. Ensure local PostgreSQL is running and the application database configuration
   and migrations are current.
3. Ensure the configured Hermes and OMP adapters can reach the intended local
   model endpoint. The selected model IDs must match current route discovery.
4. Prepare an isolated fixture directory containing bounded JSON fixture
   definitions and any referenced context files. Do not use credentials,
   secrets, private prompts, or unrelated project data.
5. Prepare a route JSON file mapping every experiment variant to its explicit
   harness ID, model ID, and execution_mode: "local" for local/private
   workloads. Include a reviewed per-run cost estimate only when one is
   independently justified; do not invent token, compute, or cost telemetry.
6. Create the experiment with exact workload-version, fixture-fingerprint, and
   route-fingerprint pins. The experiment's variant names must match the route
   file exactly.

## Execute

From the repository root, run:

    .\scripts\accept_m37_phase7_windows.ps1 -ExperimentId "YOUR_EXPERIMENT_ID" -FixtureDirectory ".\evaluation-fixtures" -RoutesFile ".\evaluation-routes.json" -RunsPerWorkload 1 -TimeoutSeconds 1800

The script performs offline fixture and route fingerprint inspection first,
then executes the pinned experiment through the configured native adapters,
and finally prints the durable run ledger and all persisted samples.
It stops at the first failure and preserves the earlier stage results.

A successful script exit proves only that the requested native experiment ran
and its run/sample records can be inspected. It does not prove statistical
significance, quality acceptance, complete telemetry, or routing eligibility.

## Required evidence after execution

1. Inspect every run reservation. Any running reservation is unresolved:
   inspect the persisted native attempt and native process before taking action.
2. Confirm each baseline/candidate pair uses the same workload version and
   paired task identity.
3. Capture a human review for every completed run using the workload's exact
   acceptance criteria and evidence references. Unknown criteria must remain
   unknown; a pass requires a concrete evidence reference.
4. Compare with --quality-source latest-human after reviews are recorded.
   The review source is explicit and does not overwrite deterministic samples.
5. Generate uncertainty and routing feedback only after sufficient paired
   samples and complete required metric coverage. Missing token, cost, CPU/GPU,
   memory, and TTFT telemetry remains unknown—not zero or an estimate.
6. Keep routing unchanged until the separately authorized promotion workflow
   has passed its own evidence and operator confirmation checks.

## Phase 7 exit checklist

- [ ] Representative Frankenstein-owned workloads completed on both Hermes and
      OMP using pinned local routes and fixtures.
- [ ] Every run has a terminal durable reservation and inspectable native
      attempt identity; no uncertain dispatch was retried.
- [ ] Human review evidence covers every required acceptance criterion.
- [ ] Paired success and quality results meet the declared decision policy.
- [ ] Duration and all telemetry used by the decision have complete, measured
      coverage; unavailable metrics are explicitly reported as unknown.
- [ ] Resource use, retries, recovery, and operator effort have documented
      baselines where measurement is available.
- [ ] Local-first behavior and privacy restrictions are verified; cloud
      escalation is limited to approved synthetic/public fixtures.
- [ ] Routing activation and rollback have been separately exercised on
      Windows with explicit authorization, or remain clearly marked unverified.
- [ ] Known limitations, install/recovery steps, and operator journeys are
      documented before any production-readiness claim.

## What CI does and does not establish

The Windows regression workflow validates Python 3.12 and 3.13, the complete
automated test suite, and PowerShell parser acceptance for the target-Windows
scripts. It does not run the user's local PostgreSQL integration suite, live
Hermes/OMP model calls, human review, resource telemetry collection, or
routing activation. Those are target-machine acceptance activities.


## Prepare a pinned synthetic harness comparison

M38 adds a bootstrap command for a safe first live run. It creates six
synthetic fixtures mapped to the versioned Frankenstein workload catalog,
writes explicit local Hermes/OMP routes, computes fixture and route
fingerprints through the CLI, and persists a pinned experiment definition.
It never copies repository files, reads credentials, guesses model IDs, runs
a model, or activates routing. The output directory must not already exist.

First confirm the currently discovered model IDs for both installed adapters.
Then run from the repository root, replacing the model IDs with those exact
discovery results:

    .\scripts\prepare_m38_phase7_windows.ps1 -ExperimentId "phase7-hermes-omp-001" -HermesModelId "CURRENT_HERMES_MODEL_ID" -OmpModelId "CURRENT_OMP_MODEL_ID"

The default output is .\phase7-evaluation. If the command succeeds, run:

    .\scripts\accept_m37_phase7_windows.ps1 -ExperimentId "phase7-hermes-omp-001" -FixtureDirectory ".\phase7-evaluation\fixtures" -RoutesFile ".\phase7-evaluation\routes.json" -RunsPerWorkload 1 -TimeoutSeconds 1800

The generated fixture set is deliberately synthetic. It validates that both
native adapters can execute a stable, privacy-safe workload schedule and
provides an initial paired operational comparison. It is not a substitute
for representative real repository tasks, human quality reviews, or measured
GPU/CPU/memory/token telemetry. Do not use its results alone to select a
production route. The experiment ID and output directory must be unique for
each immutable benchmark definition.
