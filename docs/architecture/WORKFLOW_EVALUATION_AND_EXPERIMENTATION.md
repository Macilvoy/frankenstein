# Workflow Evaluation and Experimentation

- **Status:** Workload/metric contracts, bounded runner, PostgreSQL persistence, durable run lifecycle, evidence-backed quality assessment, paired bootstrap uncertainty, decision records, paired uncertainty, executable local fixtures, native Hermes/OMP execution, evidence-gated routing feedback, and explicit promotion activation/rollback implemented; measured baselines and Windows acceptance remain outstanding
- **Phase:** 7 — Real-World Validation (architecture defined in Phase 1)
- **Related specifications:** `ARCHITECTURE.md`, `CONTEXT_ENGINE.md`, `ECOSYSTEM_AND_INTEGRATION_STRATEGY.md`, `ORCHESTRATION_ENGINE.md`, `MODEL_AND_HARNESS_ROUTING.md`

## 1. Purpose

This specification defines how Frankenstein evaluates workflows, models, harnesses, tools, integrations, context strategies, and system optimizations.

Its purpose is to ensure that architectural and operational decisions are supported by measurable evidence.

Frankenstein is an efficiency-first platform. It must continuously improve how much useful, validated work it produces relative to the resources consumed.

**Efficiency is the primary engineering objective. Simplification is the primary UX objective. Quality, correctness, reliability, and security are non-negotiable constraints.**

Evaluation must optimize complete task outcomes rather than isolated metrics such as token count, inference speed, or compression ratio.

## 2. Evaluation principles

1. **Outcome-first:** Measure successful task completion and result quality.
2. **Total efficiency:** Include all meaningful execution costs and overhead.
3. **Quality-preserving:** Reject optimizations that materially damage required output quality.
4. **Evidence-driven:** Distinguish measured results from estimates and assumptions.
5. **Reproducible:** Preserve enough information to repeat and compare experiments.
6. **Representative:** Evaluate across different task categories and complexity levels.
7. **Incremental:** Prefer small, controlled experiments over broad unmeasured changes.
8. **Privacy-aware:** Keep private project data and credentials protected.
9. **Non-disruptive:** Experiments must not compromise production work or project state.
10. **Recoverable:** Every experiment should have a defined failure and rollback strategy.
11. **Low overhead:** Evaluation itself must not consume disproportionate resources.
12. **Continuous:** Use execution outcomes to improve future decisions.

## 3. Evaluation scope

Evaluation applies to:

- Models and providers.
- Model-harness combinations.
- Harness adapters.
- Routing policies.
- Agent roles and assignments.
- Task decomposition strategies.
- Parallel execution.
- Context retrieval and assembly.
- Lossless and structural compression.
- Semantic compression.
- Prompt optimization.
- Memory and knowledge systems.
- Tool integrations.
- Workflow resources.
- Validation strategies.
- Retry and escalation policies.
- Local versus cloud execution.
- User-facing workflows.

An evaluation may target one component or the complete task lifecycle.

## 4. Primary success criteria

The primary question is:

**Does this change produce better validated task outcomes with lower total resource consumption and less user effort?**

Evaluation must consider four dimensions.

### 4.1 Quality

- Task success rate.
- Requirement coverage.
- Correctness.
- Completeness.
- Acceptance-criteria satisfaction.
- Validation pass rate.
- Error rate.
- Regression rate.
- User acceptance where measurable.

### 4.2 Efficiency

- Total input tokens.
- Total output tokens.
- Total tokens per successful task.
- Context preparation overhead.
- Inference latency.
- Time to first token.
- Generation throughput.
- Tool invocation overhead.
- Model and harness startup time.
- CPU, GPU, and memory consumption.
- Cloud and API cost.
- Retry and rework cost.
- Total elapsed time.

### 4.3 Reliability

- Execution completion rate.
- Provider and harness availability.
- Timeout frequency.
- Failure recovery rate.
- Output validity.
- Reproducibility.
- State consistency.
- Successful fallback rate.

### 4.4 User experience

- Number of required user decisions.
- Number of approval requests.
- Manual configuration effort.
- User waiting time.
- Required troubleshooting.
- Unnecessary interaction.
- Clarity of completion and failure reporting.

Do not reduce user experience to a single subjective score when measurable outcomes are available.

## 5. Total task efficiency

Efficiency must be evaluated across the entire task.

A change that reduces prompt tokens but increases retries, context retrieval, validation, or manual intervention may be a regression.

Include:

- Discovery.
- Context preparation.
- Model and harness startup.
- Execution.
- Tool calls.
- Validation.
- Review.
- Retry.
- Escalation.
- Result integration.
- Recovery and rework.

### 5.1 Core metrics

