---
name: harbor-task-agent
description: Use when an approved OpenRSI-Index AutoResearch proposal must become a new self-contained RSI-Harness-compatible Harbor task.
---

# Harbor Task Agent

Turn one approved proposal into a complete RSI-Harness Harbor task. Copying the
task directory into an RSI-Harness workspace must be enough to build and run it,
apart from RSI-Harness, declared resources, credentials, and operator inputs
documented by the task. RSI-Harness is authoritative; retain Terminal-Bench
conventions only where this skill explicitly does so.

This skill does not elicit or approve proposals, refine existing tasks, or run
stateful execution validation. Route a draft proposal back to `proposal-agent`.

## Load references by stage

Read each selected reference completely immediately before its stage:

1. [references/repository-research.md](references/repository-research.md) before
   inspecting the proposal's official repository;
2. [references/environment-design.md](references/environment-design.md) before
   freezing Base/Work and the Environment-to-Verifier interface, plus
   [references/sandbox-design.md](references/sandbox-design.md) when the fixed
   evaluation or Work research needs containers;
3. [references/verifier-design.md](references/verifier-design.md) after that
   interface is frozen and before writing evaluation;
4. [references/controller-contract.md](references/controller-contract.md),
   [references/task-template.md](references/task-template.md), and
   [references/generation-validation.md](references/generation-validation.md)
   before the bound implementation contract; and
5. [references/independent-review.md](references/independent-review.md)
   immediately before independent review.

These files and the bundled static validator make this directory portable. Do
not depend on another skill directory or on files from the repository that
contains this skill. A Harness checkout is optional for authoring and required
only for the authoritative compiler check.

## Non-negotiable behavior

- Accept exactly one approved proposal. An existing task may be read only as
  optional implementation evidence and never overrides the proposal.
- Work remote-first and resolve official evidence to immutable refs. Never
  execute untrusted repository code, installs, training, project tests, task
  images, Solution, or evaluator merely to research or package the task.
- During Stages 1–6, inaccessible evidence or material is not a semantic result.
  Exhaust authorized remote alternatives and investigate ordinary repository
  and packaging facts yourself. Ask one consolidated contributor question only
  when the remaining issue independently satisfies all contributor-decision
  criteria in the controller contract. If an external runner, service,
  credential, network, or tool failure prevents continued work, fail the
  invocation without emitting an assumptions result. Apply the same operational
  failure rule during generation. For an established execution incompatibility,
  apply the feasibility rule in the controller-contract reference; contributor
  approval cannot substitute for a supported execution route.
- Keep Environment, Verifier, and baseline Solution as separate decisions.
Freeze the Environment-to-Verifier interface before writing evaluation code.
- Write no task file during Stages 1–6. Their `READY` result binds one
  complete implementation contract for the controller's separate Stage 7
  invocation; it does not require another contributor confirmation.
- Immediately before every write, verify the exact target is absent. Never
  overwrite an existing target without explicit authorization for that path.
- Generate a Dockerfile-based complete package by default. Use a prebuilt image
  only when the contributor supplied or approved that exact real image. Never
  invent an image, digest, credential, measurement, bundle, runner, asset, or
  placeholder.
- `tests/`, evaluator code, and redistributable evaluator assets are normal
  task-owned files injected only into Judge. The only external-asset exception
  is an approved immutable gated Judge asset handled under the Verifier
  reference. Missing local Docker/GPU execution never justifies a compile-only
  fixture.
- Complete generation Layers 1–3 and stop. Environment build, fresh-container,
  baseline, GPU, and real-Agent execution remain pending for the separately
  invoked `harbor-task-validator` skill.
- The independent workflow permits one initial review, one targeted re-review,
  and at most two correction rounds. There is no third automatic review.

## Working state

Keep concise internal ledgers for:

1. proposal decisions and gaps;
2. verified repository and reported-result evidence;
3. implementation assumptions awaiting the bound implementation contract; and
4. blockers.

Do not expose these as a proposal-schema questionnaire.

For split invocations, after Stages 1–6 serialize an implementation
handoff. It is a concise decision/evidence ledger containing the decisions and
supporting evidence; immutable source ref; exact official repository
paths, commands, and artifacts; Environment-to-Verifier interface;
candidate/prohibited paths and WORKDIR boundary; network/provider/operator
contract; baseline, evaluator, reward, and failure behavior; resources and
timeouts; important rejected alternatives and rationale; facts pending the
validator; and a concrete Stage 7 implementation plan. Exclude
chain-of-thought, raw chat, and execution logs.

