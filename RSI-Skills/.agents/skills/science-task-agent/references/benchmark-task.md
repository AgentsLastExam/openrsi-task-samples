# Science Benchmark: verified-metric task construction

This route produces a standard RSI-Harness Harbor task, using the existing
`task.toml`, `instruction.md`, `environment/`, `solution/` and `tests/` interfaces.
Its authoring files and validation policy are maintained separately; its task
format and execution engine are shared.

Use this procedure for new Science Benchmark proposals. Scientific
Discovery uses the existing scientific rubric Judge. A Benchmark has no
`rubrics.json`, per-rubric model review or rubric-count reward.

## Proposal and task construction

Read the approved Benchmark proposal. Preserve its exact bytes at
`tests/proposal.md`; do not derive a second six-block YAML contract. Its Evaluation
rows define validity, metric calculation, direction, fixed protocol, failure
semantics and feedback. Research Question defines the open scientific scope and
final deliverable; Workspace and Compute Feasibility carry permissions and
budgets. Optimization and in-run verification are Benchmark route requirements,
not a second objective selector or an all-rubrics-pass completion rule.

Follow [Science construction stages](benchmark-build-stages.md). Use the Benchmark template, evaluation and review references linked at each
stage. The Benchmark-specific requirements are:

- The scientific question must remain open and meaningful. A task may start from
  a question, provided assets or a repository; do not require an ML checkpoint,
  model-training pipeline, fixed hardware class or 20% score headroom.
- Follow [Science resource policy](resource-policy.md) for resource confirmation,
  deferrals and phase deadlines. This policy also governs template and review budgets.
- Set `category = "Science"`, a discipline `subcategory`, and
  `[metadata] science_track = "benchmark"`. Keep the hidden clean-image
  Judge defaults; omit Science `visibility`, `model_access`, `judge_model` and
  `judge_model_effort`. Do not copy `science_judge.py` or its rubric schemas.
- Work uses `[agent] network_mode = "public"` by default. Judge network policy is
  separate and defaults to `no-network`; declare only the evaluator access required by the approved protocol. Preserve explicit agreed restrictions.
- `instruction.md` states the scientific goal, candidate interface, metric and
  optimization direction, validity constraints, resources and prohibited acts.
  Private evaluator code, instances and reference answers stay in `tests/`.
- Candidate-producing search/fitting runs in Work. Evaluate the materialized
  candidate under the fixed protocol. A baseline need not solve the open problem;
  use an evaluable reference or starter and label unmeasured results honestly.
- Omit a submission cap unless explicitly requested. Set README run/compile
  commands to `--primary-reward reward --score-direction <proposal direction>`.
- Use this skill's `scripts/validate_task.py --source-proposal /path/to/approved/proposal.md --harness-root ...`.
  It runs the independent Benchmark check sequence and shared task-file checks; do not use
  Discovery’s rubric-runtime implementation requirements.
- Package `operator/trajectory-auditor/` from the sibling auditor, as for
  Discovery. Final integrity review and the Science scientific-outcome report
  remain required. Preserve local-only research artifact publication unless authorized.

Document the post-run scientific re-verification handoff in the task README:
use `references/scientific-reverification.md` from the bundled local or cluster
runner, with the accepted objective type and candidate-retention procedure.
Identify the saved/versioned artifact and evidence needed to reproduce the
selected result, bound to its submission/version and retained after temporary
Judge snapshots are released. Reuse task outputs within the agreed storage
allowance; do not require archiving every workspace.
It follows the trajectory audit in a fresh reviewer context and reports scientific
findings separately; it does not change rewards or introduce new acceptance rules.
The runner bundle supplies the procedure, so no new task-local evaluator is needed.

## Evaluation and feedback

`tests/test.sh` runs the task evaluator in the shared Harness Judge. Validate
candidate correctness and fixed constraints before measuring quality. Write one
finite scalar to `/logs/verifier/reward.json` only when evaluation completes;
use the metric itself or the exact agreed transformation. Do not convert a
continuous metric into pass-count thresholds. Direction, units, aggregation,
seeds/repeats and any normalization must agree with the proposal.

Distinguish candidate failures from infrastructure errors. Write an
explicit candidate-failure scalar only for a recognized candidate-caused failure
and only when contracted; timeouts, incomplete checks and evaluator faults write
no reward. Never use zero as a universal penalty for minimization tasks.

Feedback is the standard Harness submission result: score, status, timing and
safe stdout/stderr diagnostics. Print actionable candidate-owned failures and
aggregate measurements. Capture private per-instance outputs and reference
answers instead of printing them: every emitted line can reach Work. No separate
advice model or per-rubric public-feedback schema is needed. A valid improving
candidate need not pass a threshold to receive its measured score.

## Review and execution validation

Independent task review checks proposal-to-evaluator semantics, fixed inputs,
validity tests, metric calculation, direction, failure attribution and disclosure.
A better metric is evidence of performance within scope, not proof of an
unrelated mechanism or a globally optimal answer. Do not manufacture a known
solution or weaken constraints to make a starter scoreable.

Read [Benchmark execution validation](benchmark-execution-validation.md).
That procedure owns baseline, metric, failure-path, feedback, network and resource
acceptance on the target backend. Use it with the Science static validator above.
Synthetic fixtures establish mechanics; actual task validation must also check
its scientific evaluator, numerical tolerances and noise. Static success does
not establish execution readiness. Validation does not authorize formal research.

## Existing tasks

Older 0.7/0.8 rubric-scored Benchmark tasks retain their original scoring and run
records. Do not reinterpret them as metric tasks. An authorized migration needs
an agreed metric proposal, task changes and new validation.
