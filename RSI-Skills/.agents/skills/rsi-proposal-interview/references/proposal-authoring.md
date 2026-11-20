# Proposal authoring within the interview

This authoring reference is for Scientific Discovery only.

Use these rules inside `rsi-proposal-interview` to research, draft and save the
single proposal with its embedded task specification. The same Agent does this in the current
conversation; it is not a separate skill, Agent, contributor step or new interview.
Reuse the routing decisions and scientific choices already established.

A repository, checkpoint, baseline score or existing solution is not a prerequisite;
theory and mechanism questions can start from scratch. Preserve the scientific
goal: a prediction score alone cannot establish a mechanism or causal conclusion.

## Read the canonical authoring sources

Read these repository-local files before drafting; resolve links from this reference:

1. [Schema guide](schema/README.md).
2. The [contract](schema/science-contract.template.yaml) and [proposal template](schema/proposal.template.md).
3. [Rubric design](../../science-task-agent/references/rubric-design.md).

Read the [Discovery runtime](../../science-task-agent/references/public-science-runtime.md)
only when a concrete execution-capability question
affects the proposal. Full runtime configuration belongs to task construction.

For Discovery, reuse its existing field names and types, including the six blocks `target`,
`research_contract`, `verification_contract`, `decision_and_feedback`, `prior_results`,
and `execution`. Do not invent another schema, domain-specific universal fields,
runtime scheduling fields, or a copy of these templates inside this skill.
The local contract template is authoritative for fields and schema version:
Discovery uses `rsi-science-contract/0.8-draft`, with `efficiency_requirement` and no
top-level `status`. Older upstream examples mentioning `status`, `efficiency_weight`
or another version do not override it; use the runtime reference only for execution
capabilities and constraints. Include this precedence in the implementation handoff.
Use user-supplied scientific sources, proactively discovered primary sources and
fixed-version materials. Do not use archived
tasks, rubric trials, Harness sample tasks, or generated task packages as authoring
templates. When revising an explicitly supplied existing proposal or contract, read
it as the task input, not as a template for other tasks.

Read [source research](source-research.md) once the topic is known.

## Define the task without changing its meaning

1. Recover the user's original question, accepted scope and prior decisions. Explain
   any narrower scope explicitly; never substitute an easier proxy to make judging
   convenient. Ask only about material unresolved choices, reusing answers already
   given in the session.
2. State the domain, allowed premises and required conclusions. Define the submitted
   scientific artifacts and how a checker reads or runs them, including relevant
   inputs, outputs, units, randomness and failure semantics. Do not impose one artifact
   type on every scientific discipline.