| Metric | Purpose |
|---|---|
| Task success rate | Measures successful outcomes |
| Tokens per successful task | Measures token efficiency |
| Total task latency | Measures end-to-end speed |
| Total cost per successful task | Measures economic efficiency |
| Rework rate | Measures avoidable repeated work |
| Validation pass rate | Measures output reliability |
| User intervention rate | Measures user effort |
| Local execution share | Measures local-first effectiveness |
| Cloud escalation rate | Measures dependence on external execution |
| Resource consumption | Measures compute efficiency |

### 5.2 Normalization

Comparisons must account for differences in:

- Task difficulty.
- Task category.
- Required output size.
- Quality requirements.
- Context size.
- Execution environment.
- Validation requirements.
- Model and harness availability.

Do not compare raw token counts across unrelated tasks and treat the result as a meaningful efficiency ranking.

### 5.3 Successful-task denominator

Report failures separately.

Tokens per successful task must not hide failed executions or exclude their resource consumption from aggregate cost.

Track:

- Total attempts.
- Successful tasks.
- Failed tasks.
- Partial tasks.
- Total resources consumed.
- Resources consumed by successful tasks.
- Resources consumed by unsuccessful attempts.

## 6. Evaluation datasets and workloads

Use representative task workloads.

Possible categories include:

- Reasoning.
- Coding.
- Repository understanding.
- Debugging.
- Research.
- Structured output.
- Agentic tool use.
- Memory retrieval.
- Workflow execution.
- Project management.
- Context-heavy tasks.
- Multimodal tasks where supported.

Workloads should include:

- Simple tasks.
- Multi-step tasks.
- Complex tasks.
- Long-context tasks.
- Tasks with strict output requirements.
- Tasks requiring external tools.
- Tasks with validation and recovery requirements.

Use stable benchmark tasks for regression testing and separate realistic workloads for practical validation.

### 6.1 Dataset quality

Each evaluation task should have:

- Stable identifier.
- Task category.
- Input and context requirements.
- Expected outcome.
- Acceptance criteria.
- Evaluation method.
- Difficulty classification where practical.
- Security and privacy classification.
- Relevant environment constraints.

Do not use vague or inconsistent success criteria.

### 6.2 Real-world validation

Synthetic benchmarks are useful but insufficient.

Validate important changes against real project workflows when appropriate.

The primary real-world validation target is Frankenstein's own local repository and operator workflows. Keep evaluation inside the Frankenstein checkout; private repository data requires local-only routes and must never be repurposed as an external-project workload.

## 7. Experiment design

Each experiment must define:

- Objective.
- Hypothesis.
- Baseline.
- Variable being changed.
- Control conditions.
- Dataset or workload.
- Evaluation metrics.
- Resource budget.
- Success criteria.
- Regression criteria.
- Rollback strategy.

Change one major variable at a time where practical.

When interactions between multiple changes are important, use a controlled comparison that makes those interactions measurable.

### 7.1 Baselines

Preserve a known baseline before introducing an optimization.

The baseline should identify:

- Software and configuration versions.
- Model and harness versions.
- Task workload.
- Execution environment.
- Evaluation criteria.
- Relevant resource constraints.

### 7.2 Reproducibility

Record enough metadata to reproduce the experiment without unnecessarily storing private data.

Where appropriate, preserve:

- Experiment identifier.
- Timestamp.
- Configuration fingerprint.
- Component versions.
- Model and harness identifiers.
- Dataset version.
- Execution settings.
- Metrics.
- Result classification.

Do not store raw secrets or unrestricted sensitive context.

## 8. Statistical reliability

Avoid drawing conclusions from insufficient samples.

For meaningful comparisons:

- Use repeated runs when variability matters.
- Report sample sizes.
- Track variance and outliers.
- Distinguish random variation from consistent improvement.
- Use paired comparisons when appropriate.
- Account for provider and environment changes.
- Report uncertainty when evidence is limited.

A small observed improvement must not automatically be treated as a proven system-wide advantage.

Deterministic tasks may require fewer repetitions than variable agentic tasks.

Evaluation effort should be proportional to the impact and risk of the decision.

## 9. Context optimization experiments

Context optimization is a major efficiency target and must be evaluated across its three layers.

### 9.1 Lossless optimization

Examples:

- Duplicate removal.
- Safe normalization.
- Redundant metadata removal.
- Repeated content elimination.

Expected properties:

- No loss of task-relevant meaning.
- No change to protected instructions.
- Lower context overhead.
- Preserved source traceability.

Lossless transformations should be enabled by default.

### 9.2 Structural compression

Examples:

- Summaries.
- Selective retrieval.
- Reference-based context.
- Hierarchical context assembly.
- Relevant code and symbol extraction.

Evaluate:

- Context size reduction.
- Retrieval accuracy.
- Requirement coverage.
- Information recoverability.
- Downstream task success.
- Retrieval overhead.

Structural compression should be part of normal context assembly.

### 9.3 Semantic compression

Examples:

- LLMLingua.
- LLMLingua-2.
- Task-aware prompt compression.
- Semantic context reduction.

Semantic compression is default-enabled with conservative, task-aware settings.

