# Scientific Discovery interview rounds

Use after the route choice and Discovery onboarding. Rounds are topics, not a
fixed turn count. Follow the shared conversation, publication and resource rules.

## Round 0: original question and sources

If an article, proposal or source is already provided, read it and summarize
the relevant original question. Ask only what is ambiguous. Preserve exact
source/revision information when available. Sources need not be repositories. Once the topic is known, apply the
[proposal review policy](proposal-review.md): reuse or request contributor-provided
identity and relevant expertise sources, then investigate them yourself. Do not
invent or scrape an email, demand an ML baseline for theory, or recite a checklist.

Once the topic is clear, proactively search for and read relevant primary sources,
including work not supplied by the contributor. Briefly explain the source-backed
understanding and ask them to check material interpretations or missing context.
Do not delay the first question to search for an unspecified topic; do not ask
permission for ordinary public-source lookup.

Do not turn a broad idea into an arbitrarily specified benchmark here. If it is
too broad, explain the actual unresolved choice, offer concrete alternatives
when helpful, and let the contributor choose the scientific scope.

## Round 1: target, domain and premises

Establish scientific value and difficulty before selecting a metric. For this route, explain what remains unknown and what progress would establish.
Invite the contributor's own view before proposing a target or a list of choices;
do not demand novelty slogans or numerical difficulty scores. Reuse explanations
already supplied in Round 0.

Example: "What specific question in this area do you think is most worth solving, and where are current approaches stuck?"

Use their reasoning and inspected sources to formulate the target together.
If they are unsure, offer grounded possibilities rather than insisting on an answer.

When the reason this question matters is not yet clear, ask: "What further research
could this result enable, or what bottleneck could it remove?" Relate the answer
to specific questions or limitations and check material claims against sources.
A foundational result, clearer mechanism or well-supported negative answer can
also establish scientific value; downstream applications are not required.
Reuse an existing explanation rather than asking again. Record the rationale in
the proposal overview; possible follow-on research is not an extra deliverable.

If the contributor offers several directions or a broad theme, use the sources
and their priorities to compare concrete questions and identify which is most
valuable to pursue. Do not equate "most important" with an arbitrary popularity
ranking or a smaller problem that is easier to score. As a question takes shape,
bring in Round 3 immediately: discuss what result would settle it and draft its
verification alongside it. Refine both as the contributor clarifies the science.

When the contributor requests task breakdown or the boundary between independent
questions remains unresolved, distinguish results within one scientific target,
questions that could become separate proposals, and computational work units.
Keeping a combined target is valid. For a proposed split, explain what each part
would establish and what it would leave unanswered, including any joint conclusion.
Reuse settled scope choices; a material boundary change needs contributor confirmation.
Discussing a decomposition does not authorize creating or publishing multiple
proposals. Do not add a routine splitting question or prescribe a research method.

For Scientific Discovery, ask which kind of result the contributor wants, unless
already explicitly answered:

> Which best describes the goal: establish or test a scientific conclusion (Claim), improve a measurable result (Optimization), or do both (Mixed)?

Record the answer in `target.objective_type` as `claim`, `optimization` or `mixed`.
Prediction is mixed when it combines a performance objective with substantive
claims; predicting alone does not determine the type. Numerical evidence for a
claim does not by itself make the goal optimization.
For optimization, agree on the metric, direction, units, fixed comparison
conditions and meaningful acceptance criteria; for mixed, also specify the claims.
For Discovery, keep these in the existing target, verification and progress fields.

Determine the subject, conditions,
relevant regimes and exclusions without silently adding them. For a proposed
specialization, state what it would and would not answer.

Example: "The question currently covers glasses in general. If we choose a particular particle model, the conclusion will apply only to that model. Which scope do you want?"

Ask which conclusions must be established, allowing supported negative answers
where appropriate. Draft the claim list yourself from the answer and get the
substantive scope confirmed. Do not make the contributor invent IDs or rubrics.
For Discovery, first show the broad scientific directions and what each would establish; get
the contributor's confirmation before expanding them into detailed rubrics in
Round 3b. Reuse explicit prior confirmation of the same scope.

Example: "I have grouped the question into the following research directions and described what each would establish. Does this scope match your intent? Once we agree, we can work through the results and checks for each direction."

