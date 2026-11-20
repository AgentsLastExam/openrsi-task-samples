# Benchmark package validation and review

## Shared package review

Use this checklist for the Generator final review and the independent task
review, together with the selected route's checks below. It is one set of
checks used at the existing review stages, not an additional review pass.
Trace evaluator control flow through reward writing and image operations through
the starting-state gate; static validation alone cannot establish those semantics.

- **Source fidelity:** exact source identity, question, assumptions, starting
  materials, deliverable, editable/prohibited scope, verification, feedback,
  resources and access match the confirmed proposal. Keep reported, estimated
  and reproduced results distinct. Apply repository/ref checks to actual sources.
- **Starting state:** image build/install/init operations and their generated,
  ignored and untracked files are covered by the same integrity gate used for
  candidates. The untouched starting state passes that gate. Solution only
  materializes the agreed initial candidate; it does not evaluate or write reward.
- **Candidate compute:** candidate-producing search, fitting or optimization stays
  in Work unless the contributor explicitly confirmed the full Judge-side
  exception and its cost, iteration and validation consequences.
- **Complete package:** every required evaluator/helper and literal `/tests/...`
  asset is included. Dependencies, interpreter/platform support and evaluator APIs
  have static evidence; build-only compatibility remains pending. Use a real
  Dockerfile or the exact approved image, not placeholders or invented runners.
  Large files use the native-format shards and matching readers specified in
  [construction Stage 7](benchmark-build-stages.md#stage-7--generate-the-task).
- **Harness compatibility:** metadata, WORKDIR, identities, resources, network,
  timeouts, README commands, Compose and any sandbox/operator policy match the
  selected Harness. Preserve normal root Work unless an approved identity has
  compatible HOME and filesystem access. Use [Science resource policy](resource-policy.md)
  for budgets; hardware estimates are not measured performance.
- **Trust and isolation:** trusted policy stays outside candidate-controlled
  WORKDIR. Judge starts from the clean image and evaluates the frozen candidate;
  `/tests` ownership, modes and contents remain unchanged. Isolated launchers
  can import reviewed modules and access required public paths. Runtime installs
  and undeclared evaluator bundles are absent. Benchmark's approved immutable
  gated inputs retain exact identity/digest checks, narrow network/credentials,
  disposable private scratch and fail-closed handling under its Verifier design.
- **Outcomes:** trace a valid candidate, declared scientific/candidate nonpass,
  timeout, attributable candidate crash, infrastructure fault and incomplete
  evaluation. Each produces exactly the selected route's declared reward or no
  reward. A finite scalar cannot turn incomplete computation into success.
  Correct concrete parser crashes, misclassification and wrong-reward paths;
  exhaustive parser-totality or anti-cheat proofs are not required.
- **Feedback:** preserve the route's confirmed disclosure rules and actionable
  candidate diagnostics. Protect credentials and private evaluation material;
  a hidden-data match must not expose the matching row, ID, hash or content.
  Public self-checks, when present, are read-only, advisory and truthfully scoped;
  they need not duplicate the Judge and are not mandatory.
- **Handoff:** instructions are scannable and describe the scientific work and
  submission interface; README holds provenance, run/validation guidance and
  limitations without duplicating the implementation. All claimed checks have
  evidence; unrun build, hardware, evaluator and real-Agent checks remain pending.
  Do not require forge-resistant Work logs, attestation or unsupported trust
  services unless the confirmed task and Harness require and support them.

Benchmark also checks its full [evaluator and feedback contract](benchmark-task.md#evaluation-and-feedback),
[Benchmark evaluator design](benchmark-evaluation.md)
and the scientific validation cases in [Benchmark execution validation](benchmark-execution-validation.md).
Its proposal, Instruction, Solution, baseline/no-op path and README must name the
same reference, with reported protocol differences explicit. Normal submissions
score the candidate's absolute metric; a live baseline comparison needs explicit
confirmation of its compute and failure cost. The failure scalar follows the
approved score domain/direction, never an assumed universal zero. Preserve full
safe child-process output and precise candidate-owned failure paths/fields.
Where used, Ray/vLLM startup derives and propagates a valid runtime Judge address
before initialization and fails without reward on discovery/startup failure;
`lm-evaluation-harness` completeness uses effective document counts, unique
`(doc_id, filter)` groups and the explicitly selected filter. These framework
checks apply only to evaluators that actually use them.

## Verified-metric Benchmark

New Benchmark tasks use a Benchmark proposal and `[metadata] science_track = "benchmark"`.
The independent Science validator invokes shared task-file checks and its
Benchmark rules directly. It checks the approved contract digest, open optimization target, direct verification,
public metric/private evaluator boundary, finite failure reward and matching score
direction. No rubric files, Judge library or model configuration are required.
The controller accepts this `benchmark` report without requiring a model-Judge
attestation. Static checks do not establish the evaluator's scientific correctness;
review and execution validation follow [benchmark-task.md](benchmark-task.md).


## Static validation and implementation review

Run `scripts/validate_task.py TASK --source-proposal APPROVED_PROPOSAL --harness-root HARNESS`
from the Science skill. This checks the packaged proposal's exact identity and
uses the selected Harness compiler. Supply a Harness checkout with its locked
`.venv` or an interpreter with Harness and Harbor installed. A missing compiler
dependency is a validation error, not a scientific rejection.

Follow [Benchmark construction](benchmark-build-stages.md) for Generator review,
independent review, correction limits and truthful handoff. Scientific metric
correctness is established by review and [execution validation](benchmark-execution-validation.md),
not by a structurally valid scalar reward. Preserve the proposal's scientific
conditions, failure semantics, evidence requirements and comparison protocol.