Evaluate:

- Compression ratio.
- Token savings.
- Semantic preservation.
- Requirement coverage.
- Exact identifier preservation.
- Structured-output reliability.
- Task success.
- Recovery frequency.
- Total execution cost.

A high compression ratio is not itself evidence of improvement.

### 9.4 Protected information

Compression experiments must preserve:

- Safety and policy instructions.
- Security constraints.
- Explicit task requirements.
- Exact code and identifiers.
- File paths.
- Schemas.
- API contracts.
- Credentials and authorization boundaries.
- Required output formats.
- Critical negative constraints.

If a validation check detects unacceptable loss, restore the necessary source information or reduce compression.

### 9.5 Total efficiency comparison

Compare the complete workflow:

```text
Original context
      |
      v
Preparation overhead
      |
      v
Compressed context
      |
      v
Model / Harness execution
      |
      v
Validation
      |
      v
Retries / Recovery
      |
      v
Final task outcome
```

Compression is beneficial only when total resource use improves without unacceptable quality degradation.

## 10. Model and harness evaluation

Evaluate models and harnesses according to task-specific capabilities.

Measure:

- Task success.
- Requirement compliance.
- Output quality.
- Tool-use reliability.
- Context handling.
- Latency.
- Token consumption.
- Cost.
- Resource utilization.
- Failure recovery.

Evaluate model-harness combinations separately from models in isolation.

A model's advertised capability does not prove that a harness integration exposes it correctly.

Distinguish:

- Discovered.
- Configured.
- Available.
- Compatible.
- Tested.
- Verified.

Use actual end-to-end results to update routing confidence.

## 11. Workflow and orchestration experiments

Evaluate whether additional coordination improves outcomes.

Potential experiments:

- Single-agent versus multi-agent execution.
- Sequential versus parallel execution.
- Different role assignments.
- Different decomposition strategies.
- Different review strategies.
- Direct model execution versus harness execution.
- Different retry and escalation policies.

Measure coordination overhead alongside improvements.

Additional agents, subtasks, or review steps must justify their resource consumption.

Do not assume that more agents produce better results.

## 12. Integration evaluation

Every external integration must have a measurable purpose.

Evaluate:

- Unique capability.
- Expected efficiency improvement.
- Output quality.
- Reliability.
- Maintenance burden.
- Security and privacy.
- Local-first compatibility.
- Resource overhead.
- Functional overlap.
- Fallback behavior.

Examples include:

- RTK for command and output token reduction.
- Caveman for token-efficient interaction.
- LLMLingua for semantic compression.
- Repomix for repository packaging.
- TokenSave for code intelligence and context retrieval.
- Hindsight for persistent memory.
- OpenWiki for structured knowledge.
- BMAD-METHOD for methodology and workflows.
- Instructify for instruction optimization.
- OpenSpec for specification-driven development.
- Shared agent skills for reusable capabilities.

Do not install or activate integrations merely because they exist.

Prefer the smallest set of components that delivers the required capabilities.

### 12.1 Overlap evaluation

When two tools provide similar functionality:

1. Identify their actual capabilities.
2. Compare their outputs and interfaces.
3. Measure performance and quality.
4. Evaluate integration and maintenance cost.
5. Select one, combine them only where justified, or keep one as a fallback.

Avoid duplicate compressors, context builders, repository packagers, and orchestration layers without measurable benefit.

## 13. Safety and experiment isolation

Experiments must not compromise:

- User projects.
- Credentials.
- Production resources.
- Existing task state.
- Data integrity.
- Authorization boundaries.

Use isolated workspaces and test credentials where possible.

For experiments involving external providers, enforce privacy and data-sharing restrictions.

Experiments that could cause destructive or consequential side effects require the appropriate approval.

Every experiment must have a defined stop condition.

## 14. Promotion and rollback

An optimization should not become a default behavior solely because one experiment succeeded.

Promotion requires:

- Evidence of meaningful improvement.
- No unacceptable quality regression.
- No security regression.
- Acceptable reliability.
- Acceptable maintenance overhead.
- Defined fallback behavior.
- Reproducible results where practical.

### 14.1 Deployment stages

Conceptual progression:

1. Experimental.
2. Evaluated.
3. Accepted.
4. Enabled for controlled use.
5. Default-enabled.
6. Continuously monitored.

The stages are conceptual and may be simplified for low-risk changes.

### 14.2 Rollback

Every meaningful optimization should have a rollback path.

Rollback may be triggered by:

- Quality degradation.
- Increased failure rate.
- Security concerns.
- Excessive overhead.
- Provider or tool incompatibility.
- Unacceptable resource consumption.

Restore the previous known-good behavior and preserve diagnostic evidence.

## 15. Continuous improvement

Execution results should feed back into:

- Model and harness routing.
- Context optimization.
- Workflow selection.
- Tool activation.
- Resource allocation.
- Retry and escalation policies.
- Capability confidence.
- Integration priorities.