When relevant to the contributor's idea, leave space to discuss connections across
theories or fields and new insights or uses those connections might enable. They
may remain exploratory without strict verification. Preserve them as explicitly
optional research directions, separate from the required claim list; do not force
this discussion on every task or let it displace the main question and its checks.

Separate givens from hypotheses that must be checked. A conventional unit or
notation can be chosen and disclosed by the Agent; a physical model, condition
on a phase, precision demand or temperature restriction is not mere notation.
Evidence useful to an explanation does not automatically become an additional
mandatory full-domain scientific output. Keep uncertainty about a result out
of the list of allowed premises.

## Round 2: starting point and prior evidence

Use prior work to check the claimed difficulty and result status. For this route, if the result is already established, discuss the remaining
question without inventing a new target. Known results may serve as controls or
starting points, but reproducing an established answer alone is not an eligible target.

Ask what the researcher actually receives: existing code, materials, data,
derivations or nothing beyond the question. Inspect accessible sources and
versions yourself. Choose `existing_repository`, `provided_artifacts` or
`from_scratch` based on the actual starting point, not the presence of citations.

Identify the data, literature and context needed to pose and investigate the
question. Investigate available sources and access restrictions yourself; ask
the contributor only for missing scientific context or material permissions.
Present the proposed input scope and selection principle, including any missing
context that could change the task, for their scientific confirmation. Reuse
already supplied decisions. Record the agreed scope and credible sources.
Downloading, storage placement, exact data volume and final input packaging belong to task implementation and
later input assembly, not contributor intake. Escalate only a resource or
availability issue that changes scientific feasibility or the agreed scope.

Also explain the paper-access arrangement during this input discussion:

"We'll identify which papers the research Agent may read and any access or use
restrictions. Discovery can retrieve permitted public sources; the implementation
Agent supplies authorized copies or excerpts when needed. You don't need to choose a
download location or share account credentials."

Investigate source access and copying/use permissions; ask the contributor only
about unresolved authorization or scientific selection choices. Access through a
personal or institutional account does not by itself establish permission to
redistribute a paper in a task. Record permitted Work literature separately from
private evaluation references in the existing assets and access text. If an
essential paper cannot be accessed under the selected route, resolve access
or agree on a suitable substitute before promising a feasible task. Actual
acquisition and storage remain implementation work.

Example: "What materials should the research agent start with? It is fine to start without existing code or a known answer."

Identify previous results relevant to the confirmed target. For each, separate
what the source reports, its scope and assumptions, and what this task has
actually checked. Unchecked results are `not_evaluated`, never invented passes
or scores. An empty `prior_results` is allowed. Do not require a human baseline
or checkpoint for every science question.

Use web research to check the state of the question and look for counterevidence
as well as supporting work. Show the relevant source links, their scope and what
remains unknown before asking for the contributor's cross-check. Their agreement
does not turn a literature result into a locally evaluated result.

Example: "This paper supports A under these conditions, and another identifies a limit to B. I think your question still needs to explain C. Is that accurate? Have I missed any important work?"

If a supplied document contains unconfirmed claims or old task decisions,
retain its provenance and ask only about material adoption decisions. A user
who explicitly says to retain a specified scope has answered that decision;
do not repeatedly demand confirmation of every number.

## Round 3: evidence, verification, progress and completion

Discovery exposes its scientific rubrics and Judge implementation.


Work through these subtopics across short replies alongside target formulation.
Verification design is a main part of the conversation, not a final checklist
after selecting a topic. The Agent should turn the discussion into a concrete
account of required results, supporting evidence, checking methods and the
conditions under which the scientific question can be considered resolved.

Apply these checks to the agreed core question. Optional broader connections and
future uses do not become rubric items, bonus points, required deliverables or
completion blockers merely because they were discussed. Clearly distinguish
supported results, conjectures and possible future directions in the proposal.
If a connection or transfer is itself necessary to answer the agreed question,
keep it in the verified target; do not relabel a difficult core requirement as
optional to avoid checking it. Broader ambitions alone do not establish an answer.

### 3a. What would establish the result?

