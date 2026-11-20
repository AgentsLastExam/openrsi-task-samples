# Benchmark: interview to proposal

Use after the confirmed Benchmark route. Show [Benchmark onboarding](benchmark-onboarding.md)
once, then ask the first unresolved scientific question. Only open problems are
eligible; Optimization is fixed, not another selector. Use the entrypoint's short,
contributor-language exchanges and reuse explicit answers. No model training or
GPU rule beyond the shared task-intake definition is added here.

## 1. Scientific question and starting point

Read [source research](source-research.md). Invite the contributor's own view before
proposing a target or options: "What specific question in this area is most worth
solving, and where are current approaches stuck?" Reuse an existing explanation;
if they are unsure, offer source-backed possibilities. Together establish what
remains unknown, why improvement matters and what the metric can establish. Preserve
the original question and scope; explain and confirm any specialization. An existing
answer may be a baseline or control, not the target of rediscovery. No mandatory
repository, checkpoint, GPU, known optimum or guaranteed improvement.

If the scientific value is not yet explained, ask what further research better
performance could enable or what bottleneck it could remove. Connect the answer
to concrete questions or limitations, and check material claims against sources.
Clarifying a scientific limit or establishing a foundational result can also be
valuable; downstream applications are not required. Reuse an existing answer and
record it in Research Question, without adding follow-on work to the metric.

Identify fixed premises, editable candidates, objects, regimes and exclusions.
Do not promote uncertain claims to premises or let a proxy stand in for a causal
mechanism. Obtain contributor-provided identity and relevant expertise sources,
then verify them; do not delay initial scientific discussion for metadata.

## 2. Inputs and references

Ask what Work receives: data, papers, code, definitions or just the question.
Propose the scientific input scope and selection principle from inspected sources;
confirm unresolved choices. Explain once in the contributor's language:

> The inputs should leave the model meaningful selection and reasoning work,
> rather than contain only material picked to lead to the target conclusion. A
> broader candidate pool could, for example, be around 100 times the narrowly
> selected set; we'll choose a useful range for this problem, not require that
> exact ratio. Normal data cleaning is fine.

For a question without candidate data, discuss sufficient scientific context,
not a mandatory dataset. Preserve plausible alternatives and a genuine challenge.
No fixed data-size or local-download rule applies. Collection, packaging and
storage are implementation work unless they change scientific feasibility.

> We'll identify which papers the research model may read and any access or use
> restrictions. Public sources may be retrieved; implementation supplies authorized
> copies or excerpts when needed. You don't need to choose a download location or
> share account credentials.

Separate read access from redistribution rights and public inputs from private
reference answers. Resolve unavailable essential materials or agree a substitute.
Trace versions and comparisons; distinguish reported baselines from reproduced
measurements and explicitly unmeasured starters. Never invent a baseline score.

## 3. Output first, then evaluation

Benchmark uses Optimization; do not ask for an objective-type selection. Unless
the output and its meaning are already explicitly confirmed, explain briefly in
the contributor's language that the deliverable is an evaluable candidate artifact
and verifiable performance results, not just a self-reported score. Then ask what
they would want to receive and what would count as meaningful progress, unless
already explained. Use their answer and inspected sources to propose a concrete
artifact and performance measure; confirm only material choices still open. If
they are unsure, offer
concrete suggestions. This describes scientific content, not a mandatory file
format. Reuse confirmed outputs without repeating the explanation or asking again.
Propose an interface, scientific scope and necessary evidence.
Confirm that the submitted result can be checked within the task. If essential
external experiments remain, discuss an in-run-checkable scope or a route change;
do not silently reduce the goal or call a future experiment a working verifier.
Choose a usable output with affordable verification, not extra files for credit.

Then explain:

> We'll evaluate each submission with a fixed procedure and report its measured
> score. Let's agree what the metric measures, which constraints make a result
> valid, and how to compare it fairly with the reference. The model can use its
> score and failure feedback to improve and submit again.

If their scientific judgment about credible evidence and misleading success is
still unclear, ask before drafting the evaluation protocol: "How would you judge whether this result is convincing? What might look
successful but still fail to answer the question?" Reuse prior answers; if they
are unsure, suggest relevant evidence and failure cases. Translate that discussion
into the metric, validity constraints and comparison protocol, not Discovery rubrics.

Draft metric name, units, minimize/maximize direction, scalar formula, aggregation,
validity conditions and fixed comparison protocol. Include appropriate controls,
seeds/repeats, uncertainty and tolerances; do not impose numerical thresholds
unrelated to the scientific question. Distinguish candidate-invalid behavior from
incomplete evaluation or infrastructure errors, which remain unscored. Public
metric/constraints/interface guide research; evaluator code, reserved tests and
answers stay hidden. Feedback is the actual score/status/timing and safe
diagnostics, not a separate advice model.

Review this complete plan once: does improving reward improve the intended
scientific result, can invalid candidates score, are comparisons and uncertainty
consistent, and can feedback leak private answers? Discuss material findings and
apply the contributor's choices without repeating this interview review. Do not
construct scientific scoring rubrics or run Discovery's meta-rubric review. Best
score need not mean the scientific problem is solved.

## 4. Research freedom and access

Confirm fixed premises, mutable candidate, additional-data and service permissions.
Work may research public sources by default; Judge permissions are separate.
Disclose attribution, tampering/fabrication prohibitions and the ban on obtaining
private evaluation materials, including externally. Include standard rules in
Work instructions without a contributor anti-cheating questionnaire. No blanket
literature-search ban or undeclared date cutoff. Revisit intake if the shared
training boundary changes; ordinary scientific fitting/calibration is permitted.

## 5. Resources and optimization

Read [resource planning](resource-planning.md). Use a bounded, comparable resource plan
appropriate to the task, following that reference's confirmation and deferral rules.
Record Work and full evaluator cost separately.
Ask briefly about known CPU optimizations, accept no suggestion, and independently
consider alternatives. Runtime validation compares feasible configurations within
its authorized budget. Keep methods reserved for research and scientific conditions
unchanged. Hardware examples are not universal caps or minimums.

## 6. Author, review and publish

Use the [Benchmark template](schema/benchmark-proposal.template.md) as the
single proposal.md. Keep section/field labels and exact direction. Add detailed
protocols once and reference them by heading; no six-block YAML or second contract.
Preserve evidence provenance, uncertainty, integrity, permissions and budget decisions.
Optional broader connections remain clearly non-scoring discussion.

Apply [common admission](proposal-review.md) plus [Benchmark admission](proposal-review-benchmark.md)
to the exact final draft. Simulate a faithful implementation: metric computation,
input availability, valid better/worse candidates, invalid candidates, failure
attribution and safe feedback must be defined. Ordinary engineering and unmeasured
runtime remain followups; missing essential scientific choices keep the draft
incomplete. This pre-publication check is distinct from the one interview review.

Show the full proposal, decision summary, title and destination. Follow shared
[publication rules](discussion-submission.md), including contributor confirmation,
English-default formal deliverables and local-only instructions. Save and reread
one proposal.md; do not claim execution readiness. Hand off the approved bytes to
science-task-agent's Benchmark procedure. Stop before generation or research unless
separately requested.