Learning must be bounded and evidence-based.

Do not allow a small number of unusual tasks to destabilize routing or optimization defaults.

Maintain versioned configuration and reversible policy changes.

## 16. Evaluation reporting

Reports should provide:

- Experiment objective.
- Baseline and comparison.
- Dataset and sample size.
- Configuration and environment.
- Quality results.
- Efficiency results.
- Reliability results.
- User-effort results.
- Statistical uncertainty.
- Security observations.
- Regression analysis.
- Recommendation.
- Promotion or rollback decision.

Clearly distinguish:

- Measured values.
- Estimated values.
- Missing data.
- Unsupported claims.

Reports should be concise by default, with detailed diagnostics available when needed.

## 17. Testing strategy

### Unit tests

- Metric calculations.
- Dataset validation.
- Configuration fingerprints.
- Experiment metadata.
- Result aggregation.
- Regression detection.
- Promotion criteria.
- Rollback decisions.

### Integration tests

- Benchmark execution.
- Model and harness measurements.
- Context optimization evaluation.
- Tool and workflow evaluation.
- Result persistence.
- Routing feedback.

### Reliability tests

- Repeated execution.
- Interrupted experiments.
- Missing metrics.
- Provider failures.
- Inconsistent results.
- Dataset changes.
- Invalid experiment configurations.

### Security tests

- Secret redaction.
- Project isolation.
- Experiment workspace isolation.
- External data-sharing restrictions.
- Safe cleanup.
- Auditability.

## 18. Current implementation boundary

The initial implementation provides immutable workload metadata, bounded/reproducible
experiment definitions, task-execution measurement contracts, variant aggregation,
and paired baseline comparisons. Workload references pin dataset versions; each
experiment pins a SHA-256 configuration fingerprint for its baseline and every
comparison variant, and records controls, budgets, success/regression criteria,
and rollback strategy.

Measurements distinguish unknown values from measured zeroes. Aggregation includes
resource consumption from failed, partial, and cancelled runs; tokens/cost per
successful task are emitted only when the corresponding resource measurements
cover every included run. Comparisons pair only unique workload ID, dataset version,
and task ID identities. Duplicate/unmatched records remain visible; metric deltas
use only pairs with both measurements, and a quality-comparable claim additionally
requires quality scores for every paired sample.

This is a measurement foundation, not a complete evaluation platform. There is
not yet an experiment runner, durable experiment/result store, bundled real-world
dataset, automated quality evaluator, regression detector, promotion workflow,
or routing-feedback loop. Do not infer those capabilities from the contracts.

## 19. Implementation sequence

1. Define evaluation metadata and metric contracts.
2. Establish baseline workloads and acceptance criteria.
3. Implement experiment configuration and result storage.
4. Add task-level outcome measurement.
5. Add token, latency, compute, and cost measurement.
6. Add model and harness comparisons.
7. Add context optimization experiments.
8. Add workflow and orchestration comparisons.
9. Add integration evaluation.
10. Implement regression detection.
11. Implement promotion and rollback tracking.
12. Integrate evaluation feedback with routing and context optimization.
13. Validate against representative real-world projects.

## 20. Acceptance criteria

The evaluation system is ready when:

- Experiments have explicit objectives and hypotheses.
- Baselines can be reproduced.
- Representative workloads are available.
- Task success and quality are measured.
- Total resource consumption is measured.
- Failed and partial tasks remain visible in aggregate results.
- Context optimization is evaluated for quality and total efficiency.
- Model and harness combinations can be compared.
- Workflow and integration overhead is measured.
- Results distinguish measured values from estimates.
- Regression detection is available.
- Promotion and rollback decisions are recorded.
- Security and project isolation are maintained.
- Evaluation results can improve routing and optimization policies.

The evaluation system succeeds when Frankenstein can demonstrate that its decisions improve real task outcomes, reduce total resource consumption, and simplify the user's work without compromising correctness, reliability, or security.

## 21. Initial Frankenstein workload metadata

The first metadata-only workload set is available from
`core.evaluation.datasets.get_frankenstein_baseline_workloads()`. It is pinned to
dataset version `2026-12-24.v1` and currently covers:

- Repository architecture consistency review.
- Regression and test-failure triage.
- Bounded feature implementation with tests and documentation.
- Documentation/roadmap synchronization.
- Durable Control operation inspection and safe operator actions.

These entries define expected outcomes, acceptance criteria, evaluation
methods, privacy classification, and environment constraints. They are workload
identifiers and metadata only: they do not contain executable prompts, raw
repository context, reference answers, or captured measurements. The next step
is to build isolated fixtures and human/deterministic evaluation rubrics, then
capture actual baseline runs for the supported model/harness variants.


## 22. Bounded experiment runner