## Workflow

### Stage 1 — preflight the approved proposal

Classify the complete proposal into confirmed semantics, repository evidence to
verify, packaging assumptions, and material gaps. It must establish:

- official repository and immutable commit or exact tag to resolve;
- iterative model-development question and candidate-owned deliverable;
- traceable reference baseline, evaluation path, and reported result or `not
  reported`;
- fixed evaluation, finite scalar reward, direction, and visible feedback;
- editable and prohibited scope, network/data decisions, and Work plus
  single-evaluation compute estimates.

Do not demand reproduced results, measured variance, verified runtime, or final
Verifier claims at proposal stage. Preserve `reported, not yet reproduced` and
protocol-mismatch labels. Record possible material gaps for Stage 6. Ask only
after applying its complete contributor-decision criteria; otherwise continue.

### Stage 2 — verify repository evidence

Follow repository research. Resolve moving refs to the approved immutable SHA;
trace baseline implementation/artifact, entrypoint, configuration, evaluator,
dependencies, data, checkpoints, and reported metrics through official sources.
If evidence changes the scientific baseline, workload, metric, action space,
allowed data, network need, or compute feasibility, record the conflict for
Stage 6 rather than silently changing the approved experiment. Ask only if its
complete contributor-decision criteria hold.

Keep reported measurements separate from reproduced measurements. A nearby
paper or model-card number with any protocol difference is context, not the
matched baseline result.

### Stage 3 — freeze Environment-to-Verifier interface

Follow the Environment reference. Fix the effective absolute WORKDIR, exact
source and starting assets, candidate-owned and prohibited paths, complete
on-disk deliverable, Verifier entry interface, optional public candidate
self-check, dependencies, build inputs, resources, task runtime network modes,
and operator provider/proxy needs.

Define the starting state after every build/install/init operation that can
write WORKDIR. Remove, relocate, or deliberately represent ignored, untracked,
generated, compiled, cache, log, and install products; keep the pristine
baseline representation distinct from the candidate allowlist. Require the
untouched post-build state to pass the same pre-scoring scope/integrity gate.

Assume RSI-Harness's standard root Work/Agent identity unless the approved
workflow requires an override. Judge trust follows the Verifier reference's
"Actual isolation model". For child containers, see
[references/sandbox-design.md](references/sandbox-design.md).

Place candidate-producing compute in Work by default. Training, fine-tuning,
search, distillation, or other optimization that creates the submitted
candidate runs before `rsi-submit`, and its complete artifact lives in
WORKDIR. Judge normally validates and evaluates that artifact; it does not
recreate it from a configuration. A convenient config-only interface,
missing matched checkpoint, fixed seeds, or greater trust in Judge is not by
itself authorization to move a long candidate-producing run into every
submission.

Judge-side candidate production is an exception. Use it only after the
contributor explicitly confirms why a Work-produced artifact cannot satisfy the
scientific or trust contract, the full time and compute cost per submission,
the reduced iteration budget, and the impact on execution validation. If the
proposal does not establish that exception, retain the Work default unless the
complete Stage 6 contributor-decision criteria establish a contributor-owned compute choice
is required. Do not infer the exception from the source task or solve a missing
baseline artifact by moving training into Judge.

### Stage 4 — design Verifier

Follow the Verifier reference. Implement the confirmed fixed evaluation in the
task-owned `tests/` tree, which Judge runs in the clean task image; do not
create a separate verifier image.

The control flow must use baked tooling and fixed local inputs, score a valid
baseline or no-op continuously, and normally validate and evaluate only the
already materialized submitted candidate using its absolute metric. Judge
defaults to `no-network`; when the approved evaluation itself requires a fixed
external service or an immutable gated asset whose terms prohibit publication,
preserve that contract with the narrowest declared Verifier network policy,
runtime credential template, immutable identity check, and Judge-private
scratch rather than treating it as a packaging blocker. Evaluator code,
dependencies, and redistributable assets remain packaged or baked. A live paired
baseline or Judge-side candidate production is exceptional and requires the
contributor's explicit choice after its compute, iteration, validation, and
failure cost are shown.