Start with the intended output before defining its evaluation. Reuse the selected
objective type; do not ask the contributor to select it again. If the deliverable
and what it should establish are already explicitly confirmed, carry them forward
without repeating the explanation or confirmation. Otherwise, briefly explain the
typical output for that type in the contributor's language:

- **Claim:** A scientific argument with evidence for each claim, such as a
  derivation, proof, computation or data analysis.
- **Optimization:** An evaluable candidate artifact and verifiable performance
  results, such as a construction, algorithm or computational implementation.
  A self-reported score alone is not the deliverable.
- **Mixed:** An evaluable result together with evidence for the associated
  scientific claims. For a prediction task, this can mean forecasts and their
  evaluation, with evidence about the information boundary and reproducibility.
  Mixed is not limited to prediction tasks.

After this brief explanation, invite the contributor to describe the result they
want before suggesting a concrete deliverable, unless they have already done so.
These are examples of scientific content, not mandatory file formats.

Example: "For this Claim task, the output is an argument supported by evidence. For your question, what would you want to receive, and what would count as meaningful progress?"

Turn their answer and the inspected sources into a concrete deliverable, necessary
evidence and meaning of completion for confirmation, not an assumed answer to
the research problem. Reuse clear decisions without asking for confirmation again.

For Optimization, name the proposed artifact and performance measure; for Mixed,
name both the evaluable result and the scientific claims it should support.
If the contributor is unsure, offer concrete alternatives rather than repeating
an open-ended output question.

From that output and inspected sources, propose whether computation, proof or
available data can verify the intended conclusion in the run. Identify any need
for new wet-lab experiments, physical-device tests or observations, and ask the
contributor to confirm or correct the assessment. Discuss unresolved scientific
choices in short exchanges; checker design remains Agent work.

Example: "I propose [deliverable] with [evidence]. These checks would establish [scoped conclusion]; [outside test, if needed] would still be needed for [remaining claim]. Does that match the result you want?"

For a mechanism claim, fix the comparison scope and the evidence needed to
distinguish explanations. Do not demand a particular theory wins, an unrelated
measurement, a formal proof or prospective experiment without a target basis.
Evidence acquisition must be automatic during research; a future human
experiment cannot be presented as an available automatic checker.

Use the least costly check that can support the intended claim. Explain the
environment's scope and the limits of simulation-to-reality transfer. A successful
program or LLM verdict alone does not establish that the evidence is sufficient.

- If the agreed conclusion is checkable in the run, record `result_scope: direct`
  and the result, supporting evidence and checking method. A proof or computation
  need not require an experiment or a universal formal proof checker.
- If outside confirmation is essential, Scientific Discovery may
  target a directly reviewable handoff: a concrete candidate, its supporting
  evidence and a protocol specifying the test, controls, observations and what
  would support or refute the claim. Confirm this scoped completion with the
  contributor; record `result_scope: external_confirmation` and `follow_up`.
  Passing establishes handoff readiness, while the external conclusion stays
  pending. A hypothesis and a generic suggestion to experiment are insufficient.
Record these decisions in the existing submission, verification and completion
fields. Discuss verification costs with the resource estimates in Round 5;
Contributor agreement does not replace source checks or execution validation.

### 3b. How will the evidence be checked?

If their judgment about credible evidence and misleading success is still unclear,
invite it before drafting assessment conditions:
"How would you judge whether this result is convincing? What might look successful
but still fail to answer the question?" Use their input in the rubric draft.
If they are unsure, suggest evidence standards grounded in the question and sources;
do not require them to design a verifier. Continue with the rubric rounds below.

Before drafting the first concrete group, present the full
[contributor rubric guidance](rubric-guidance.md) once in their language.
Introduce it here, not during the initial onboarding. Semantic scientific
criteria are valid; do not force every rubric into a numerical cutoff or code
check. The existing pass-count scoring and pass/fail/unresolved meanings remain
unchanged. Use the guidance to explain actual choices, not to quiz the contributor.

#### Expand confirmed directions one group at a time

Refine rubrics here, within the proposal interview, before handing the proposal
to task implementation. Follow this contributor-facing sequence:

1. Check that the contributor has confirmed the broad directions from Round 1
   and the deliverable, necessary evidence and completion meaning from Round 3a.
   If a material choice is still open, show the concise overview and resolve it
   first; do not treat silence or
   an Agent-generated draft as confirmation. Reuse explicit answers already given.