`EvaluationExperimentRunner` executes an explicit schedule through an injected
executor. It requires an exact match between the experiment's pinned workload
ID/version references and the supplied workload definitions. It creates paired
task identities across baseline and comparison variants, generates unique run
identifiers, validates that returned metrics match the scheduled run, and
performs no implicit retries.

The runner refuses a schedule larger than the experiment run budget. If a
declared cost or duration budget lacks a measurement, it stops before launching
another run. If a completed run exceeds a budget, the runner records that stop
reason and does not launch subsequent work. A single in-flight task cannot be
preempted by this synchronous runner; executors remain responsible for their
own safe cancellation and timeout behavior.

The runner returns in-memory run metrics and a paired comparison when both
variants have usable samples. It does not persist results, generate prompts,
choose routes, judge output quality, promote configurations, or feed results
back into production routing. Those capabilities require the durable store,
isolated fixtures, evaluator, and explicit promotion workflow.


## 23. Durable evaluation records

`PostgresEvaluationStore` persists immutable experiment definitions and
validated task metric records in the caller-managed PostgreSQL schema.
Migration 017 adds experiment and sample tables with foreign-key ownership,
bounded identifiers, outcome constraints, JSON-object checks, and indexes for
variant and workload retrieval.

The store accepts samples only when the experiment exists, the variant is
declared, the workload ID and dataset version are pinned, and the experiment's
`max_runs` budget has not been consumed. Writes for one experiment serialize
on its definition row so concurrent local writers cannot bypass that budget.
Run IDs are unique within an experiment. Definitions cannot be overwritten;
create conflicts are reported rather than silently replacing provenance.

Persisted records contain only the workload/experiment metadata and structured
metrics contracts. They do not store prompts, raw project context, credentials,
or generated task output. The store is non-owning: callers remain responsible
for database connectivity and applying migrations. Comparison reports are
reconstructed from persisted samples and the existing paired comparison logic.


## 24. Evaluation service composition

`EvaluationService` composes the PostgreSQL store and bounded runner around an
injected executor. It exposes experiment create/read/list, bounded experiment
execution, and persisted variant comparison. Each completed executor result
is validated against the scheduled run identity before it is persisted, so a
mismatched callback result cannot enter the experiment record set.

Before execution, the service checks that the remaining experiment run budget
can accommodate the requested balanced schedule. The store independently
enforces the budget under a row lock during each sample write. This prevents
over-budget persistence even if multiple local callers race; a concurrent
caller may still have already performed some work before a later write is
rejected, so experiments should not be launched concurrently against the same
definition.

This service is a programmatic application boundary. CLI and Control API
commands for experiment management, background execution/recovery, automatic
quality assessment, and routing feedback are still future integration work.


## 25. Operator access to persisted experiments

The CLI exposes read and definition-management operations for the durable
evaluation store:

```powershell
frank evaluation experiments create .\experiments\context-routing.json
frank evaluation experiments list
frank evaluation experiments get EXPERIMENT_ID
frank evaluation experiments samples EXPERIMENT_ID --variant candidate
frank evaluation experiments reviews EXPERIMENT_ID --run-id RUN_ID
frank evaluation experiments review EXPERIMENT_ID RUN_ID --reviewer-id reviewer-1 --criteria-file review.json --confirm
frank evaluation experiments compare EXPERIMENT_ID --variant candidate
frank evaluation experiments evaluate EXPERIMENT_ID --variant candidate
```

The JSON definition contains only the fields of `EvaluationExperiment`.
Collection fields are JSON arrays; variant fingerprints and workload versions
are arrays of two-element arrays; `created_at` is an ISO-8601 timestamp with a
timezone. Unknown fields and duplicate JSON object keys are rejected. The CLI
does not yet launch experiments because production task execution still needs
an explicit, isolated evaluation executor and quality-assessment policy.


## 26. Evidence-backed quality assessment

`RuleBasedQualityEvaluator` provides a deterministic adapter for workload
acceptance criteria. Criterion-specific checker callbacks receive the workload,
criterion, and ephemeral execution result, and return pass/fail/unknown plus an
evidence reference. A passed criterion must carry evidence; unknown criteria
remain unknown and cannot be silently counted as failures or passes.

`apply_quality_assessment` accepts an assessment only when task/run/workload/
dataset identity matches the metric record and the assessed criteria exactly
match the workload's declared criteria in order. A quality score is calculated
as passed criteria divided by total criteria only when every criterion is
known. Otherwise the aggregate acceptance counts and quality score remain
unknown.

This is an evaluator extension point, not a bundled judge for arbitrary code
or agent outputs. Workload-specific deterministic checkers and human-review
capture still need to be implemented and validated against real workload
fixtures. Raw execution output is passed to checkers ephemerally and is not
stored in the assessment or metric record.


## 27. Paired regression and improvement gates

`EvaluationDecisionPolicy` supplies explicit thresholds for minimum paired
sample count, tolerated task-success/quality regression, allowed relative cost
and duration increases, and minimum measurable improvement. The
`evaluate_workflow_comparison` function returns one of:

