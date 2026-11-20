# Scientific Discovery task construction

Paths to scripts and assets below are relative to the science-task-agent skill root.

For **Scientific Discovery**, the workflow below builds a model-access
public Judge that recomputes evidence, audits the trajectory and reviews each
scientific rubric. Reward remains the rubric pass count; external-confirmation
handoffs retain their existing meaning. Keep the confirmed Claim, Optimization
or Mixed objective and its scientific evidence requirements. Scientific fitting
and calibration follow the shared intake definition.

Discovery requires an open scientific target. Return a scope issue for contributor
revision without inventing a replacement problem.

Assemble inputs according to the approved scientific scope and selection
principle. Resolve downloads, storage and version pinning during implementation
and validation. Discovery permits public research by default;
verify permitted retrieval and supply authorized copies or excerpts when needed.
Record provenance and use restrictions,
and keep private evaluation references out of Work. Confirm actual supply rights;
do not package personal/institutional credentials or infer redistribution rights
from account access. Preserve the
confirmed deliverables, evidence standard and direct/external-confirmation scope.
Choose file layout, parsers and internal deadlines yourself. Return changes to
scientific scope, acceptance, permissions or committed resources for contributor
confirmation; do not restart settled interview questions. A newly discovered
need for outside experiments is a scientific decision, not an implementation fallback.

For each Discovery rubric, identify the checker evidence and its limits. Checkers report
results, failures and incomplete calculations; the LLM gives the scientific
verdict without an automatic checker veto. Validate that the reviewer receives
these diagnostics and applies the agreed evidence rules. Upgrading an old task
requires explicit review of its scoring contract and execution revalidation.