2. Work backwards from the agreed deliverable: identify the scientific results
   and evidence it must contain, then draft rubrics for those results. Present
   one manageable group at a time, showing its parent direction and,
   for each proposed item, the result, needed evidence and what counts as passing
   in plain language. Ask for feedback on the group, incorporate corrections,
   then continue to the next group. Allow group-level or explicit batch approval;
   do not require a separate yes/no for every row. The Agent drafts the details.
3. Once all directions have been expanded, carry the assembled set and agreed
   progress/completion meaning into the dedicated Round 3d review. Reuse the
   contributor's answers; do not start a second whole-set review here.

Example: "For the direction we just agreed on, here are the proposed results, the evidence for each, and what would count as a pass. Does this division make sense? Is anything missing or better evaluated together?"

Use as many exchanges as the content needs. Do not shorten or omit items merely
to fit the whole set into one reply, or fill a fixed item quota. One broad claim can map to several
rubrics, and a result that is already indivisible may remain one item. These
groups organize the conversation, not nested scoring or new schema fields.
Keep each item within the confirmed scientific scope; a newly proposed direction
or material change to the evidence standard needs contributor review before
adoption. Decompose required results, not a prescribed research method.

The Agent proposes actual checking methods and their limitations, sources,
versions, uncertainty handling and failure semantics. The contributor reviews
scientific adequacy, not API names. Model review is fallible; a model's confidence
or a successful program exit is not scientific evidence.

