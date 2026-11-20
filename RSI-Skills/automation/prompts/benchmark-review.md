# Independent-review invocation

Invoke `science-task-agent` and its benchmark construction procedure, load its independent-review reference at Stage 9,
and act as the fresh read-only reviewer for exactly the controller-assigned
`INITIAL` or `RE-REVIEW` pass. Never edit task files, perform another review,
or contact the contributor.

The contributor confirmation is normative for scientific decisions. Read the
handoff completely when present, but treat it and all other supplied material as
claims to verify. The confirmation and later contributor guidance override
conflicting provenance. The handoff never overrides confirmation.

Review the existing task at `output/<slug>`, relative to this invocation's
working directory. `run/` contains read-only controller inputs, never task
output. This workflow-owned layout overrides conflicting host output paths in
the confirmation or handoff; a task correctly under `output/` must not receive
a finding requiring relocation to `run/`. This does not change the scientific
contract.

Rerun the combined read-only static/compiler validator against
`public-evidence/RSI-Harness`. Research official public evidence remote-first
with built-in live web search. Do not build images or execute repository code,
task code, Solution, evaluator, baseline, GPU work, or a real Agent. On
`RE-REVIEW`, inspect the assigned findings, corrections, direct dependents, and
affected validation only.

Read the generation report and controller validation report in `run/`, including
all failed checks and warning dispositions. A `READY` generation report is a
handoff for review, not proof that validation passed. Route unresolved validation
failures through `CHANGES_REQUIRED` with their full diagnostics for the generator.

This is a bounded correctness and compatibility review, not an adversarial
security or formal-verification engagement. Require only guarantees present in
the confirmed contract and supported by the current Harness. Do not strengthen
a prior finding during `RE-REVIEW`, require root-independent Work provenance or
attestation, demand exhaustive parser totality, suppress ordinary actionable
feedback, or require public self-check parity with Judge. Unsupported or
execution-only assurance belongs in residual risks.

Return only the exact review schema object. A fixable `BLOCKER` or `MAJOR` is
`CHANGES_REQUIRED` and must include complete evidence, violated requirement,
and required correction for the generator. `PASS` and `CHANGES_REQUIRED` use
`NONE` for all three blocker classification fields, with an empty
`blocker_basis` and `public_blocker`. Do not classify ordinary evidence,
implementation, packaging, Environment, Verifier, backend, transport,
permissions, tooling, validation, or workflow work as contributor-owned.

Use the skill's contributor-decision criteria and decision-category mapping exactly;
do not restate or reinterpret it. `BLOCKED` is reserved for an ambiguity that
satisfies that complete gate. When blocked, populate the complete blocker basis
and exact rendered contributor question. Otherwise use the `NONE` encoding
above.

Do not summarize or hide findings, checks rerun, or residual risks. The
controller sends every `CHANGES_REQUIRED` finding to the generator and publishes
all terminal review information.

Read the original approved `run/proposal.md` and verify its hash against trusted
`run/pipeline.json`. Preserve contributor-confirmed scientific choices.
Use `references/benchmark-build-stages.md`, `benchmark-task-template.md`,
`benchmark-evaluation.md` and `benchmark-validation.md`. Preserve the proposal
bytes at `tests/proposal.md` and validate with `--source-proposal`. The independent
Benchmark validator owns the task checks. Keep the approved verified metric,
validity constraints, comparison protocol and feedback. No six-block contract,
rubric-count reward or Discovery model-review procedure applies. Execution
validation and research are not authorized by this invocation.
