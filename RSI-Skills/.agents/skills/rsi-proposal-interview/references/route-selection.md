# Choose the Science route

## Round 0: original question and sources

After task-intake selects Science, introduce the
two options in the contributor's language using the wording below. Explain
research access and feedback in the selected onboarding.

> **Scientific Discovery** is for advancing an open problem that is well known
> or actively discussed in its field. We will look at what researchers already
> know, identify where you want to make progress, and agree on what evidence
> would support a new result. This route usually takes more effort from both
> of us up front because we need to design the study around what is still unknown.
>
> **Benchmark** compares models' ability to conduct scientific research and
> improve results through feedback under consistent task conditions and resource
> budgets. We use a well-scoped open scientific problem with a clear,
> independently verifiable basis for evaluation: a verified metric with fixed evaluation rules. Models can submit results repeatedly and use evaluation
> feedback to continue exploring and improving them.
>
> Which route would you like to take?

Use `scientific_discovery` for Scientific Discovery and `benchmark` for Benchmark.

Reuse an explicit track answer. Otherwise, ask this question alone and wait.
Record the selected route in its proposal format: Discovery uses
`science_track: scientific_discovery`; Benchmark uses `Science | Track | benchmark`. Present the selected
[Scientific Discovery](onboarding.md) or [Benchmark](benchmark-onboarding.md)
onboarding once in the contributor's language. Honor an explicit request to
skip it. Both routes accept open problems only. Discovery records
`target.problem_status: open`; Benchmark describes the unresolved scientific
question in its Research Question rows, without adding YAML fields. End with
the first unresolved question about the chosen task. Do not ask a
solved/open routing question. If the proposed target is already established,
explain the scope requirement and discuss a genuine remaining open question;
do not invent or silently substitute a new target.