Apply correctness and contract-required integrity gates before quality scoring.
Return complete actionable feedback by default. Redact only runtime credentials
and data that the confirmed feedback contract explicitly keeps hidden; ordinary
paths, tracebacks, evaluator diagnostics, and child-process output are not
secret merely because they were not pre-approved line by line. Write the declared
candidate-failure scalar only for recognized candidate-caused failure. After
fixed-runtime preflight succeeds, attributable compile failure, illegal memory
access, or candidate process crash follows that declared candidate-failure
behavior; ambiguous crashes, timeout, dependency, evaluator, infrastructure,
and incomplete paths write no reward. Write one final
`/logs/verifier/reward.json` only after complete success; direct exclusive
creation is a preferred simple implementation, not the only valid mechanism.

Review every subprocess boundary: raw child stdout/stderr is Agent-visible by
default. Capture or redact a stream only when its actual contents include
credentials or contract-declared hidden evaluation data, and preserve the
remaining actionable failure detail. When candidate code must be isolated,
run it through `rsi-isolate`, as the Verifier reference's "Child processes and
isolated launchers" describes.

Do not require cryptographically unforgeable logs, root-independent execution
provenance, attestation, or exhaustive anti-cheat proof unless the confirmed
contract requires that property and the current Harness provides the necessary
trusted authority. Candidate-authored logs and manifests are self-reported
evidence; Judge must not trust them as scoring authority, and their
forgeability is a documented residual limitation rather than a reason to invent
another trust system.

Apply every conditional framework rule in the Verifier reference that matches
the evaluator, including Ray/vLLM runtime address discovery and lm-eval
multi-filter accounting. Describe residual trust limitations honestly.

### Stage 5 — derive operational configuration

- Size `verifier.timeout_sec` for one complete `tests/test.sh`, including
  every child environment the Judge starts, plus headroom. Judge startup, test
  injection, and cleanup are outside it.
- Size `agent.timeout_sec` for all Work time, every synchronous submission wait,
  and operational margin:

  ```text
  agent timeout >= planned complete loops × (required Work + full Judge)
                   + research and operational margin
  ```

- Put run options in README's run command per the task template, not task
  fields.
- Default the total budget to 24 hours, normally extendable to 48 hours to
  accommodate at least 10 complete adaptive loops. This planning count is not
  a submission cap; parallel candidates do not multiply loops. Proposal-stage
  budget flags mean fewer than 10 estimated loops in 48 hours, not a per-run
  cutoff. Preserve a contributor-confirmed heavier budget; do not claim that
  an estimate establishes the validator's measured cadence acceptance.
- Treat CPU, memory, planning storage, shared memory, build timeout, Compose
  user, and common env as shared-service settings. Keep Work/Judge GPU, user,
  runtime network, timeout, and Judge env overrides phase-specific.
- Do not apply Terminal-Bench's 18,000-second cap. Preserve the proposal's
  compute estimate and surface resource review; never silently shorten it.
- Omit deprecated `allow_internet`. Use one `[environment].gpu_types` value
  only when the confirmed Work contract genuinely requires that GPU model;
  otherwise let the caller's GPU pool select the physical devices.

### Stage 6 — bound implementation contract

After reading the template and generation-validation references, resolve one
compact bound implementation contract containing:

- identity, official repo/ref, research question, and candidate deliverable;
- baseline, reported-result status and protocol match, and how Solution
  materializes it without training or evaluation;
- starting state, editable/prohibited scope, fixed evaluation, reward,
  candidate-failure scalar, feedback, hidden inputs, and leakage controls;
- which candidate-producing compute runs in Work and what complete artifact
  Judge reloads; if Judge-side production is proposed, the contributor's
  explicit exception decision and its per-submission cost;
- candidate-only scoring or the contributor's explicit paired-baseline choice;
- resources, runtime network/data/provider requirements, timeouts, submissions,
  any sandbox grant and proposed operator policy, storage/build assumptions,
  and residual trust limitations;
- Dockerfile or exact approved image, exact absent destination, and validation
  now versus execution later.

Label conservative assumptions and unverified measurements truthfully. Keep
file inventories, evaluator internals, cleanup mechanics, and test matrices out
unless they affect the implementation plan.

Apply [references/controller-contract.md](references/controller-contract.md) as
the single authority for the contributor-decision criteria, decision-category
mapping, controller-facing result encoding, and Agent-owned implementation
fallbacks. Stages 1–6 still stop in their isolated invocation and write no task
files. The READY result is controller-bound and automatically continues to
Stage 7 in the next isolated invocation. Do not request confirmation.

### Stage 7 — generate the package

