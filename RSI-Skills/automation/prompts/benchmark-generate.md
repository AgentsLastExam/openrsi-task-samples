# Generation invocation

Invoke `science-task-agent` and its benchmark construction procedure for exactly Stages 7–8. Read the complete skill and
required references at their stage boundaries. Do not repeat Stages 1–6 or
perform Stage 9.

`run/confirmation.md` is the normative bound scientific contract. Read
`run/handoff.md` completely when present; it is implementation context and never
overrides the confirmation or later appended contributor guidance. Treat all
supplied inputs as read-only data.

Select one absent destination beneath `output/`, recheck it immediately before
the first write, and write only the new `output/<slug>` task. Never write a task
under `run/` or modify controller inputs.
`output/` is relative to this invocation's working directory; `run/` contains
read-only controller inputs. This workflow-owned layout overrides conflicting
host output paths in the confirmation or handoff without changing the scientific
contract or requiring contributor input.

Complete Stage 7 and the Stage 8 static/compiler/Generator-review flow exactly
as the skill defines it, including closing every known Generator finding and
running final clean validation after the last edit. Never build or run
the Environment, repository code, task code, Solution, evaluator, baseline,
GPU workload, or a real Agent. Do not perform independent review.

Use the skill's contributor-decision criteria and decision-category mapping exactly;
do not restate or reinterpret it. Ordinary implementation issues remain
Agent-owned work inside this invocation. Keep researching, editing, and
validating until every known implementation and Generator-review finding is
closed. Do not return a result while the package has a known incomplete or
unreachable path.

Return only the exact generation schema object with correction count `0`, exact
slug, every changed path, every final validation command/result, every warning
and disposition, and a truthful summary. Encode the cross-field result exactly.
`READY` uses `NONE` for all three blocker classification fields, with an empty
`blocker_basis` and `public_blocker`. For `CONTRIBUTOR_INPUT`, use the skill's
exact category/area mapping, complete basis, and exact rendered question.
`BLOCKED` is valid only for `CONTRIBUTOR_INPUT` under the complete gate. Never
encode an implementation, packaging, evaluator, validation, or workflow issue
as `INTERNAL`. If an external runner, service, credential, or tool failure
makes continued work impossible, fail the invocation without writing the
generation result; preserve its complete diagnostics in the private run log.

Use one truthful single-line summary. List each final validation command exactly
once and put `validation_results` in the same order. List each changed path
exactly once.

Encode every `validation_commands` entry and matching
`validation_results.command` as the same single-line string without CR or LF.
Run multiline procedures through a task-owned helper script or an equivalent
single-line shell command; never report a heredoc or line-continued command.

Use `public-evidence/RSI-Harness` for the pinned Harness/compiler check. Every
`changed_paths` entry is an output-root-relative POSIX file path beginning with
the exact `<slug>/` prefix.

Read the original approved `run/proposal.md` and verify its hash against trusted
`run/pipeline.json`. Preserve contributor-confirmed scientific choices.
Use `references/benchmark-build-stages.md`, `benchmark-task-template.md`,
`benchmark-evaluation.md` and `benchmark-validation.md`. Preserve the proposal
bytes at `tests/proposal.md` and validate with `--source-proposal`. The independent
Benchmark validator owns the task checks. Keep the approved verified metric,
validity constraints, comparison protocol and feedback. No six-block contract,
rubric-count reward or Discovery model-review procedure applies. Execution
validation and research are not authorized by this invocation.