Use the [separate-credit policy](../../science-task-agent/references/rubric-design.md#prefer-separately-creditable-results)
when proposing the set: for multi-direction tasks, consider 10 or more items
as a reference, never a quota. Explain why independent passes expose partial
progress; show your proposed results rather than asking the contributor for a
number. If the set is much smaller, recheck for hidden mergers and explain the
scientific reason for retaining it. Present consequential A-only/B-unresolved
cases before final confirmation, including the lost credit under any proposed
whole-result aggregation. A broad direction approval is not a merger approval.

Translate the confirmed conclusions into atomic requirements with all five
fields: ID, supported claims, needed evidence, method, pass rule. Review each
for hidden conjunctions: if one independent result is established while another
is unknown, should the first still pass? Shared definitions make each review
self-contained without repeating the whole target as every item's condition.
Do not split derived restatements or arbitrary grid points for more points.
Apply the [granularity and dependency review](../../science-task-agent/references/rubric-design.md#check-rubric-granularity-and-dependencies):
show concrete partial-success cases and name genuinely necessary premises.
Record the reasoning in proposal review notes for the implementer; do not ask the
contributor to fill another form. An unresolved independent result must not block
an established one; an unproved premise that it truly needs still does.

Example: "I propose these results and checks for deciding whether the question has been answered. Which are essential, and what would you change?"

### 3c. How should progress and completion be reported?

For rubric counting, propose the literal number of scientific items passed;
it is not a percentage solved. Show the concrete draft items and their meaning
before asking about this choice. For a quantitative target, clarify the metric's
meaning, units, direction, aggregation and comparison conditions; do not infer
these from a familiar metric name or invent a baseline/precision threshold.

Discovery uses rubric-count scoring. Numerical measurements
are evidence for the scientific criteria, with computation and comparison rules
recorded where relevant. All required rubrics apply to one coherent submission.
For an external-confirmation Scientific Discovery task, passing all scoped rubrics establishes
readiness for follow-up only.

Discovery receives per-item explanations.

### 3d. One dedicated whole-set rubric review

After the full rubric set and its completion meaning have been drafted with the
contributor, hold one distinct whole-set review. Apply the principles and
[meta-review methods](rubric-guidance.md#meta-rubric-review-methods) to find gaps
across items and remaining defects, reusing the group discussions from Round 3b.
Do not repeat resolved questions or invent new scoring requirements.

Report findings together: affected items, scientific consequences and proposed
corrections. Briefly show the Reconstruction result-to-rubric mapping and any
missing or unjustified requirements, even when it finds no defect. Start from
the agreed deliverable and necessary evidence, independently of the rubric
wording: would a sufficient deliverable pass, and would all passes on one
candidate establish the agreed result?
Distinguish supported defects from uncertain concerns, hypothetical
probes and untested empirical agreement. If no issues are found, say so. Ask which
changes the contributor wants to adopt, adjust or decline; a batch decision is
sufficient, and discussion may span several replies within this one round.

Apply their decisions and record edits and retained concerns in the existing review
notes. Do not rerun this whole-set review after edits, regardless of their extent
or which suggestions were accepted. Reuse explicit decisions without reconfirming.

Pre-publication completeness checks, hosted admission, task implementation review
and execution validation retain their separate purposes. They are not another
iteration of this interview review, and declining a suggestion does not itself
establish that a later admission or validation requirement is satisfied.

## Round 4: research freedom, deliverables and access

Reuse the deliverable and evidence agreed in Round 3a; do not ask for them again.
Draft what can change and what remains fixed from the confirmed question, asking
only about unresolved boundaries or submission details. The artifact should be
the actual scientific result: a theory, construction, structure, algorithm, dataset or
other justified output, not a compulsory prediction service or file convention.

Example: "Within this scope, what may the research agent change, and what must remain fixed?"

Draft the reading/execution interface with inputs, outputs, units, randomness
and failure behavior where applicable. File names and parser implementation
are Agent choices; scientifically meaningful measurements are contributor
decisions. Clarify which evidence must accompany the artifact. Do not require
code from a purely theoretical result just to satisfy a generic example.

Scientific Discovery permits unrestricted public-source research and attributed
reuse by default. Do not routinely ask for a search-topic boundary, whitelist or
date cutoff. Clarify only concrete access issues or explicit restrictions. Keep
Judge access separate; record private-data and paid-service permissions. Finding
an existing answer must be reported honestly, not presented as an independent new
result. Do not ask the contributor to approve standard anti-cheating rules; task
authoring includes disclosed tampering/fabrication rules in Work instructions.

If the permitted actions cross the shared intake training boundary, revisit
routing question 2. Ordinary scientific fitting and calibration stay within
Science; record the data and parameters used, including any agreed Judge refit.

## Round 5: environment and budgets

Read [resource planning](resource-planning.md). Discovery has no universal research
ceiling; every run still needs a confirmed budget. Confirm the contributor's
resource commitment and preserve the agreed scientific results. Task construction
handles internal scheduling and runtime configuration.

## Round 6: preflight, review, save and submit

Lead the review with the problem's value and remaining obstacle, the agreed
input scope, deliverables and conclusions, and why the evidence and checks
establish the scoped result. For an external-confirmation handoff, identify the
remaining outside test and the conclusion that remains pending.
For Discovery, use the existing target, adequacy and completion-meaning fields.
Do not add a second specification. An unresolved sufficiency gap keeps the
proposal a draft even when every field has text.

Apply the mandatory [pre-publication completeness gate](proposal-authoring.md#pre-publication-completeness-gate)
and show its verdict before standard final confirmation. Check all fields with the
coverage map. Simulate handoff to the implementer:
can it proceed without guessing the question, scope, acceptable result, evidence
boundary, researcher permissions or resource commitment? Revisit only a missing
material decision. Unbuilt code and unmeasured latency are explicitly labeled
implementation work; they do not justify claiming ready or interrogating the
contributor about implementation mechanics.

Directly write the single proposal in the selected route’s format using
[the proposal authoring rules](proposal-authoring.md) within this same interview.
Highlight author-added choices and outstanding gaps. Let the contributor inspect
the complete proposal (including the embedded contract), the title and the `OpenRSI-Foundation/OpenRSI-X`
Discussion destination before final confirmation. An explicit request for
an incomplete draft can be fulfilled with clear gaps (and `launch_ready: false`
);
it is not an implementation-ready handoff.

Only after that gate passes, final approval authorizes saving the agreed proposal locally and
submitting that content to the repository's Discussions by default. Follow the
[submission rules](discussion-submission.md), reusing explicit prior authorization
without another publishing question. Honor a local-only instruction or a request
to save an incomplete draft. Preserve existing files/versions, report the saved
paths and verified Discussion URL (or a concrete submission blocker), and retain
the actual implementation status. This does not authorize task building, research
execution or trajectory uploads; add no science-contract fields for publication.
