# Controller result contract

## Contributor gate

Ask the contributor only when every condition below holds:

- The decision concerns the research question, baseline, evaluation/reward,
  editable scope, data access, network access or compute commitment.
- The accepted proposal and eligible feedback do not already answer it.
- Official immutable evidence cannot determine the contributor's intent, or
  materially contradicts the accepted contract.
- At least two reasonable choices would produce materially different task contracts.
- Choosing silently would create meaningful scientific or evaluation risk.

Use defaults for ordinary implementation details. For a contributor-owned decision,
a default is authoritative only when the proposal or eligible feedback adopts it.
When input is needed, ask one consolidated question and return `BLOCKED` with the
applicable `contract_area` and complete `blocker_basis`: proposal gap or contradiction,
evidence gap, two or three material resolutions, one public question and its impact.
In `no_default_reason`, explain why an apparent default lacks contributor authority.

Set the exact structured `decision_category`/`contract_area` pair:
`CONTRIBUTOR_RESEARCH_QUESTION`/`RESEARCH_QUESTION`,
`CONTRIBUTOR_BASELINE`/`BASELINE`,
`CONTRIBUTOR_EVALUATION_REWARD`/`EVALUATION_REWARD`,
`CONTRIBUTOR_ACTION_SPACE`/`ACTION_SPACE`,
`CONTRIBUTOR_DATA_BOUNDARY`/`DATA_BOUNDARY`,
`CONTRIBUTOR_NETWORK_BOUNDARY`/`NETWORK_BOUNDARY`, or
`CONTRIBUTOR_COMPUTE_CONTRACT`/`COMPUTE_CONTRACT`. No other category can use
`CONTRIBUTOR_INPUT`.

## Structured result encoding

Encode the controller-facing blocker fields as one exact combination:

- For `NONE`, use `decision_category: NONE`, `contract_area: NONE`, an empty
  `blocker_basis`, and an empty `public_blocker`.
- For `CONTRIBUTOR_INPUT`, use the exact contributor category/area mapping
  above and the complete basis. Set `public_blocker` to
  `public_question + "\n\nImpact: " + decision_impact`.
- `INTERNAL` is not an assumptions or generation result. Each finishes only as
  `READY` or as a `CONTRIBUTOR_INPUT` blocker meeting the contributor-decision criteria. A runtime unable
  to continue fails the invocation instead of manufacturing a semantic result.

An assumptions or generation `READY`, and a review `PASS` or
`CHANGES_REQUIRED`, use the `NONE` encoding. Assumptions and generation use
`BLOCKED` only for a valid `CONTRIBUTOR_INPUT` result. Independent-review
implementation findings use `CHANGES_REQUIRED`, not `INTERNAL`; the generator
owns their correction.

## Execution feasibility

Contributor approval settles intent, not platform capability. Before `READY`,
establish a supported Work/Judge execution route preserving the approved
contract under the Environment reference. Offer only evidence-backed viable
routes: an approved option, adapter stub, endpoint variable, or promise of
future operator provisioning does not supply a missing backend. For an existing
supported service with a documented access interface, runtime-secret injection
and live validation can remain pending.

Distinguish preparation code from its execution. A static-only stage can plan
preparation and, where writing is allowed, author a complete recipe for an
allowed later build, setup, or validation phase. Missing local outputs alone
do not establish a missing capability. The handoff identifies concrete inputs
or a supported preparation recipe, the phase permitted to execute it, and when
its outputs are needed. Correct ordinary stage-placement mismatches without
reopening scientific choices: do not assign execution to a static-only stage
or defer an output beyond its consumer. Existing packaging, data-visibility,
and execution boundaries still apply.

If no faithful supported route exists after investigation, use the contributor
gate only for a genuine unresolved semantic choice with viable alternatives.
Otherwise fail the invocation without a semantic result, retaining the source
paths, missing capability/interface, and attempted alternatives in its private
diagnostics. Do not invent a contributor question or emit `READY` to defer the
incompatibility to validation.

## Agent-owned resolution

Implementation backend, dependency, transport, packaging, runner aggregation,
permissions, validator environment/tooling, timeout, and workflow choices
remain Agent-owned. During assumptions and generation, every known issue in
those areas is a work item for the current invocation, including findings
discovered by the Generator final review. Continue researching, editing, and
validating until they are resolved; do not return `INTERNAL` or ask the
contributor for implementation guidance. Choose conservative implementation
details and return `READY` with the resolved contract and handoff. If an
external runtime failure or the execution incompatibility above makes continued
work impossible, fail the invocation and preserve its complete diagnostics in
the private workflow log.
