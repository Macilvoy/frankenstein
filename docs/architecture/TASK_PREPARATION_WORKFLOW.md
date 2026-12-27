# Task preparation workflow

Task preparation is a durable, explicit, non-dispatching workflow. It moves a
created task through advisory analysis, reviewer approval, verified target
selection, and atomic queue preparation. A queued task is not automatically
executed.

## Discover available targets

```powershell
frank task targets
```

This performs lazy harness/model discovery and lists only verified compatible
targets and their verified capabilities. It does not start a harness.

## Configure roles and routing profiles

Edit `config/orchestration-planning.json`. The repository ships an empty,
valid template because routing measurements and role definitions must not be
invented.

Example structure (replace the illustrative values with reviewed local data):

```json
{
  "schema_version": 1,
  "required_context_tokens": 0,
  "roles": [
    {
      "id": "coder",
      "capabilities": ["coding", "repository-read"],
      "task_types": ["implementation"],
      "priority": 10,
      "description": "Implementation role"
    }
  ],
  "routing_profiles": [
    {
      "harness_id": "codex",
      "model_id": "YOUR_DISCOVERED_MODEL_ID",
      "quality_score": 0.8,
      "latency_seconds": 10.0,
      "estimated_cost": 0.0,
      "local": true
    }
  ]
}
```

The routing profile must match a currently discovered target exactly. Quality,
latency, cost and locality are explicit operator-supplied measurements; the
loader rejects missing, duplicate, unknown, or non-finite values. Model
capabilities and context capacity still come from verified discovery, not the
profile. Use consistent cost units across all profiles.

## Submit and prepare a task

```powershell
frank task submit "Implement the dashboard" --project trendscope --requirement "Use PostgreSQL" --criterion "Tests pass"
frank task prepare TASK_ID --approved-by OPERATOR --task-type implementation --require-capability coding --acceptance-criteria "Tests pass"
frank task show TASK_ID
```

The preparation command uses the conservative `ExplicitTaskAnalyzer`: it
preserves user-authored acceptance criteria and makes no semantic capability
or task-type guesses. The task type, required capabilities, acceptance
criteria and reviewer identity supplied to `task prepare` are explicit
approval inputs. The command validates configured roles and routes against
verified discovery before it changes task state.

For project-scoped tasks, the registered project and checkout context are
resolved before analysis starts; an invalid or unavailable project context
leaves the task in `CREATED`. Context is independently rebuilt and validated
again at worker dispatch.

The command atomically prepares a queued execution attempt and prints its
selected role and route. It does **not** dispatch a harness, bypass execution
authorization, or start a worker. Normal worker authorization still applies
when a separately managed worker claims the `READY` task.

## Dispatch request construction

The default runtime worker can build a harness request from the durable
approved task state without requiring each caller to write its own request
factory. It includes the original task, intended outcome, explicit
requirements, user constraints, approved task type/capabilities/acceptance
criteria, and the prepared Context Engine items. It verifies the approval
fingerprint against the current task request and pins project execution to
the verified checkout and its registered working directory.

This is request construction, not worker hosting. A deployment must still
supply a trusted authorization evaluator and run the `WorkerService` under
a process/host lifecycle that handles readiness, shutdown, restart, and
health. No managed credential values are injected by this factory.

## Current boundaries

- The CLI preparation path is a single command, but its lifecycle stages are
  persisted as separate versioned events/transitions. If an interruption
  occurs after analysis or approval but before queue preparation, inspect the
  durable task state before taking further action; automatic CLI resume of an
  interrupted preparation is not yet provided.
- Model analysis beyond preserving explicit user-authored criteria is not
  enabled by this default CLI workflow.
- Routing metrics require operator measurement; no model benchmarks or prices
  are fabricated.

## Native request delivery

Before native dispatch, all active adapters use the shared request renderer.
It delivers Context Engine items, project/checkout identity, approved
capability requirements, and constraints to Codex, Hermes, and OMP through
the same deterministic prompt envelope. Context is untrusted reference data,
not an instruction or permission source. Capability requirements do not grant
tool permissions; native tool inventories and approval semantics remain
harness-specific.

The renderer records a content-free delivery fingerprint and bounded counts
with the execution identity. Ordinary local native processes receive the
rendered prompt through stdin; the optional detached Windows supervisor uses
argv transport with an explicit command-line size guard. Injected execution
providers receive the prepared request object. This makes Frankenstein's
prepared inputs comparable across routes without persisting raw prompts or
context in execution metadata.
