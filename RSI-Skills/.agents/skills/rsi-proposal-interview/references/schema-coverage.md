# Field coverage and decision ownership

Track scope: scientific rubric construction, meta-rubric review and all-pass
completion below apply to Discovery. Benchmark follows Round 3’s metric agreement
and [Benchmark proposal](schema/benchmark-proposal.template.md): validity
requirements, a fixed scalar metric and direction, and no rubric-count reward.
Shared source, confirmation, budget and publication rules apply to both.

For required Scientific Discovery/Benchmark track selection, visibility, exports and feedback,
[the track guide](../../science-task-agent/references/judge-visibility.md) governs.
Adapt contributor-facing text and generated examples to the selected track: do not
promise public rubrics or full feedback for Benchmark. Discovery uses its pinned rubric Judge release; Benchmark uses the General evaluator;
validate a short submission with actual packaging and projected feedback before
research. Publication rules are unchanged.

Internal review map, not a contributor questionnaire. Read the live canonical
template; this table explains how to obtain values, not alternative schema keys.
`[]` means expand every actual entry. Empty optional lists are explained, not
filled with invented records. R0-R6 refer to interview topics, not rigid turns.

Keep optional cross-field connections and possible new uses in clearly labeled
non-acceptance narrative notes beside the proposal's original-question/scope notes.
Do not silently promote them into `target.claims`, verification requirements,
scoring or completion. No new schema field or mandatory artifact is needed.
Connections belonging to the agreed core question still require verification.

## Benchmark field coverage

Use the [Benchmark table](schema/benchmark-proposal.template.md), not the YAML
paths below. Rounds 1–2 cover Research Question and Reference Baseline; Round 3
covers the deliverable, fixed Evaluation, metric/direction, failure semantics and
feedback; Round 4 covers actions and Workspace permissions; Round 5 covers Compute
Feasibility; Round 6 confirms the whole proposal. The same sources, contributor
choices and evidence requirements apply without duplicating them in a contract.

## Discovery field coverage

