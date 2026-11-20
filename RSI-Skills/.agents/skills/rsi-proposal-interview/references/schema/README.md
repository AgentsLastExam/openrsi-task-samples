# Science proposal and contract fields

| Task | Proposal entry point | Implementation |
| --- | --- | --- |
| Scientific Discovery | [Science interview](../../SKILL.md), [contract](science-contract.template.yaml) and [proposal template](proposal.template.md) | Science rubric Judge, execution validation and RSI-Harness |
| Science Benchmark | [Science interview](../../SKILL.md) and [Benchmark proposal](benchmark-proposal.template.md) | [Science task agent](../../../science-task-agent/SKILL.md), Benchmark evaluator and validation |
| Deep-learning training or model-training-dominated work | [General proposal agent](../../../proposal-agent/SKILL.md) and its [proposal template](../../../proposal-agent/references/proposal-template.md) | [Harbor task agent](../../../harbor-task-agent/SKILL.md), [Harbor validator](../../../harbor-task-validator/SKILL.md) and RSI-Harness |

The shared [intake definition](../../../task-intake/references/task-types.md)
routes deep-learning training and model-training-dominated tasks to General.
Science permits ordinary scientific fitting and calibration, including agreed
verification refits; record their inputs, parameters and information boundary. The earlier
[training extension](https://github.com/OpenRSI-Foundation/OpenRSI-X/blob/b2d77e75471d344cec31bc243d59df3235eda5fe/science-rsi/schema/history/model-training-extension/README.md)
is historical.

Use the contributor's language for interview questions, explanations and
confirmations. The final proposal, the prose in the contract, and the
Discussion title and body default to English unless the contributor explicitly
requests another delivery language. Preserve keys, IDs, paths and exact source
quotations. Show the complete deliverables in their intended language before
publication. The [proposal authoring rules](../proposal-authoring.md) explain how to maintain one `proposal.md`: a Benchmark table or a Discovery overview with
one complete YAML specification. Each requirement is recorded once; downstream tools extract the
contract rather than asking the contributor to maintain a second file.

## Discovery contract fields

| Block | What it records |
| --- | --- |
| `target` | Problem status, objective type, question, scope, allowed premises and claims. |
| `research_contract` | Starting inputs, permitted changes, deliverables and how the Judge reads them. Starting mode records whether Work starts from a repository, supplied artifacts or scratch. |
| `verification_contract` | Result scope, external follow-up if applicable, Judge ownership and implementation status, adequacy, visibility, evidence policy and per-item requirements. |
| `decision_and_feedback` | Comparison, feedback, and what satisfying the completion rule establishes. |
| `prior_results` | Sources, revisions, scope, assumptions and verification results. Use an empty list if no prior result applies. |
| `execution` | Software and data, access, resources, budgets and launch blockers. |

Scientific Discovery asks for Claim, Optimization or Mixed and uses the
[0.8 contract](science-contract.template.yaml) and its scientific rubric Judge.
New Benchmark proposals use the [Benchmark table](benchmark-proposal.template.md).
Research Question defines the open scientific target and deliverable; Reference
Baseline records appropriate controls and an evaluable starter; Evaluation defines
validity, the scalar metric, direction, protocol, uncertainty and safe feedback;
Workspace separates Work/Judge permissions; Compute Feasibility records resources
and Work/Judge/total time. No six-block YAML or rubric-count reward is used.
Both routes allow public-source research by default and declare Judge access separately.

For Discovery, `launch_ready: true` records execution readiness. It requires a runnable
verification path, validation and an empty blocker list. Historical tasks
retain their original contracts and completed run records.

## Discovery evidence and requirements

Each requirement declares an ID, the claims it supports, required evidence,
the checking method, and a pass rule. Describe which derivations, experiments
or recomputations provide evidence, the applicable tolerances and assumptions,
and how missing or conflicting evidence is handled. Explain the limits of the
checks in `adequacy`, including any model-based assessment. A required check
without a viable implementation belongs in `launch_blockers`.

A submission may be a derivation, program, structure, distribution or
observational record. In `submission.interface`, state how to read or run it,
including inputs, outputs, units, randomness and failure behavior where
applicable. Cite fixed-version attachments for detailed protocols.

Use `evidence_policy` to record source versions, independence, uncertainty,
information boundaries and how evidence is obtained. Bind checks to one
candidate, contract and evidence version. For each prior result, distinguish
what the source reported from what this task has verified. Use `not_evaluated`
when a result has not been checked under this contract.

## Progress and completion

For a numerical comparison, record units, direction, aggregation and matched
conditions. Describe the feedback the selected track returns and specify any
scientifically relevant efficiency requirement in the target and comparison.
For Discovery, use a flat `all_of` across the requirements on one submission. The completion
meaning explains what those checks establish.

Discovery uses rubric counts. Numerical measurements can
support those judgments and are recorded as evidence. For a Scientific Discovery task that requires external confirmation,
the automated checks assess the handoff and the follow-up records what remains
to be tested. When a concrete execution-capability question remains, consult the
[Science runtime reference](../../../science-task-agent/references/public-science-runtime.md)
for supported forms.

The early [schema examples and coverage review](https://github.com/OpenRSI-Foundation/OpenRSI-X/blob/b2d77e75471d344cec31bc243d59df3235eda5fe/science-rsi/schema/coverage.md)
document historical design trials. Start new proposals from the current templates.