The current library checks logs, tmp, tests, trajectory and WORKDIR
filesystems before candidate or model execution in UID mode. Writable devices
receive real low-UID permission probes; kernel-confirmed readonly input mounts
are recorded without scratch writes. This includes the Harness's writable
staged `/tests` tmpfs. Validate actual file ownership and nested mount boundaries
in the final Judge layout as well; device probes alone do not certify them.
A failed or incomplete probe is infrastructure failure with no score. See
[execution validation](science-execution-validation.md#filesystem-permission-acceptance).

For raw evidence exceeding the public Judge tmpfs, use the supported release-8.2-or-later
read-only-candidate checker and bounded model-evidence mode described in
[the filesystem contract](public-science-runtime.md#declare-the-public-judge).
Keep complete raw evidence and mandatory recomputation; do not treat the 256 MiB
model staging area as a maximum scientific dataset size.

This skill does not elicit or approve proposals, run stateful execution
validation, or launch research. Execution validation is run by
`harbor-task-validator`, handed this skill's
[references/science-execution-validation.md](science-execution-validation.md)
as the governing procedure for a Science Judge; running belongs to the
runner skills.



## Construction workflow

Follow [Science construction stages](discovery-build-stages.md), using the Discovery
requirements below and [implementation details](discovery-implementation.md).
Read each detailed reference at its stage. The sibling `harbor-task-agent` remains
an installed dependency for controller encoding and backend references. The
independent static validator uses `task-validation`; no General workflow is
required.

Carry maximum feasible rubric concurrency as `review_workers="all"`, currently
capped at 16 simultaneous calls. Keep scientific result boundaries independent
of that scheduling cap.

## Python dependencies

Install PyYAML in the authoring/validation environment to validate YAML contracts.
The public validator loads it lazily.
The bundled developer tests additionally require pytest. These dependencies do not
change the generated task's own environment requirements. The worker's isolated
validation environment must supply them before running the Science checks.

## Non-negotiable behavior

Follow [Science resource policy](resource-policy.md) for confirmed limits,
explicit deferrals and Agent-derived phase configuration.

Omit `--max-submissions` by default; do not ask the contributor to choose a
submission count or treat its absence as a proposal or handoff blocker. Preserve
an explicitly requested finite cap of at least 2 in the README run command,
not a new contract or task field. A cap of 1 selects Harness's single-final-Judge
mode, which currently does not support Discovery's `model_access = true`.
If one final submission is requested, explain this limitation before writing a
run command; do not silently raise the cap or disable model access. The research
time budget and each Judge's time limit still apply.

- Accept a single proposal containing exactly one canonical YAML contract, a
  supplied science contract, or an explicitly supplied scientific target. For
  a proposal, extract the complete YAML block without changing its contents; use
  the existing intake parser when available. Preserve the approved proposal as
  context and verify the task contract matches the extracted block. The extracted
  contract is the authoritative scientific specification.
- Author the task from scratch from that input. Never read an existing task
  package, rubric-trial or authoring draft, anything under an `RSI-Science/`
  directory, any RSI-Harness `sample_tasks/` (even where the Harness
  documentation offers one as a worked example), or a repository's test
  fixtures (including this skill's own `tests/`) as a template, model or
  evidence. The references, the placeholder template
  and the Judge library carry everything a new task needs.
- `[metadata.rsi_harness.verifier]` declares `gpus`, `visibility`,
  `model_access = true`, `judge_model` and `judge_model_effort`. Discovery uses public visibility. Historical rubric-scored Benchmarks use hidden visibility and `clean_image = true`; new Benchmarks follow the separate metric procedure. Use `judge_model = "gpt-6-astra"`
  and `judge_model_effort = "medium"`. Explicit public mode omits `clean_image`.
  Require explicit track selection and migration/revalidation before running an old task; preserve historical records and accepted model choices;
  the integrity audit still uses the run's own Agent/model. Follow the
  [visibility guide](judge-visibility.md).
- The Judge calls a model only through `rsi-agent`: the audit runs the run's
  own Agent (`rsi-agent exec`, from `model_access = true`), and each rubric
  review is one plain call to the Judge model (`rsi-agent llm`, from
  `judge_model`). Nothing under `tests/` calls a model API or an Agent CLI or
  sees a credential; any Agent the Harness supports works without task
  changes.
- Copy [assets/science_judge.py](../assets/science_judge.py) unchanged to
  `tests/science_judge.py`; write `tests/judge.py` with the task's
  `JudgeConfig` and no other Judge machinery. A task keeps the library
  version it was authored with: historical hashes remain in
  [assets/science_judge_releases.json](../assets/science_judge_releases.json), but runnable
  Scientific Discovery tasks use release 13 with `science_track="scientific_discovery"`; an edited copy is invalid. Re-copy the current version to get its fixes. Version 4 and later run
  on a cluster, whose Judge is not root
  ([references/public-science-runtime.md](public-science-runtime.md#declare-the-public-judge)).
- Never edit `../harbor-task-agent` to fit science; record a needed difference
  in this skill's references instead.
- The sibling's controller stage limits, contributor gate and result encoding
  apply unchanged.

## Research conduct and final audit

Automatically include the standard Integrity rules from
[the task template](science-task-template.md#instructionmd) in the
Work-facing `instruction.md`; contributor approval of these rules is not required.
Add the established task-specific source/use permissions and keep the contract
and `integrity.md` consistent. Only ask about a material unresolved task-specific
boundary, not standard prohibitions. Work must receive the rules and final audit
consequences before execution; do not enforce undisclosed restrictions.
The per-submission audit retains its existing clear/violation/unresolved behavior
and no-reward error semantics. The final run-level policy is in the
[trajectory audit](../../trajectory-auditor/references/science-final-integrity.md);
include that handoff in the task README. Copy the complete sibling `trajectory-auditor` skill into
`<task>/operator/trajectory-auditor/`, preserving its collector and references.
Record that path in the task README. Repository assembly preserves this task-local
operator material; keep it outside the Work build context and mounts. Validation
checks that the collector and references are available in the assembled repository.
Do not replace LLM scientific review
with a new checker veto or change per-item scoring.

Document the post-run scientific re-verification handoff in the task README:
use `references/scientific-reverification.md` from the bundled local or cluster
runner, with the accepted objective type and candidate-retention procedure.
Identify the saved/versioned artifact and evidence needed to reproduce the
selected result, bound to its submission/version and retained after temporary
Judge snapshots are released. Reuse task outputs within the agreed storage
allowance; do not require archiving every workspace.
It follows the trajectory audit in a fresh reviewer context and reports scientific
findings separately; it does not change rewards or introduce new acceptance rules.
The runner bundle supplies the procedure, so no new task-local evaluator is needed.

## Validation command

The stage sequence and reading order are in [Science construction](discovery-build-stages.md).

Stage 8 runs this skill's validator, never the sibling's:

```bash
python3 <skill-dir>/scripts/validate_task.py /absolute/path/to/task \
  --harness-root /absolute/path/to/RSI-Harness \
  [--source-contract /absolute/path/to/original-contract.yaml]
```

It runs every generic check of the sibling's validator, replaces the
profile-specific findings listed in
[references/discovery-validation.md](discovery-validation.md), and adds
the science checks. Pass `--source-contract` whenever the original input is
available and was copied unchanged.

## Rubric-only authoring trial

When the user asks to try drafting rubrics for an existing target, use this
scoped route without building an environment or running research. Read the
supplied target, domain and premises and
[references/public-science-runtime.md](public-science-runtime.md);
keep them unchanged. Produce a draft `rubrics.json`, the corresponding
`science-contract.yaml` using the existing fields, and a short coverage
explanation. Shared definitions and uncertainty policy belong in common
context, not duplicated into every item. Ensure a single reviewer receives
that context with its assigned item.

Check each item with substantive positive, contrary and insufficient-evidence
examples. These are authoring probes, not executed scientific results. After
the first draft, when the user supplies previous rubrics, compare coverage
with them to find accidental omissions; do not copy old setup-only points or
evaluator-only barriers. Keep the trial separate from deployed task and image
rules, mark untested review capability honestly, and do not call a rubric
draft a newly validated task package. `execution.launch_blockers` records
missing task-side evidence access or review capability, not the absence of a
candidate that has already solved the science. Emit drafts separately; do not
build or launch a task.

## Revising a supplied existing task

This is not part of from-scratch authoring. Only when the user supplies an
existing task and asks for its revision, inspect every current rubric against
[references/public-science-runtime.md](public-science-runtime.md)
and map removed setup-only items into the substantive results that still
require them. Audit the generator as well as its output: preserve actual
scientific artifacts, per-item evidence and acceptance methods, full
assertions, and unresolved verification gaps. Docker validation must not set
scientific `launch_ready` or clear those gaps. A revision retains the task's
chosen resources and image pins and refreshes counts and coverage. Keep
completed campaigns and their original protocols unchanged; old passes do not
transfer to the revised contract.