| Canonical field path | Topic and ownership | Required interpretation |
| --- | --- | --- |
| `schema_version` | R6 Agent | Read the current local template; Discovery 0.8. |
| `task_id` | R6 Agent | Stable appropriate identifier; not the track or a readiness flag. |
| `launch_ready` | R6 Agent | False for a newly authored proposal; confirmed prose is not execution validation. |
| `target.problem_status` | R0 Agent records | Open for both routes; confirm the unresolved target, not a solved/open choice. |
| `target.objective_type` | R1 contributor choice | Ask for claim, optimization or mixed, reusing an explicit answer. Record metric/comparison and any claims in the existing fields. |
| `target.statement` | R0-R1 contributor; Agent researches/drafts | Original scientific aim, why solving it matters and the remaining scientific obstacle; preserve scope and source provenance without inventing novelty. |
| `target.domain_specification` | R1 contributor; Agent formalizes | Objects, conditions, ranges, exclusions and limits; substantive specialization is an explicit choice. |
| `target.allowed_premises[].id` | R1 Agent | Stable reference identifier. |
| `target.allowed_premises[].statement` | R1 contributor; Agent verifies | Givens and applicable tools; never assume the answer or uncertain state existence. |
| `target.claims[].id` | R1 Agent | Stable conclusion identifier. |
| `target.claims[].statement` | R1 contributor; Agent drafts | Required independently meaningful conclusions and legitimate negative answers. |
| `research_contract.starting_point.mode` | R2 Agent from evidence | existing_repository, provided_artifacts or from_scratch; no mandatory repository. |
| `research_contract.starting_point.assets[]` | R2 Agent investigates/proposes; contributor confirms scientific scope | Supplied or proposed materials and selection principle, with versions where known. Reuse confirmed input decisions. Final collection and packaging belong to implementation; a source is not an executed baseline. |
| `research_contract.action_space.allowed` | R4 contributor; Agent drafts | Scientific freedoms and tool/data permissions; revisit routing if the shared intake training boundary is crossed. |
| `research_contract.action_space.immutable[]` | R4 Agent from confirmed boundary | Fixed task contract and task-owned assets; no invented scientific restrictions. |
| `research_contract.submission.artifacts[]` | R3/R4 Agent proposes; contributor confirms | Actual results and supporting evidence; an external-confirmation handoff includes a concrete candidate and usable test protocol. Reuse prior answers. |
| `research_contract.submission.interface` | R4 Agent with material choices confirmed | Reading/run procedure, relevant inputs/outputs, units, randomness and failures; fixed attachments permitted. |
| `verification_contract.result_scope` and `follow_up` | R3 Agent investigates/proposes; contributor confirms on every route | Direct in-run verification, or Scientific Discovery handoff with outside test, controls, observations, support/refutation conditions and pending conclusion. Benchmark needs direct verification; narrowing scope or changing route requires confirmation. |
| `verification_contract.owner` | R3 Agent | Task-author responsibility for fixed rules; not model identity or a person to invent. |
| `verification_contract.implementation_status` | R3/R6 Agent from evidence | Actual implementation state; a reused runtime does not validate new requirements. |
| `verification_contract.adequacy` | R3 Agent; contributor reviews science | Why the combined evidence checks suffice for the scoped target; could every check pass while the central question remains unanswered? Record coverage, misleading-pass risks and model-review limits. |
| `verification_contract.visibility.specification` | R3 route policy | Full scientific specification. |
| `verification_contract.visibility.verifier_code` | R3 route policy | Full Judge implementation. |
| `verification_contract.visibility.test_instances` | R3 route policy | Full evaluation instances. |
| `verification_contract.visibility.reference_answers_and_evidence` | R3 route policy | Full evaluation references and evidence. |
| `verification_contract.visibility.feedback` | R3 route policy | Full per-rubric feedback. |
| `verification_contract.evidence_policy.quality` | R3 Agent; contributor reviews | Provenance, versions, uncertainty, bias, dependence and conflicting evidence. |
| `verification_contract.evidence_policy.information_boundary` | R3/R4 contributor; Agent drafts | Permitted information, reuse and cutoff when relevant; no grant of unconfirmed access. |
| `verification_contract.evidence_policy.acquisition` | R2/R3 Agent from evidence | Where evidence exists, automatic access/generation and actual missing capabilities. |
| `verification_contract.requirements[].id` | R3 Agent | Stable check ID; no fixed count. |
| `verification_contract.requirements[].claim_supported[]` | R3 Agent | References to actual target claims; coverage in both directions. |
| `verification_contract.requirements[].evidence_required[]` | R3 scientific choice; Agent drafts | Scientific result plus necessary evidence, not just files. |
| `verification_contract.requirements[].method` | R3 Agent; adequacy reviewed | Concrete planned/implemented checking method and versions; mark implementation gaps. |
| `verification_contract.requirements[].pass_rule` | R3 contributor; Agent formalizes | Fixed scope, uncertainty and pass/contradiction/insufficient conditions; no ad hoc thresholds. |
| `decision_and_feedback.progress.comparison` | R3 contributor; Agent formalizes | Literal rubric count or properly defined metric; direction, units, aggregation, comparability; disclose runtime limits. |
| `decision_and_feedback.progress.feedback` | R3 contributor boundary; Agent drafts | Per-result scientific feedback and separate execution failures; no fake zero from a failed call. |
| `decision_and_feedback.progress.efficiency_requirement` | R3 contributor aim; Agent proposes | Quoted Yes/No; no speed bonus by assumption, resource limits still matter. |
| `decision_and_feedback.completion.rule` | R3 contributor meaning; Agent encodes | Flat all_of with all rubric IDs; do not pretend other schema-expressible forms are implemented. |
| `decision_and_feedback.completion.meaning` | R3 contributor; Agent drafts | Exactly what one coherent all-pass candidate establishes; no extra hidden gate or historical union. |
| `prior_results[].id` | R2 Agent | Reference identifier; allow empty list when appropriate. |
| `prior_results[].source` | R2 source evidence | Actual paper/code/artifact reference; no made-up baseline. |
| `prior_results[].revision` | R2 Agent verifies | Fixed source revision and asset binding, or accurately disclosed missing version. |
| `prior_results[].scope` | R2 scientific/source evidence | What the prior result actually covers under comparable conditions. |
| `prior_results[].assumptions` | R2 Agent verifies | Limits and assumptions; do not automatically adopt them as task premises. |
| `prior_results[].verification_results[].requirement` | R2 then R3 Agent links | Actual current requirement ID, revisited after requirements are drafted. |
| `prior_results[].verification_results[].status` | R2/R6 evidence only | not_evaluated unless the relevant actual check exists; no inherited pass from another contract. |
| `prior_results[].verification_results[].basis` | R2 evidence only | Published claim versus this task's actual verification. |
| `prior_results[].verification_results[].evidence` | R2 evidence only | Traceable artifact/check record or honest absence. |
| `execution.environment` | R5 Agent inspects/drafts | Necessary tools, data, automatic Judge and versions; intended differs from validated. |
| `execution.access` | R4 Agent and contributor | Scientific Discovery permits public literature by default; Benchmark Work permits public-source research by default while evaluator code, reserved tests and reference answers remain hidden. Record Judge and service access separately. |
| `execution.budgets` | Contributor-confirmed resource limits; Agent-derived configuration | Follow [resource planning](resource-planning.md) for confirmation and deferrals and [Science resource policy](../../science-task-agent/references/resource-policy.md) for construction. Record these in the existing budget fields; execution validation binds the platform. |
| `execution.launch_blockers[]` | R5/R6 Agent from actual gaps | Missing task decisions/dependencies/evidence access/checking capability; not the unsolved scientific answer itself. |

## Final checks across fields

Field coverage is not sufficient for publication. Apply the mandatory
[pre-publication completeness gate](proposal-authoring.md#pre-publication-completeness-gate)
to distinguish missing acceptance definitions from remaining implementation work.
`launch_ready: false` records execution readiness; it does not authorize publishing
an incomplete proposal through the standard flow.

Every target conclusion must be checked, and every counted result must contribute
to the confirmed target. A matching ID list is insufficient: explain why the
whole set establishes the declared scientific solution and disclose any gap.
Do not enforce one claim per criterion if several checks
legitimately support one claim. Check all IDs and list entries, budget meanings,
sources, shared definitions, evidence access and automatic availability.

For each task-defining value, distinguish a contributor decision, a verified fact
or a visibly proposed choice. A missing field is not permission to invent it.
Review draft scope against the original question: model choice, domain endpoints,
precision, extra mandatory outputs and negative-answer policy are common places
where the question changes accidentally.

Do not demand a formal theorem verifier for all science, but do not equate an
LLM verdict with proof. Unsupported runtime features remain explicit gaps.
Protocol coverage, static checks and final contributor approval never establish
execution readiness or a solved scientific problem.
