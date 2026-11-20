## Round 5: environment and budgets

Omit `--max-submissions` by default; do not ask the contributor to choose a
submission count or treat its absence as a proposal or handoff blocker. Preserve
an explicitly requested finite cap as a positive integer in the README run
command, not a new contract or task field. The research time budget and each
Judge's time limit still apply.

Keep this round light and discuss only portable resource needs and limits:
research duration, CPU/memory scale, necessary GPU resources, and cost caps.
Accept a rough scale or description of the intended computation; exact core
counts and GiB are not prerequisites. Reuse supplied budgets; when the
contributor has no estimate, derive one from the workload for their review.

Example: "Are there time or compute limits for this study? If you have no limits in mind, I can estimate a budget from the workload for you to confirm."

Do not ask for or select SSH hosts, cluster names, partitions, accounts or
scheduler profiles during proposal authoring. Select the execution platform
at execution validation, not during the interview or task generation. A
volunteered host is local execution context for that later stage, not a public
proposal/contract requirement or a reusable task dependency. Missing platform
information does not block proposal completion or task source generation.
Only when particular hardware or a platform is itself part of the scientific
question should it be discussed and recorded as a scientific condition.

Only follow up about runtime or an overall resource cap when it materially
affects feasibility or a commitment and remains unknown. Do not routinely ask
about GPU models, GPU counts or cluster topology. Ask about GPU only when the
actual simulation or computation suggests a need, or the contributor raises it;
nontraining does not imply that every scientific computation is CPU-only.

The Agent inspects software and data requirements and derives concrete
resource estimates from the supplied scale and source evidence. Separate the
whole research allowance, one candidate's compute and the evaluator's compute
in the written proposal rather than asking the contributor to size each part.
Label measured versus estimated versus unknown quantities and expose material
resource commitments for review.
If the cost basis remains unclear, consult the optional
[compute-planning reference](../../science-task-agent/references/compute-planning.md)
to identify the dominant work and applicable existing optimizations. Put the
short rationale in the existing budget text; do not add a questionnaire, require
a benchmark run during the interview, or prescribe the research method.
For tasks with CPU computation, briefly ask whether the contributor knows
useful optimization approaches or constraints for this workload. "I don't know"
is a complete answer; reuse an existing answer and do not make an optimization
recommendation a proposal prerequisite. The Agent independently considers
applicable methods using the workload and software evidence, rather than treating
the contributor's suggestions as an exhaustive or mandatory list. Record useful
suggestions, Agent rationale and uncertainties in existing budget/handoff notes;
leave untested gains as estimates for execution validation. Methods left open
for research remain open, and fixed scientific conditions still require consent
to change.

Apply budget precedence per field: an explicit contributor limit or explicit
"defer until later" decision overrides defaults. When the research duration has
neither, ask: "Science's default total research budget is 24 hours (86,400 seconds).
Do you want to adopt it, choose another duration or defer the decision?" This is
the workflow default, not an Agent-derived runtime estimate. Keep it unconfirmed
until the contributor answers. Accepting the proposal does not itself authorize
execution. Do not automatically extend to 48 hours, require ten loops,
or infer a GPU allocation. An explicit one-hour limit remains one hour.

After deriving estimates, present a concise resource summary: CPU/memory/GPU
scale, estimated Work and complete Judge durations, total research budget and
any cost or evaluation cap. State the basis and uncertainty and ask the contributor
whether the estimates are reasonable and whether to accept, adjust or defer the
overall budget. These questions, including adoption of the default budget, may
be grouped or asked in stages as the discussion develops. Record resources,
Work/Judge durations and the total research budget clearly regardless of the
question order. No objection or an Agent estimate is not agreement.
Contributor agreement confirms planning assumptions, not measured performance.
Include staging/storage cost and the complete verification cost when material.
Reuse already confirmed values and explicit deferrals; ask only about new or
materially changed commitments, explaining the change. Record the answer in the
existing budget text, without a new form or per-phase questionnaire.

The Agent estimates a complete evaluation round and derives deadlines, concurrency
and operational margin for the selected evaluator. Discovery includes recomputation,
integrity audit and rubric review; Benchmark uses its General evaluator stages. Do not ask the contributor to allocate seconds to internal phases.
At proposal time these can remain Agent-owned implementation estimates; detailed
phase values are not prerequisites for completing the scientific interview.

Count research time as Work plus synchronous Judge waits and feedback. State
whether an accepted Judge may finish after the research deadline, and keep
build, queueing and cleanup overhead separate. Do not promise a strict total
wall-clock stop unless the execution path supports it. For fixed budgets,
define counted units and retry/verification-call accounting. Label measured,
estimated and unknown costs separately; estimates do not guarantee a solution.

An explicit deferral is a recorded decision, not an unanswered interview
question. Keep it pending until the contributor reopens it or the requested
next action cannot proceed without it. Do not replace it with 24 hours or a
compiler default, and do not repeatedly ask for it during source preparation.
If execution is requested while a necessary limit remains deferred, present
one consolidated Agent-proposed resource plan for the missing commitment.

At handoff, distinguish confirmed resource limits, explicitly deferred limits,
and details the implementation Agent must derive. Explain which deferred items
prevent runnable validation while still allowing authorized source preparation.
Keep these distinctions in existing budget text/handoff notes, not new schema
fields. Keep scientific uncertainties separate from missing dependencies or
an inadequate automatic verification route.

