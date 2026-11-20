# Discovery implementation requirements

Use these requirements at the matching stage of [Science construction](discovery-build-stages.md).
They apply to Discovery and explicitly retained rubric-runtime tasks. Benchmark
uses its own evaluator procedure.

Read [Judge visibility](judge-visibility.md) for the required Scientific Discovery/Benchmark
choice and export boundary. Missing track selection blocks new execution, including
old tasks until explicitly migrated and revalidated. Preserve past experiment records.

**Stage 1 — preflight.** Preserve the supplied target, assumptions,
submission, evidence, verification and completion as the authoring source. A repository is optional; `from_scratch`
is valid. Separate the initial candidate materializer from claimed prior
scientific results. For Discovery and historical rubric-scored Benchmark tasks, progress is the rubric
pass count after a clear audit. New metric Benchmarks follow benchmark-task.md. The contract forms this route accepts, and the author identity
rule, are in
[public-science-runtime.md](public-science-runtime.md#preserve-the-scientific-objective).

**Stage 2 — repository evidence.** Runs only for actually selected source
code, data or dependencies. Do not invent a repository, prior baseline or
matched score to fill the ML ledger. Initial candidate assets and published
scientific priors are distinct; keep unrun priors `not_evaluated`.

**Stage 3 — Environment-to-Verifier interface.** The candidate is
`<WORKDIR>/candidate`, placed there by the Dockerfile; `WORKDIR` is not `/`.
Every Judge dependency is baked into the image; `tests/` is never copied into
it. Record each external fact in `tests/sources.json` when it is fixed
([source verification](public-science-runtime.md#source-verification)).

For a selected numerical dependency whose required behavior depends on a
particular method, compiled feature, precision or CPU/GPU backend, inspect
version-specific support rather than package availability alone. If existing
validation does not exercise that required path, prepare a bounded capability
case in the existing `tests/coverage.md` execution obligations, following
[selected numerical backend readiness](science-execution-validation.md#selected-numerical-backend-readiness).
Reuse adequate cases; source generation prepares them without execution.
Optional tools and research methods not adopted by the task do not acquire
new readiness requirements merely because they were considered.

**Stage 4 — Verifier.** Use the Judge ABI in
[public-science-runtime.md](public-science-runtime.md#judge-requirements). Scientific nonpass is
not an infrastructure failure. In public mode Work reads `tests/` at `/tests`; hidden mode exports only the
three scientific standards files. Use no
`tests/Dockerfile`, no separate verifier environment, one exclusive
`reward.json` written last, feedback on stdout.
Apply the [granularity and dependency review](rubric-design.md#check-rubric-granularity-and-dependencies)
while defining the pass conditions, and carry its cases into `tests/coverage.md`.
When translating nontrivial scientific definitions into checker code, use
[semantic implementation coverage](semantic-coverage.md) to trace the relevant
consumers and prepare fixtures that distinguish the declared calculation from
a plausible wrong one, reusing adequate existing tests or derivations. Keep
these in the existing coverage/validation handoff, not a per-rubric fixture quota.

### Stage 5 budget ownership

Follow [Science resource policy](resource-policy.md).

**Stage 6 — bound implementation contract.** Record: the supplied contract and its
coverage, the initial candidate, the routes and domain checkers, the rubrics,
the audit and review deadlines, and the selected profile's reward. Every predeclared
verification condition stays inside verification; all required passes belong
to the same candidate and evidence version. No per-iteration human judging or
later undeclared acceptance gate is permitted. The controller's `READY`
result, contributor gate and encoding are unchanged.

Assign every contract-required execution check (including adversarial fixtures,
calibration and exact-tool checks) to an executable validation stage in
`tests/coverage.md`. Source generation prepares the procedure and inputs; its
no-execution rule does not waive the obligation. If supplied wording assigns
runtime checks to generation, preserve the check and explicitly hand its
execution to the validator. Report pending measurements as pending. A procedure
that cannot be implemented is a launch blocker; an implemented but unrun check
keeps `launch_ready: false` until execution validation closes it.

**Stage 7 — package.** Use the tree in
[science-task-template.md](science-task-template.md#file-tree); every Judge
rule file lives under `tests/`. Copy `assets/science_judge.py` unchanged to
`tests/science_judge.py` and write `tests/judge.py`; a task already authored
keeps its released library version (see
[assets/science_judge_releases.json](../assets/science_judge_releases.json)). Taxonomy is
`category = "Science"` plus a meaningful discipline `subcategory`; runtime
schema stays `1.4`. `solution/solve.sh` materializes the declared initial
candidate into `<WORKDIR>/candidate`; it is not a reproduced prior result, a
scientific pass or an expected score.

**Stage 8 — validation.** Run this skill's `scripts/validate_task.py` (see
[discovery-validation.md](discovery-validation.md)) against an RSI-Harness with
public Judge, model-access and Judge model support; a Harness without it
rejects `visibility`, `model_access` and `judge_model`. Add `--source-contract` whenever the original
input is available.

**Stage 9 — handoff.** The handoff names the scientific scope, resource
limits, model access, validation results, known limitations and the README
run command, as in
[public-science-runtime.md](public-science-runtime.md#validate-and-hand-off).

## Controller and execution feasibility

Use the shared controller protocol, with the supplied contract authoritative
over its prose view. **Execution feasibility:** a ready science package needs
adequate automatic verification for every required completion condition,
evidence availability and a faithful score integration; source and
coverage checks cannot establish those properties.

## Source research

Conditional on actually selected source code; see Stage 2 above.

## Environment

- **Image contents.** The
  prohibition on putting `tests/`, `solution/` or credentials in `environment/` holds
  except the three exact standards copies in hidden mode; only public-mode
  `tests/` reaches Work read-only at `/tests` through the Harness.
  Starter material goes under `environment/starter/`, data under
  `environment/data/`.
- **Starting assets.** For science from scratch, record the actual
  initial assets and the absence of a repository instead of inventing the
  `starting source` row. Missing science remains a recorded limitation;
  unknown scientific resource needs are not invented runtime measurements.
- **Candidate self-check.** In explicit public mode the Judge's
  `python3 /tests/judge.py --recompute <WORKDIR>/candidate` preview serves this
  purpose. Hidden mode uses separate public development tools, if any, and
  submission feedback; never instruct Work to run its hidden Judge.

## Scientific evaluation

- **Isolation.** Only explicit public mode lets Work
  read `tests/` at `/tests`. Hidden mode exports the scientific standards alone.
  Both Science modes require the Judge to start from the clean Work image,
  never a snapshot of Work, and read only the `WORKDIR` snapshot, so
  nothing the Agent installed or changed outside `WORKDIR` reaches it.
- **Scientific conditions.** Freeze the submission interface, each
  rubric's evidence and pass condition, evidence uncertainty and independence,
  candidate-contract-evidence binding and the measured progress separately.
  Nonpass, unsupported evidence and missing implementation do not establish a
  scientific refutation or an infrastructure fault.
- **Scoring.** Reward is the
  number of rubrics one frozen candidate passes after a clear audit, written
  by the Judge library. Never infer solved from a finite reward, runtime
  `COMPLETED` or metrics aggregated across submissions.
- **Diagnostics.** In public mode `/tests` is visible and
  the `--recompute` preview is the convenience check; the Judge recomputes
  independently and trusts no candidate success log.
- **Initial candidate.** Use the materializer defined in Stage 7.

## Task package

Use the submission-cap and budget decisions from [resource planning](../../rsi-proposal-interview/references/resource-planning.md); the Science validator checks a cap only when explicitly set.

[science-task-template.md](science-task-template.md) governs the file tree,
`task.toml` fields (`category`, `[metadata.rsi_harness.verifier]`
`gpus`, `visibility`, `model_access`, `judge_model`, and hidden-mode `clean_image`), instruction
sections, README run options, `solve.sh` and the Judge ending. Use the package constraints in [Science construction](discovery-build-stages.md#stage-7--generate-the-task) and the supported Harness schema.

## Static validation

The layer structure and the Generator final review apply. Layer 1–2 science
codes, the replaced ML findings and the science additions to the final review
are in [discovery-validation.md](discovery-validation.md). The Terminal-Bench
disposition table follows the selected visibility mode: never bake Judge
implementation into the image; export only the hidden-mode public standards.
Taxonomy is `Science` plus a discipline.

## Independent review

### Stage 9 independent review

Give the reviewer the supplied source contract, `tests/coverage.md`, the
generated task and the validation results in place of the approved proposal
and repository evidence. Repository evidence is conditional. The reviewer
checks science fidelity against the source contract, ID closure across
`tests/` and the Judge ABI, and the release checks against the declared
science semantics, not imaginary ML baselines or a silent scalar reward.
Runtime `COMPLETED` and cross-submission `best_rewards` cannot establish
completion of the scientific task.
Check that the input selection, submission interface, rubric evidence and
completion messages implement the contributor-confirmed verification scope.
An external-confirmation handoff must keep the outside conclusion pending;
a Benchmark must not depend on a future external test. Report a needed scientific
revision to the contributor rather than silently weakening the task.

**Checker evidence coverage.** Compare the scientific contract, rubric/evidence
policy, `tests/coverage.md`, configured checkers and the evidence actually passed
to the model. Each required calculation must be implemented and its outputs,
failures and limits visible to the relevant rubric reviewer. Missing required
verification is a launch blocker; a static validator pass does not prove coverage.

Keep advisory diagnostics and accepted alternative proof routes distinct; do not
silently require all alternatives or invent a checker for a model-reviewed proof.
Review the validation plan for failed, incomplete and valid checks, plus supported
alternative routes. Controlled model responses test evidence transport and verdict
handling, not scientific accuracy; real-model calibration must be recorded separately.
No known solution to the open problem is required. Source review inspects these
procedures; execution validation runs them.

**Implementation semantics.** Use [semantic coverage](semantic-coverage.md)
for task-specific computations: correct IDs and evidence mappings do not
establish that the checker computes the contracted quantity. Inspect the
relevant implementation paths and the distinguishing cases in coverage, not
only the function fixed in a prior pass. During re-review, this remains limited
to assigned findings, corrections, direct dependents and affected validation;
consumers whose acceptance calculation depends on the correction are relevant
dependents; explain that dependency rather than reopening unrelated rubrics.
Do not reopen unrelated accepted work or require a new scientific standard.

The reviewer re-checks every `tests/sources.json` entry against its cited
source; a mismatch, a missing entry, or a source the reviewer cannot open is
`CHANGES_REQUIRED`.

Recheck the [granularity cases and dependencies](rubric-design.md#check-rubric-granularity-and-dependencies)
in `tests/coverage.md` against the implemented rubrics, shared context and
reviewer instructions. A missing substantive review, an unjustified merger of independent
results, or an unrelated all-results prerequisite is `CHANGES_REQUIRED`; so is
splitting that drops obligations or awards duplicate/setup points. A genuine
scientific dependency is not a defect: document it and its sparse-feedback risk
rather than requiring a guaranteed positive starter or per-iteration gain.

Apply the [separate-credit policy](rubric-design.md#prefer-separately-creditable-results)
without turning its suggestion of 10 or more into a count gate. Inspect the recorded
A-only cases against each actual `pass_when` and shared reviewer context; a
claim of atomicity or contributor approval alone does not replace that check.
A deliberately coarser contract needs the explicit aggregation decision and its
partial-credit consequence recorded, not merely approval of a broad direction.
For an already approved contract, report a needed revision instead of silently
splitting or weakening the generated task. Do not reject a justified one-item
problem or a justified set above 20 solely because of its size.

For Science, bind every independent review to a file/hash manifest of the exact
task tree reviewed (including contract, tests, environment and instruction).
Record the manifest and review report outside the task directory to avoid a
self-referential hash. Compare the final tree before handoff. Any later change
invalidates the review for the changed files and their direct dependents.

After the normal re-review, one bounded targeted verification may inspect a
final correction and its affected dependencies. Supply the prior report,
disposition, exact diff, new manifest and updated static results. Do not restart
an open-ended review or change scientific standards. If the correction cannot
be accepted within that pass, retain `CHANGES_REQUIRED` and hand off the remaining
finding; do not label the changed package independently approved. Execution
validation likewise checks that its tested bytes match the final task version.
An automated controller's stage limit still applies. If it has no supported
slot for that verification, return `CHANGES_REQUIRED` with the changed files
and pending review; do not invent another stage or publish it as approved.

### Large raw-evidence coverage

For release-8.2 bulk mode, independently verify every omitted raw file class is
consumed by the necessary trusted checker(s), their `read_candidate=True` access
is read-only, and checker diagnostics reach the affected rubric reviewers. Review
the explicit `bulk_evidence_paths` classification: all non-raw code, provenance
and interpretation must remain available, including files not named in
`evidence_files`. Check the audit reads the full generated manifest and each
rubric sees omission disclosures; a manifest alone is not sufficient scientific evidence.
Inspect actual streaming/replay code, not only declarations. Preserve accepted
alternative proof routes and all tolerances. Prepare executable fixtures for a
submission exceeding 256 MiB with bounded model staging, raw corruption, mutation
attempts, checker failure with model pass, omitted audit-critical code and storage
exhaustion. Generation prepares these checks; authorized execution validation
runs them. Storage and throughput remain explicit pending measurements.

## Preserve proposal admission and scientific coverage

Use the accepted proposal's recorded review version and scientific contract;
absence of a newer admission version is not grounds to invalidate an old task.
At independent task review, verify that
implementation preserves the target, reference/control, permissions, evidence
strength, rubric coverage and outcome semantics. Exercise hypothetical all-pass,
A-only, wrong-result, failed-check and alternative-proof cases against the actual
Judge design, including the evidence supplied to the model and its verdict rules.
Advisory checks and alternative routes must not become extra acceptance conditions.
These design cases are not measured execution validation.
Do not add contributor identity gates or new scientific goals retroactively to
accepted work; surface a real contract/implementation conflict through correction.