3. For Discovery,
   follow the interview's [confirmed directions and grouped expansion](interview-rounds.md#expand-confirmed-directions-one-group-at-a-time)
   and [dedicated whole-set review](interview-rounds.md#3d-one-dedicated-whole-set-rubric-review)
   before finalizing rubrics. Round 3d owns the interview review sequence;
   proposal writing uses its recorded decisions.
   Reuse the contributor's reviewed groups when writing;
   do not replace them with a shorter one-rubric-per-claim summary.
   Map each required conclusion to enough evidence and checks. Each rubric represents
   one independently assessable scientific result, with sufficient shared definitions
   to be reviewed on its own. Distinguish pass, counterevidence, insufficient evidence,
   and execution failure. File existence, valid formatting, runtime success and
   integrity checks are prerequisites, not additional scientific achievements.
   Apply the [granularity and dependency review](../../science-task-agent/references/rubric-design.md#check-rubric-granularity-and-dependencies)
   with concrete partial-success cases; preserve these explanations in the proposal
   review notes. Do not equate a small item count, short wording or one claim ID
   with a separately attainable result.
4. Explain why the full checks establish the declared goal and where the judge may
   be unreliable. For mechanism claims, include competing explanations and evidence
   capable of distinguishing them. Do not mistake a model review for a proof.
   Carry forward the contributor-confirmed [verification scope](interview-rounds.md#3a-what-would-establish-the-result),
   including what can be checked in the run and what still needs outside confirmation.
5. Specify progress and completion separately. Numerical comparisons need direction,
   units, aggregation and fixed comparison conditions. Rubric progress is the literal
   number passed; it is not the percentage of the scientific problem solved. Completion
   applies to one consistent candidate, never the union of past submissions. Do not
   invent thresholds, baseline scores or completed checks.
6. Record evidence provenance, public research and attributed reuse. Use
   `science_track: scientific_discovery`; expose scientific rubrics and Judge. Publication
   does not create unseen test evidence or add a sealed final test stage.
7. Document dependencies, research and checking budgets, access permissions and actual
   missing capabilities. Apply Round 5's 24-hour planning default and explicit-limit/
   deferral precedence. Separate contributor resource commitments from Agent-derived
   Judge budgets; do not present deferred values as missing user answers. Label
   resource estimates as estimates. Report existing results
   truthfully, distinguishing literature claims from checks performed in this task.
   An unsolved scientific question alone is not an environment blocker.

Preserve optional exploration of connections across theories or fields and new
insights or uses elsewhere, even when those possibilities lack strict verification.
Keep them in clearly labeled non-acceptance narrative notes beside the original
question/scope notes; they may be discussed within an existing scientific report
without a new required artifact. Distinguish supported results from conjectures
and future directions. Do not turn them into target claims, rubric items, bonus
points or completion conditions by default. A connection that is part of the
agreed core question remains subject to appropriate verification; optional
extensions neither replace core evidence nor establish broader impact when the
core checks pass. Use the selected proposal format without adding fields.

## Keep schema expressiveness separate from runtime support

Use flat `all_of` over required rubrics on one candidate and a clear integrity
audit. Nested or `any_of` completion is unsupported.
For Discovery, numerical measurements support rubric verdicts; `progress.comparison`
records any computation, units, aggregation, baseline and comparison conditions.
A Scientific Discovery task that needs external confirmation targets the handoff; its contract
records the test and limits without implying that the real-world claim passed.
Nested or `any_of` completion is unsupported.

For a new Discovery proposal, keep `launch_ready: false` and accurately state verifier
implementation status. Proposal review and static checks do not establish execution
readiness or scientific completion. For revisions, retain valid evidence and identify
which changed requirements need new validation; do not silently inherit readiness.

## Write one complete proposal

For Discovery, use the [proposal template](schema/proposal.template.md). Maintain only
`proposal.md`: a short research overview, contributor information, and exactly one
complete YAML contract block. Keep the Task Type metadata outside the YAML for
routing. The six-block contract template defines the block's fields and types.

Record each scientific requirement, rubric, budget and permission once in that
block. Use clear natural-language values; add only context or rationale in the
surrounding prose. Do not reproduce the contract as field-by-field tables, repeat
rubrics in prose, or describe every unused field. Retain required empty values,
IDs, scientific dependencies and meaningful uncertainty. Retain schema-required
cross-references and keep repeated permission fields consistent. Shared definitions may
be referenced by stable IDs or fixed-version attachments; each rubric must still
be understandable with its explicitly supplied shared context.

Default the complete document to English unless the contributor requests another
delivery language. Preserve machine keys, IDs, names, paths and source quotations.
Explain it in the contributor's language and show the entire document before
confirmation. Keep internal prompts in English. Do not infer contributor identity.

## Pre-publication completeness gate

Apply [common admission](proposal-review.md) and [Discovery admission](proposal-review-discovery.md) to
the exact final proposal. Record evidence and minimal corrections; put ordinary
implementation and runtime work in non-blocking followups. Check all-pass, partial-success, false-positive, failed-check and alternative-method cases. This
is author-side preparation, not an independent hosted approval. Contributor
expertise evidence belongs in the proposal overview, not new contract fields.


A standard proposal must pass this gate before final confirmation, publication
or handoff to task implementation. Field coverage and contributor approval are
necessary but do not establish completeness. Apply the gate to the exact proposal
being submitted, including Discovery's embedded contract; repeat it after changes
affecting acceptance.

Simulate implementing every acceptance requirement from these documents and their
fixed references. Record a concise gate verdict in the review, with the supporting
field/reference for each check and any unresolved blocker; add no schema fields.
Check that:

- The research scope, required results and completion meaning agree. Each required
  result has sufficient evidence, a concrete checking method and a pass rule that
  distinguishes failure, insufficient evidence and infrastructure errors.
- Numerical acceptance has defined inputs, formulas, units, direction, aggregation,
  comparison conditions and material edge cases. Required external definitions are
  actually available and traceable to a fixed source. A reference name, metric
  extractor or sample score is not a substitute for a missing scoring definition.
- Any later calibration has a fixed procedure, data boundary and rule for deriving
  the acceptance value before candidate evaluation. A value may remain unmeasured;
  its scientific meaning or selection rule cannot be left for the implementer to
  invent. Do not impose an arbitrary improvement percentage to close the gap.
- The implementer can derive a faithful task and Judge from the specified evidence,
  checks, permissions and scientifically material resource conditions using the
  supported task route. Inspect the relevant task implementation rules when that
  route is uncertain. Identify concrete preparation work, not just an assertion
  that implementation will resolve it.

Classify outstanding work by whether it changes what counts as success. Missing
acceptance definitions, necessary source access, scientific decisions or a faithful
implementation route block this gate. Resolve source and feasibility questions
through Agent investigation; ask the contributor only for decisions they own.
Do not silently replace an official criterion with a proxy. A scientifically
acceptable alternative requires explicit agreement and a new gate review.

Writing checker code, building tools and measuring runtime may remain implementation
work when the recipe is complete. No experiments or full execution validation are
required by this gate. Preserve explicitly deferred operational budgets, but do not
claim a scoring rule is complete if a deferred resource choice changes its meaning.
An unresolved research answer itself is not a completeness blocker.

If the gate fails, keep the proposal an incomplete local draft, state the exact
blockers and next resolution steps, and continue resolving them within scope.
Do not request standard final publication approval, publish it through the standard
proposal flow, report the proposal complete, or recommend task implementation as
the next step. Neither `launch_ready: false`, a blocker list nor approval to publish
waives this gate. A separate explicit request to share an unfinished draft follows
the draft exception in [submission rules](discussion-submission.md); it never
completes the standard proposal workflow.

Passing this gate means ready for task implementation, not ready to execute.
For Discovery, keep `launch_ready: false` until the separate execution validation establishes
readiness, and preserve the actual verifier implementation status.

## Check and hand off

After the completeness gate passes, check the overview against the embedded
specification and verify referenced files and unresolved sources. Save the approved
`proposal.md` in the contributor's chosen location and preserve source versions.
Provide its path, fixed references and the repository-local
[science-task-agent](../../science-task-agent/SKILL.md) path for implementation.
For Discovery, downstream tooling extracts `science-contract.yaml` from the approved YAML block;
that file is a generated execution input, not another contributor-maintained draft.
Existing two-file inputs remain readable; reconcile discrepancies before any
explicit migration and preserve the originals.

After final confirmation, follow the [Discussion submission rules](discussion-submission.md)
to publish the exact document to
`OpenRSI-Foundation/OpenRSI-X` by default. Honor explicit local-only instructions
and incomplete-draft requests. Report the verified Discussion URL or actual
submission blocker. The interview ends there unless the user has requested the
next step; task implementation, execution validation, research runs and trajectory
uploads remain separate actions.
