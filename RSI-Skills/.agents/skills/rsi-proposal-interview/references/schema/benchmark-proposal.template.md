# <Task title>

Use the `Section | Field | Proposal` format. This table is the complete
Benchmark specification; do not add a six-block Science YAML contract. Replace
prompts with confirmed values. Detailed protocols may appear once below the table
and be referenced by heading. Use fixed source links; distinguish estimates from
measurements. These are authoring instructions, not text to keep in the proposal.

| Section | Field | Proposal |
| --- | --- | --- |
| Task Type | Domain | AI4Sci |
| Task Type | Involves model training | No |
| Science | Track | benchmark |
| Contributor | Full name | <Professional name and relevant public expertise evidence.> |
| Contributor | Email | <Contributor-provided email.> |
| Research Question | Repository URL | <Repository, or N/A with the supplied-material/from-scratch starting point.> |
| Research Question | Exact commit/tag | <Immutable source revision, or N/A; identify versions of essential materials below.> |
| Research Question | Scientific question | <Meaningful open question, known results, unresolved scope and what improvement would establish. Benchmark uses Optimization; do not add an objective-type question.> |
| Research Question | Why this is scientific research rather than pure engineering optimization | <Scientific value, including concrete research enabled or bottlenecks addressed where relevant, and the limits of what the metric can establish. Foundational understanding or clarifying a scientific limit can also justify the value.> |
| Research Question | Starting environment and artifacts | <Essential data, papers, definitions and software; source versions, access and selection principles. Preserve a genuine research challenge. Collection and packaging can follow at build time.> |
| Research Question | Agent's final deliverable | <Candidate and evidence, interface, applicable scope and an in-run verification path. External-confirmation-only results require an agreed scope or route change.> |
| Research Question | Files/components the agent may modify | <Research freedom and editable candidates; fixed premises and protected evaluation assets.> |
| Research Question | Prohibited actions | <Tampering, fabricated evidence and retrieval of private evaluator/tests/answers; preserve any agreed task-specific restriction.> |
| Reference Baseline | Baseline implementation or artifact | <Evaluable reference or starter, not necessarily a solution or known optimum.> |
| Reference Baseline | Repository evidence paths | <Traceable baseline/control sources and versions, or the procedure for constructing a starter.> |
| Reference Baseline | Baseline evaluation path | <Apply the same fixed protocol and comparison conditions.> |
| Reference Baseline | Baseline metric reported by the repository | <Reported or measured value with provenance, or explicitly unmeasured. Do not invent a score.> |
| Evaluation | Fixed evaluation protocol | <Inputs, validity constraints, units, seeds/repeats, tolerances, and independent recomputation sufficient to measure the intended scientific outcome.> |
| Evaluation | Evaluation mode and input | <Materialized candidate evaluated in the hidden Harness Judge; fixed input/output interface.> |
| Evaluation | Reward or score definition | <One finite scalar: formula, units, aggregation and any normalization. Define candidate-failure reward or unscored behavior; evaluator faults and incomplete checks remain unscored. No rubric-count reward.> |
| Evaluation | Score direction | <minimize or maximize> |
| Evaluation | Feedback visible to the agent | <score/status/timing and actionable safe diagnostics; public metric and constraints guide iteration.> |
| Evaluation | Evaluation information hidden from the agent | <Evaluator implementation, reserved tests and reference answers; keep them out of Work and emitted diagnostics.> |
| Evaluation | Measures preventing reward hacking | <Concrete integrity and disclosure boundaries; final trajectory review.> |
| Evaluation | Noise handling and meaningful improvement | <Appropriate uncertainty, controls and matched comparisons; distinguish metric improvement from proving a mechanism or global optimality.> |
| Workspace | Is web search required? | <Public-source research is allowed by default; record tool needs and any explicit agreed restrictions. Declare Judge access separately.> |
| Workspace | May the agent use external services? | <Permitted services and access limits; keep credentials out of the proposal.> |
| Workspace | May the agent construct or collect additional data? | <Allowed acquisition/use and separation from private evaluation material.> |
| Workspace | Leakage and reward-hacking safeguards | <Attribution and information boundaries not already specified above; reference the relevant row rather than repeating it.> |
| Compute Feasibility | Compute resources per single experiment run | <Portable Work and Judge CPU/memory/GPU/storage needs, estimates or confirmed limits/deferrals; no mandatory GPU or node count.> |
| Compute Feasibility | Estimated runtime per single experiment run | <Work, complete Judge and necessary overhead estimates; total research budget and confirmation/deferral. Ask about adopting Science's 24-hour default only if not already decided.> |
| Compute Feasibility | Early-stopping signals / lower-cost proxy experiments | <Useful optional signals/proxies and any agreed stopping target; a finite score does not mean the problem is solved.> |

<Include additional scientific rationale, fixed protocol details or source evidence
only where needed; reference them from the table rather than restating it. No
executed validation or solution is required at proposal admission. Show the full
proposal for contributor confirmation before publication.>