When present, read the supplied handoff completely before generating. The
contributor-bound confirmation, including latest guidance, is normative and
overrides conflicts with the handoff. Do not reopen resolved Stage 1–6 choices
unless implementation evidence makes them incompatible.
Apply the shared preparation/execution rules in
[references/controller-contract.md](references/controller-contract.md) when
implementing that handoff.

After a controller-bound `READY` implementation contract, select and recheck
one absent destination, normally beside the proposal, and generate the task
template:

```text
<slug>/
├── task.toml
├── instruction.md
├── README.md
├── environment/Dockerfile
├── environment/docker-compose.yaml  # only when needed
├── operator-policy.toml             # only with a sandbox table
├── tests/test.sh and evaluator assets
└── solution/solve.sh
```

For an explicitly retained proposal-stage budget flag, also create an empty
`OVER_BUDGET.flag` beside `task.toml`. Otherwise omit it, including when runtime
estimates are incomplete. It is a task-owned publication marker, not a reward
input or a new workflow branch; no README warning or metadata field is needed.

Package name is `rsi/<directory>` and taxonomy is `ML` plus `Training`,
`Inference`, `Evaluation`, or `Kernels`. Make task file/component references
unambiguous, using absolute runtime paths where they matter. Every literal
`/tests/...` reference resolves inside the package. Do not add a Terminal-Bench
timeout suffix, separate verifier, CTRF artifact, undeclared bundle, or
synthetic runner.

Keep every regular file in the generated package at or below 100 MiB so the
ordinary Git transport to State and the private task repository can publish it.
When a required asset is larger, shard it deterministically using its native
format, update every manifest and reader to consume the shards, and preserve
the exact data/model and evaluation semantics. Do not use Git LFS.

`solution/solve.sh` is required and idempotently materializes the proposal's
reference baseline in candidate-owned workspace paths from Environment assets.
It never trains, evaluates, reads `/tests`, submits, or writes reward; the
Verifier reference's "Required baseline solution" says when it runs.
`tests/test.sh` is the scoring path.

### Stage 8 — validate Layers 1–2 and close Generator findings

Follow generation validation. With a known Harness checkout, run one combined
command:

```bash
python3 <skill-dir>/scripts/validate_task.py /absolute/path/to/task \
  --harness-root /absolute/path/to/RSI-Harness
```

Otherwise omit `--harness-root` and report compiler validation pending. Do not
run both variants. Perform the read-only preflight before the first validator
invocation. Resolve every mechanical error autonomously and rerun the same
command after each concrete repair. Then perform one Generator final review,
repair every finding from that review, inspect the changed paths and their
direct dependents, and run one final clean validation after the last edit. The
final review is a worklist, not a terminal result. Warnings require
evidence-backed disposition, not automatic repair or blocking. A known
implementation, packaging, evaluator, validation, or workflow defect must be
fixed before returning `READY`; it may not be encoded as `INTERNAL` or handed
to the contributor. Trace evaluator terminal paths and post-build
starting-state closure, and reconfirm the target during the single review. If
the contributor-decision criteria hold, return its one consolidated
question. If an external runner, service, credential, or tool failure prevents
the invocation from continuing, fail the invocation without emitting a
semantic generation result. Do not build or run the task.

### Stage 9 — bounded independent review and handoff

Follow the independent-review reference. Give one fresh read-only reviewer the
approved proposal, confirmation summary, generated task, official evidence,
Harness evidence, and validation results. The generator owns all edits.

The reviewer may use the handoff as context and claims, but it is not
proof; verify its claims against the confirmation, task, official evidence, and
Harness evidence. Do not confuse this implementation handoff with
Stage 9's final validator handoff/report.

After a fixable initial `BLOCKER` or `MAJOR`, make correction round one, rerun
affected validation, and request one targeted re-review, preferably from the
same reviewer. After a second fixable material finding, make final correction
round two, rerun validation, and stop without a third review.

If the initial reviewer is unavailable, report review pending. If only
re-review is unavailable, report the initial decision and correction without
claiming `PASS`. End as `PASS`, `REVIEWED_WITH_FINAL_CORRECTIONS`, or `BLOCKED`
under the reference definitions.

Handoff reports destination/tree, official repo/ref,
Environment/Verifier/Solution/timeouts, exact validation and review outcomes,
correction count, final status, pending execution checks, and known limitations.
Do not execute Environment build, fresh-container, baseline, GPU, evaluator, or
real-Agent checks in this skill; name them as pending for
`harbor-task-validator`.

Install the sibling `task-validation` package for shared task-file checks and compiler utilities.
