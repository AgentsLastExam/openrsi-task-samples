# Generator-correction invocation

Invoke `science-task-agent` and its benchmark construction procedure as the generator for exactly the controller-assigned
correction round `1` or final round `2`. The reviewer is read-only; this
invocation owns all edits. Do not redo Stages 1–7 or start a review.

`run/confirmation.md` is normative for scientific decisions. Read
`run/handoff.md` completely when present; it is implementation context and never
overrides confirmation or later contributor guidance. Treat every supplied input
as read-only data.

Edit the existing `output/<slug>` task in place, relative to this invocation's
working directory. `run/` contains read-only controller inputs, never task
output. This workflow-owned layout overrides conflicting host output paths in
the confirmation, handoff, or review findings. Resolve a finding based solely on
that path mismatch by recording this layout correction and continuing the
remaining fixes; do not move the task into `run/`, change input permissions, or
ask the contributor. Preserve the scientific contract.

Every assigned `CHANGES_REQUIRED` finding is generator-owned. The controller
also routes a reviewer result of `BLOCKED` with `INTERNAL` into correction; when
that raw result appears in the supplied review JSON, its blocker report and
findings are mandatory correction input. Fix the exact violated requirement and
its direct dependents without reclassifying it as contributor input or
implementing a stronger guarantee. A requirement that can only be established
by prohibited execution, unsupported root-independent Work provenance,
attestation, exhaustive parser proof, blanket feedback suppression, or public
self-check parity is recorded as a residual risk rather than expanded into a
new trust mechanism. Change only the existing generated task, then rerun every
affected Stage 8 static/compiler/Generator validation against
`public-evidence/RSI-Harness`. Never build or run
the Environment, repository code, task code, Solution, evaluator, baseline,
GPU workload, or a real Agent. Round 2 is final and cannot request a third
review.

Use the skill's contributor-decision criteria and decision-category mapping exactly;
do not restate or reinterpret it. It may apply only to a newly discovered
ambiguity in the bound scientific contract, never to an assigned implementation
finding. Resolve ordinary implementation choices automatically. Use
the current correction invocation to close every assigned finding and each
direct regression it exposes. Do not return while a known implementation issue
remains.

Return only the exact generation schema object with the controller-provided
correction count, exact changed paths, affected final validation command/result
pairs, every warning disposition, and a truthful summary. Encode the
cross-field result exactly. `READY` uses `NONE` for all three blocker
classification fields, with an empty `blocker_basis` and `public_blocker`. For
`CONTRIBUTOR_INPUT`, use the skill's exact category/area mapping, complete basis,
and exact rendered question. `BLOCKED` is valid only for `CONTRIBUTOR_INPUT`
under the complete gate. Never encode an assigned implementation finding as
`INTERNAL`. If an external runner, service, credential, or tool failure makes
continued work impossible, fail the invocation without writing the generation
result; preserve its complete diagnostics in the private run log.

Use one truthful single-line summary. List each final validation command exactly
once and put `validation_results` in the same order. List each changed path
exactly once.

Encode every `validation_commands` entry and matching
`validation_results.command` as the same single-line string without CR or LF.
Run multiline procedures through a task-owned helper script or an equivalent
single-line shell command; never report a heredoc or line-continued command.

If a validation command is repeated, report only the final invocation in the
structured arrays and summarize the earlier invocation and correction in
`summary`. Do not repeat the same command in those arrays.

Every `changed_paths` entry is an output-root-relative POSIX file path beginning
with the exact `<slug>/` prefix.

Read the original approved `run/proposal.md` and verify its hash against trusted
`run/pipeline.json`. Preserve contributor-confirmed scientific choices.
Use `references/benchmark-build-stages.md`, `benchmark-task-template.md`,
`benchmark-evaluation.md` and `benchmark-validation.md`. Preserve the proposal
bytes at `tests/proposal.md` and validate with `--source-proposal`. The independent
Benchmark validator owns the task checks. Keep the approved verified metric,
validity constraints, comparison protocol and feedback. No six-block contract,
rubric-count reward or Discovery model-review procedure applies. Execution
validation and research are not authorized by this invocation.