- `insufficient_data`: pairing, sample count, quality coverage, or required
  resource measurement coverage is inadequate.
- `rejected`: one or more configured regression thresholds were exceeded.
- `no_improvement`: regression gates passed, but no configured improvement
  threshold was met.
- `accepted`: the comparison met the configured evidence and improvement
  gates.

This is a deterministic decision aid, not a statistical significance test and
not a promotion action. It does not infer confidence from small samples,
estimate variance, write a promotion record, change routing, or roll back
configuration. Promotion must remain a separate, explicit workflow.


The `evaluate` command applies the conservative default paired decision
policy and reports whether evidence is insufficient, regressive, non-improving,
or accepted by the configured thresholds. It does not promote the variant or
modify production routing.


The service can optionally compose a `RuleBasedQualityEvaluator`. In that mode,
the executor returns an `EvaluationExecutionOutput` containing structured
metrics plus an ephemeral execution result. The quality checker sees that
result in memory, the resulting assessment enriches the metric record, and only
the structured metric record is persisted. The raw execution result is never
serialized by the evaluation store.


## 28. Durable run lifecycle and crash visibility

Migration 018 adds a run ledger separate from the metric sample table. Each scheduled run is reserved before the executor is called and has an explicit running, completed, or failed state. A successful completion inserts the validated metric record and closes the reservation in one transaction. Ordinary executor/evaluation exceptions close the reservation as failed using a bounded failure category; exception text and raw output are not persisted.

A process termination between reservation and completion leaves a visible running record. It consumes the experiment's max-run budget and must not be silently retried. Operators can inspect reservations with frank evaluation experiments runs EXPERIMENT_ID. Recovery/retry of an interrupted run remains an explicit future workflow because the system cannot assume that an interrupted native task is safe to repeat.

Migration 018 backfills the ledger from samples written under migration 017. The store enforces run-budget accounting against reservations rather than only completed metric rows.

## 29. Paired bootstrap uncertainty

paired_bootstrap_uncertainty calculates deterministic paired-bootstrap intervals for task success, quality, cost, duration, and token deltas. It uses only unique workload/dataset/task pairs, preserves metric-specific coverage, and reports unmatched baseline/candidate records. The report includes the mean paired delta, percentile confidence bounds, and the fraction of bootstrap replicates in the configured improvement direction.

The seed is derived from experiment identity, variants, metric, and paired identities, making repeated reports reproducible. Iterations and confidence level are bounded. Missing measurements remain unknown. The CLI exposes the report through frank evaluation experiments uncertainty.

These are descriptive resampling intervals, not proof of causality, a substitute for representative workloads, or an automatic promotion signal. Decision policy still requires minimum paired samples and complete required measurement coverage.

## 30. Durable decision and promotion audit

Evaluation decisions are persisted with their comparison variant, paired sample count, exact policy thresholds, explanatory reasons, and creation time. The returned decision includes its durable decision identifier.

A promotion audit record can be created only when the referenced persisted decision is accepted for the exact comparison variant and the target fingerprint matches that variant's immutable experiment fingerprint. Only one active promotion is allowed per experiment. Rollback requires an explicit reason and closes the active record.

The promote and rollback commands record evidence and lifecycle state; they do not activate model routing, edit configuration files, or change production defaults. A future activation adapter must independently enforce authorization, target ownership, current fingerprint checks, and rollback semantics before any live configuration mutation.


## 31. Append-only human quality reviews

Human review can be captured against a completed, persisted evaluation run through EvaluationService.record_human_review. The reviewer identity, assessment timestamp, exact workload criteria, pass/fail/unknown decisions, evidence references, and derived score are stored in a separate append-only table by migration 019. The review must match the experiment's pinned workload ID/version and the persisted sample's task/run identity. Passed criteria require evidence references; unknown criteria cannot claim evidence. Raw task output is not copied into the review record.

Human reviews are retained as auditable evidence separate from the original immutable execution metric sample. They do not silently rewrite the metric sample or affect paired comparisons yet; a future explicit aggregation policy must define precedence between deterministic evaluators and human review before quality scores are used for promotion or routing.


## 32. Isolated executable fixture registry

Evaluation fixtures are loaded from an explicitly selected local directory. Each bounded JSON fixture pins a fixture ID to a workload ID/dataset version and contains the prompt plus relative context-file references. The loader rejects duplicate JSON keys, unknown workload versions, path traversal, symlinks, non-UTF-8 context, oversized files, and duplicate fixture identifiers. It snapshots context text in memory and computes a SHA-256 fixture fingerprint over the exact prompt/context contents.

Fixture prompts and context remain local fixture material; they are not written to experiment definitions, run ledgers, metric samples, or review records. Experiment definitions pin each fixture ID and SHA-256 fingerprint in fixture_fingerprints. Before execution, FixtureEvaluationExecutor requires exact equality between the experiment's pinned workload versions/fixture fingerprints and the loaded registry. It deterministically selects the same fixture for a paired task identity across variants and passes it to an injected executor. The injected callback remains responsible for native harness launch, safe timeouts/cancellation, output redaction, and structured metric capture. This creates the executable fixture boundary without pretending that a real Hermes/OMP run or baseline has been captured.


