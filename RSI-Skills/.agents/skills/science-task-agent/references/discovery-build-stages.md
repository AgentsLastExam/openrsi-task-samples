# Discovery task construction stages

Use this complete sequence for Discovery. Load the linked technical references
when the stage needs them; the other route's workflow is not required.

## Working boundaries

Work remote-first, pin official evidence to immutable revisions, and distinguish
reported results from reproduced measurements. During source preparation, inspect
code and prepare complete recipes without executing untrusted code, installs,
project tests, task images, Solution or evaluator. Environment build and runtime
checks belong to the selected execution validator.

Keep concise records of confirmed decisions, verified evidence, proposed
implementation details and unresolved issues. Ordinary packaging and tool choices
belong to the Agent. Use the shared [controller contract](../../harbor-task-agent/references/controller-contract.md)
for when contributor input is necessary, feasibility and structured result fields.
An operational failure ends the invocation with private diagnostics; it is not
an invented scientific question or an `INTERNAL` semantic result.

Stages 1–6 produce the controller-bound implementation plan and write no task
files. A `READY` plan continues to Stage 7 in the controller's separate invocation;
it needs no additional contributor confirmation. Before every write, verify the
exact destination is absent or explicitly authorized for replacement.

## Stage 1 — establish the scientific task

Read the approved source completely and preserve its bytes. Record its question,
assumptions, input scope, candidate deliverable, evidence, verification, completion
meaning, allowed changes, access permissions and resource decisions. Use the
selected route's proposal format and scoring contract. A scientific problem may
start from a question, supplied assets or a repository. Unmeasured cost and
unreproduced published results remain labeled as such.

## Stage 2 — verify the selected starting material

For actual repositories, follow [repository research](../../harbor-task-agent/references/repository-research.md)
to resolve refs and trace entrypoints, dependencies, data and reported results.
For other starts, inspect the actual sources and assets without inventing a
repository or a baseline. Keep initial candidate assets distinct from published
scientific priors. A nearby result with different conditions is context, not a
matched comparison. Record material contradictions for Stage 6.

## Stage 3 — fix the Environment-to-Verifier interface

Fix an absolute WORKDIR other than `/`, starting assets, editable/prohibited
paths, complete on-disk candidate, evaluator entrypoint, dependencies, build
inputs, resource requirements and separate Work/Judge network policies. Keep
Environment, evaluator and Solution as separate decisions. Use the selected
route's visibility and candidate rules.

After every build/install/init operation that writes WORKDIR, account for generated,
ignored, untracked, compiled, cache and log files. The untouched post-build state
must satisfy the same scope/integrity gate as later candidates. Use the normal
root Work identity unless the approved workflow requires another identity; verify
its HOME, WORKDIR access and image account when overridden. Keep trusted evaluator
policy outside candidate-controlled paths.

Candidate-producing search, fitting or optimization belongs in Work and produces
the submitted artifact. Judge-side candidate production requires an explicit
contributor decision covering its irreducible need, full per-submission cost,
iteration impact and validation cost. Missing starter assets or a convenient
configuration-only interface do not establish that exception.

Use [environment design](../../harbor-task-agent/references/environment-design.md)
for concrete image, dependency, mount and provider mechanics. The selected Science
route defines the scientific starting state, visibility and budget. Read
[sandbox design](../../harbor-task-agent/references/sandbox-design.md) only if
child containers are actually required. A complete Dockerfile is the default;
a prebuilt image needs approval of that exact real image. Preserve provenance,
access and redistribution rights; keep credentials out of the package.

## Stage 4 — implement the selected evaluation

