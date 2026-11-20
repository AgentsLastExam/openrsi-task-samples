# Science resource policy

The contributor owns the overall resource commitment: portable CPU/memory/GPU scale,
research duration, and any explicit cost or per-evaluation ceiling. The task
Agent owns the operational configuration, including `verifier.timeout_sec`,
route/checker timeouts, audit and review deadlines, concurrency and margin.
Do not turn these internal fields into a contributor questionnaire.

Reuse the proposal's cost basis, accounting for actual recompute/checker work.
If material costs remain unclear, [compute planning](compute-planning.md) offers
optional guidance; it adds no source-generation performance run.

Generate portable dependencies and resource configuration without selecting an
execution host or scheduler profile. Missing platform information is not a
source-generation blocker. Keep volunteered host details in local execution
handoff context, not reusable task requirements. Execution validation selects
or reuses the platform and binds its operational profile. Preserve any specific
hardware/platform condition justified by the scientific question itself.

- Use the confirmed limits and explicit deferrals recorded under
  [resource planning](../../rsi-proposal-interview/references/resource-planning.md).
  That reference owns default adoption and contributor confirmation; construction
  reuses its decisions and asks only about a new or changed resource commitment.
- Estimate a complete Judge round from the fixed workload, evidence bounds,
  selected tools/models, concurrency and available timings. For Discovery, use the formula in
  [science-task-template.md](science-task-template.md#tasktoml); for Benchmark,
  cover every stage of its fixed evaluator, including
  freeze/validation/output margin. For Discovery, the review deadline covers the whole shared
  review phase, including queued rubrics; do not multiply it by reviewer count.
  It must still cover all batches at the configured concurrency.
- Size the research window for Work plus synchronous Judge waits and feedback.
  Explain accepted-round completion after the window and separate build,
  queueing and cleanup overhead. Check the actual Harness behavior before
  promising a strict end-to-end wall-clock cutoff.
- Label estimates, measurements and unknowns. Do not claim generation-time
  estimates were measured. Execution validation later measures full-round and
  phase costs; it does not authorize research. If an estimate cannot fit the
  confirmed limits, explain the conflict and propose choices; never quietly
  enlarge the budget, weaken checking or narrow the scientific target.
- Derive `expert_time_estimate_hours` from a stated basis as descriptive
  metadata, not a runtime allowance or guarantee of solving an open problem.
  If no defensible estimate exists, report that gap; do not demand an arbitrary
  number from the user. The current runnable-task schema requires a positive
  value: do not write `unknown` into that numeric field or invent a value to pass.

Before generation, carry confirmed limits, explicit deferrals and Agent-derived
configuration into the implementation handoff. Explain which unbound required
fields leave runnable validation pending. Report expected unbound-field errors
separately from defects and unperformed execution checks; source preparation is
not runnable readiness. Do not mark a package with unbound required settings
as runnable/READY or waive its final checks. Discovery uses
`--primary-reward reward --score-direction maximize`; Benchmark uses the approved
metric direction.