A fixture JSON document has this exact shape (replace the example prompt and relative file references with approved local benchmark material):

```json
{
  "fixture_id": "architecture-audit-case-001",
  "workload_id": "frankenstein.repo.architecture-audit",
  "dataset_version": "2026-12-24.v1",
  "prompt": "[approved benchmark prompt]",
  "context_files": ["cases/architecture-audit/repository-snapshot.md"]
}
```

Compute exact pins offline with frank evaluation fixtures fingerprints --directory PATH. An experiment using each fixture must include the fixture ID and computed SHA-256 fingerprint in fixture_fingerprints. This makes prompt/context changes explicit and invalidates execution against an old experiment definition.


A human review file is a bounded JSON array in the exact acceptance-criteria order. Each entry has criterion, passed (true/false/null), and evidence_reference (a bounded string or null). A pass requires an evidence reference; an unknown result cannot claim evidence. The CLI requires explicit confirmation, matches the completed run to the built-in Frankenstein workload version, and stores only the reviewer identity, decisions, evidence references, and score—not the prompt or execution output.


## 33. Explicit human-review quality source

The default comparison quality source remains deterministic evaluator output. Operators may explicitly select latest-human to overlay the latest append-only human review for each run. In that mode, an unreviewed run has unknown quality even if a deterministic score exists; this prevents silent mixing of human and automated assessments. A fully decided review derives its score from the exact criterion results and carries reviewer identity, timestamp, and deduplicated evidence references. An incomplete review leaves quality unknown.

The compare, uncertainty, and evaluate CLI commands accept --quality-source deterministic or --quality-source latest-human. Persisted decision policy JSON records the selected quality source alongside all thresholds, so promotion audit can be traced to the exact assessment source. Human review still does not override stored metric samples or become the default quality source.


## 34. Quiescent decision snapshots

A decision is not persisted from a moving evaluation dataset. Before comparing, the service captures a compact store snapshot marker covering run reservations, active-run count, completed-run timestamps, and human-review count/timestamps. Decision recording locks the experiment row and verifies that the marker is unchanged and no run is active. If a run or review changes during comparison, the decision is rejected and must be recomputed. New runs, in-flight runs, newer decisions, or newer human reviews also invalidate a promotion audit. This keeps decisions and promotion records bound to a stable evidence set without storing raw prompts or outputs.


## 35. Foreground native Hermes/OMP evaluation runs

The evaluation CLI now has a concrete native-adapter execution path:

```powershell
frank evaluation experiments run EXPERIMENT_ID --fixtures .\evaluation-fixtures --routes .\evaluation-routes.json --runs-per-workload 1
```

The routes file explicitly maps every experiment variant to a configured `hermes` or `omp` adapter, model ID, and optional execution mode. The fixture registry must exactly match the experiment's workload versions and SHA-256 fixture pins. Private/local repository metadata classifications may be used only with local routes; cloud routes accept synthetic/public fixtures only. Each scheduled sample is dispatched through `HarnessExecutionCoordinator` and the configured native adapter; the evaluator polls the adapter's native execution result to a terminal state. A hard timeout or Ctrl+C requests native cancellation and waits for a terminal acknowledgement within a bounded grace period. The durable run reservation is then marked failed rather than silently retried. If cancellation cannot be confirmed, the command reports an unresolved native execution that must be inspected before retry. There is no worker autostart, no production routing mutation, and no hidden retry. Prompts/context and raw outputs remain ephemeral; only bounded metrics are stored. Resource, token, cost, and TTFT metrics remain unknown unless the adapter supplies separately verified measurements. The live command requires a configured application database, configured native harness registry, and locally available model endpoints.


### Route configuration fingerprinting

The native executor validates the complete per-variant route, not merely the variant name. A route fingerprint is SHA-256 over canonical JSON containing `harness_id`, `model_id`, `execution_mode`, and optional `estimated_cost_usd_per_run`. Compute pins before creating the experiment:

```powershell
frank evaluation routes fingerprints --routes .\evaluation-routes.json
```

Copy the resulting variant fingerprints into `variant_fingerprints` in the experiment definition. Any harness, model, execution-mode, or per-run cost-estimate drift rejects the run before the first native dispatch. Add `estimated_cost_usd_per_run` to every route if the experiment is intended to produce an eligible routing feedback profile; no default cost is assumed. This keeps benchmark comparisons tied to the exact route configuration that was reviewed.


## 36. Evidence-gated routing feedback

Generate a routing-profile recommendation from a persisted experiment:

```powershell
frank evaluation experiments feedback EXPERIMENT_ID --variant candidate --routes .\evaluation-routes.json --quality-source latest-human --minimum-samples 5
```