Use [Discovery implementation](discovery-implementation.md) and
[Judge requirements](public-science-runtime.md#judge-requirements). The rubric
Judge owns scientific verdicts and pass-count reward; checkers supply evidence.

Use the clean task image and task-owned `tests/`; there is no separate
Verifier image or `tests/Dockerfile`. Write one exclusive final reward only after
complete evaluation. Judge infrastructure failure, a Judge deadline or an
incomplete evaluation leaves no reward. For Discovery, a checker failure or
incomplete calculation is evidence for the rubric reviewer, not an automatic
veto or zero score; the LLM applies the agreed scientific evidence rules.
Preserve all scientific conditions and accepted proof routes; never add an
undeclared acceptance requirement.

## Stage 5 — derive resource configuration

Follow the shared [Science resource policy](resource-policy.md). Reuse confirmed
limits and explicit deferrals. Derive phase deadlines, concurrency and margin;
record estimates separately from measurements. Task generation selects portable
requirements; execution validation selects the actual host/scheduler.

## Stage 6 — bind the implementation plan

Record source identity and scientific scope; initial candidate and prior-result
status; Environment-to-Verifier interface; editable/prohibited paths; input and
network boundaries; fixed evaluation, reward and failure behavior; complete
candidate-producing compute; resources, timeouts, storage and provider needs;
exact image/build plan and absent destination; rejected material alternatives;
and checks that remain for execution validation. Keep this handoff to decisions
and supporting evidence, excluding raw chat, private reasoning and execution logs.
Bind rubrics, checkers, evidence routes and audit/review deadlines.

Assign every required execution check an owning validation stage, procedure,
inputs and expected observation in the existing coverage/handoff. Source preparation
cannot perform those checks or drop them. A check that cannot be implemented is a
launch blocker; an implemented but unrun check remains pending. Use the shared
[controller contract](../../harbor-task-agent/references/controller-contract.md)
for contributor decisions and result encoding, preserving explicit scientific choices.
A supported automatic verification route is required; a promise of an unimplemented
backend cannot establish readiness.

## Stage 7 — generate the task

Read the controller-bound plan completely. The latest contributor-confirmed
source remains authoritative. Generate the task using the
[Discovery task template](science-task-template.md) at the checked destination.
Use a lowercase, hyphen-separated GitHub-safe directory name of at most 63 bytes,
`rsi/<directory>`, `category = "Science"` and the discipline subcategory, with the
supported Harness schema. Every literal `/tests/...` path
must resolve. Keep every regular file at or below 100 MiB for ordinary Git
publication; larger assets need deterministic native-format shards and matching
readers that preserve their exact content and evaluation semantics. Do not use
Git LFS or invent images, assets, credentials, measurements or runners.

`solution/solve.sh` idempotently materializes the agreed initial candidate or
reference from Environment assets. It does not train, evaluate, read `/tests`,
submit or write reward. The starter is not a claim of scientific success.
Use the selected route's README run options, operator/auditor packaging and final
scientific re-verification handoff. Science does not create `OVER_BUDGET.flag`.

## Stage 8 — static validation and Generator final review

Run this skill's `scripts/validate_task.py`, adding `--source-contract`
when the approved source is available.
With a known Harness checkout, include `--harness-root` in that same command;
otherwise report compiler validation pending. Complete read-only preflight first.
Do not run a separate static-only command before the combined command.

Fix mechanical errors and rerun after concrete repairs. Perform one Generator
final review against the selected route's scientific and implementation checks,
complete its fixes, inspect changed paths and direct dependents, and run final
clean validation. Warnings need evidence-backed disposition, not automatic rejection.
Known implementation defects remain Agent-owned work. Static success does not prove
buildability, scientific correctness or execution readiness. Keep environment,
GPU, baseline, evaluator and real-Agent checks pending for execution validation.
Use [Science validation](discovery-validation.md) for findings and review checks.

## Stage 9 — independent review and handoff

Give one fresh read-only reviewer the confirmed source and implementation plan,
exact task, verified sources, Harness evidence and static results. It verifies
claims independently without editing files, contacting the contributor or running
the task. The generator owns corrections. Apply the shared
[independent review](../../harbor-task-agent/references/task-review-protocol.md)
procedure and structured report with [Science package review](discovery-validation.md#shared-package-review)
and the selected route's scientific checks.
Source evidence is conditional on the task's actual starting material.

Retain one initial review, one targeted re-review and at most two correction
rounds. Use the existing [final-correction verification](discovery-implementation.md#stage-9-independent-review)
within the controller's supported slots; this does not authorize an open-ended review loop.
Missing review remains pending; do not claim independent approval of unreviewed changes.

Handoff includes the destination/tree, sources, Environment/evaluator/Solution,
resources, exact validation and review outcomes, correction count, pending execution
checks and known limitations. Passing static checks or completing a run does not
itself establish the scientific result. Hand the selected route's validation
procedure to the execution validator; this handoff does not authorize research.