The command revalidates every route fingerprint against the experiment, captures a quiescent data snapshot, persists a fresh paired decision, and emits a candidate planning profile only if the decision is accepted and the configured minimum paired sample count, complete quality coverage, complete duration coverage, and complete cost-estimate-per-successful-task coverage are all satisfied. The report includes the exact decision ID and a digest of evidence run IDs. Missing measurements are never estimated or replaced with zeros. This is an operator-review artifact; it does not change active routing configuration. A separate explicitly authorized activation/rollback path remains a deployment control, not an automatic consequence of an evaluation result.


## 37. Durable native-attempt identity and abandoned-run reconciliation

The live executor persists the native attempt ID, harness/model assignment, status, native execution ID, and explicitly approved adapter metadata in `frank_evaluation_native_attempts` (migration 020). It does not persist prompts, fixture context, or raw output. A new evaluation run is blocked while any earlier run reservation remains `running`, preventing accidental duplicate dispatch after a CLI crash.

Inspect the native identity with:

```powershell
frank evaluation experiments native-attempt EXPERIMENT_ID RUN_ID
```

If and only if the operator has independently confirmed that the native harness process is no longer active, close the abandoned reservation:

```powershell
frank evaluation experiments reconcile-run EXPERIMENT_ID RUN_ID --confirm
```

Reconciliation marks a nonterminal native attempt interrupted and the run reservation failed with `operator_reconciled`. It does not retry, restore, or cancel the native process. If the process is still active or its state is uncertain, do not reconcile or rerun; inspect the native harness first. The durable identity is retained for diagnosis.


## 38. Explicit routing activation and rollback

An eligible routing feedback profile can be activated through the durable promotion ledger:

```powershell
frank evaluation experiments feedback EXPERIMENT_ID --variant candidate --routes .\evaluation-routes.json --quality-source latest-human --write-profile .\candidate-profile.json
frank evaluation experiments promote EXPERIMENT_ID --decision-id DECISION_ID --variant candidate --activate-routing --profile-file .\candidate-profile.json --confirm
frank task prepare TASK_ID --approved-by operator --use-promoted-routes
```

Migration 021 stores the activated profile in the promotion record. The store verifies the profile's canonical native route fingerprint against the experiment's pinned variant, its persisted decision and quality-source provenance, minimum paired sample count, evidence-run digest, and quality/latency/cost-estimate values recomputed from immutable stored samples. Editing the exported profile cannot change its measured values without rejection. A native target cannot have multiple active promoted profiles. Task preparation does not consume promoted profiles by default; `--use-promoted-routes` is an explicit per-invocation opt-in. The normal capability discovery bridge still requires the harness/model to be currently discovered and verified before it becomes a routing candidate.

Rollback is explicit and audited:

```powershell
frank evaluation experiments rollback EXPERIMENT_ID PROMOTION_ID --reason "Regression observed" --confirm
```

A rolled-back profile is excluded from subsequent opted-in task preparations. No planning configuration file is rewritten, and an evaluation result alone never activates routing. The promotion ledger is the activation source of truth; the profile remains constrained by current capability discovery and task authorization.


### Repeated evaluation batches and pairing identity

Each invocation receives a fresh pairing namespace in its task IDs. Baseline and candidate runs within one batch share the same workload/repetition task identity; later invocations do not collide with earlier task IDs. This keeps repeated batches independently pairable and prevents a second run from turning an otherwise valid paired comparison into duplicate task samples. Run IDs remain independently unique.


### Human reviewer identity

The Windows CLI review command derives the reviewer identifier from the current process-token SID; it no longer accepts a caller-supplied `--reviewer-id`. This establishes which Windows account launched the review command, not proof of interactive human presence or re-authentication. The explicit `--confirm` flag remains required. Programmatic review integrations must supply reviewer identity from their own trusted authentication boundary.


### Partial token telemetry accounting

Aggregate measured token consumption includes every independently reported input/output token component, including a partial measurement from a run whose counterpart is unavailable. The token-measurement sample count and per-successful-task token rate remain stricter: a run contributes to complete coverage only when both input and output token counts are known. Missing telemetry is never converted into a zero-valued measurement.

### Native fixture-context delivery

The live evaluation executor places fixture files in
`HarnessExecutionRequest.context`. All active native adapters now pass the
shared request renderer's complete prompt to their native CLI. This closes
the prior gap where fixture context was loaded and attached to the request
but Hermes/OMP command builders sent only the prompt field. Ordinary local
native execution now delivers the rendered prompt through stdin rather than a
long command-line argument. The content-free request fingerprint, transport,
and context counts are retained with the native execution metadata; raw
fixture contents are not added to the durable evaluation ledger.

Matching request fingerprints establish parity of Frankenstein-owned
rendered inputs only. They do not establish identical native system prompts,
tool surfaces, context windows, inference parameters, or model-server payloads.
