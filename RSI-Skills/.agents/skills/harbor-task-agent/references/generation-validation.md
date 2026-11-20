# Validation rules

Post-generation validation has three layers. Passing an earlier layer never
proves a later one.

## Layer 1 — Included static validator

When no known Harness checkout is available, run:

```bash
python3 <skill-dir>/scripts/validate_task.py /absolute/path/to/task
```

It is read-only and uses the Python standard library. It checks required files
and metadata, required executable baseline Solution, task identity/taxonomy,
absolute/effective WORKDIR declarations, major RSI-Harness unsupported fields,
the supported Compose subset, obvious placeholder image references, dependency
pins, missing task-owned `/tests/...` assets, Verifier runtime-install rules,
reward presence, core README run options, general-task Judge metadata
policy, the 100 MiB ordinary-Git
per-file publication limit, and a necessary timeout lower bound. Style, prose,
implementation-shape, dependency-layout, and common
static-pattern findings are warnings for review rather than proof of a defect.
For common Ray/vLLM distributed launch patterns it also warns when no runtime
`VLLM_HOST_IP` assignment is visible and rejects a statically configured or
hard-coded IPv4. For `lm-evaluation-harness` it warns when logged-sample rows
are used as a document-completeness count or when `n-samples` effective-count
handling is not visible. Static evidence cannot prove address filtering,
import order, subprocess propagation, failure cleanup, per-document filter
grouping, metric selection, reward control flow, or filesystem authority.

`ERROR` must be fixed. A `WARNING` needs evidence-backed review; warnings do not automatically make a task invalid. Static pattern and AST checks are conservative and cannot prove Docker buildability, full reward control flow, evaluator correctness, anti-cheat security, statistical validity, or successful GPU execution.

Commentless JSON and other ordinary UTF-8 task assets are valid.
`docker-compose.yml` is invalid because RSI-Harness recognizes only
`environment/docker-compose.yaml`.

## Layer 2 — RSI-Harness compiler and Generator final review

When a Harness checkout is available, use this combined validation command; it
performs Layer 1 and then the compiler portion of Layer 2:

```bash
python3 <skill-dir>/scripts/validate_task.py /absolute/path/to/task \
  --harness-root /absolute/path/to/RSI-Harness
```

The validator invokes `HarborTaskCompiler.compile(...)` with the reward, direction, and maximum-submission settings parsed from README and, with a sandbox table, checks `operator-policy.toml` against the request with the Harness's own policy checks. Compilation reads the task but does not build Docker, allocate GPUs, use network, run solution/tests, or mutate the task.

Do not replace the static layer with compilation. The compiler owns the task schema; it intentionally does not lint dependency pins, Dockerfile hygiene, reward lifecycle, general-task policy, or semantic-source fidelity.
Do not also run the static-only command first; that would duplicate Layer 1.

Complete the read-only preflight before invoking the chosen validator form.
Correct mechanical errors autonomously and rerun the same command while a
concrete repair is required. Then perform the single Generator final review
and complete every review-driven edit. After the last edit, inspect its direct
dependents and run one final clean validation. Warnings need an evidence-backed
disposition; they do not force an edit or a block. A repeated or non-mechanical
implementation finding remains Generator-owned work: change approach, inspect
the authoritative source and affected control flow, and close it before
returning `READY`. Do not return a semantic result that describes known
incomplete implementation. If a finding instead requires a contributor-owned
decision under the contributor-decision criteria, stop and ask that one consolidated
question. An external runner, service, credential, or tool failure that makes
continued work impossible is a failed invocation, not a contributor blocker or
an `INTERNAL` generation result.

After validation and its mechanically fixable corrections, perform one
Generator final review rather than several overlapping rereads. Complete all
review-driven edits before the final clean validation. Check all
of the following together:

- repository URL and exact SHA match the approved semantic source;
- the generated task matches the contributor-confirmed proposal and no
  unsupported metric, runtime, provenance, hidden behavior, or other task
  semantics were introduced;
- baseline, workload, metric, direction, units, aggregation, and budget did not change;
- Instruction names the baseline, reported result/status, and fixed comparison;
  README gives concise official evidence and labels protocol differences;
  `solution/solve.sh` materializes that same baseline; Judge scores that same
  baseline/no-op under the fixed protocol;
- normal candidate submissions evaluate only the candidate and use its
  absolute metric; a live baseline pass appears only after the contributor
  explicitly chose it over the recommended candidate-only design after seeing
  its compute and failure cost; semantic-source words such as `matched` are not
  authorization for live pairing;
- candidate-producing training, fine-tuning, search, distillation, or
  optimization runs in Work and yields the submitted artifact; Judge normally
  performs only correctness checks and fixed evaluation. Any Judge-side
  candidate production has the contributor's explicit confirmed exception,
  irreducible reason, per-submission cost, iteration impact, and validation
  implications recorded;
- public/hidden feedback boundary and leakage controls are implemented as confirmed;
- starting artifacts, editable scope, prohibited actions, and deliverable align;
- every Docker build/install/init operation that can mutate WORKDIR precedes
  starting-state closure, and the pristine post-build state is accepted by the
  same scope/integrity gate used for submissions, including ignored and
  untracked paths;
- Work/Judge resources, network/data policy, proxy needs, timeouts, and submissions match the final assumption review;
- the total budget follows Stage 5's loop planning, and an empty
  `OVER_BUDGET.flag` beside `task.toml` is present exactly when the contributor
  retained a proposal-stage budget exception; it is not a new scoring input;
- available static evidence supports the selected interpreter/platform
  dependencies and evaluator APIs; build-only compatibility remains a pending
  execution check. Formal Judge evaluation has its own plausible batch,
  memory, and CPU/GPU resource plan rather than inheriting training settings blindly;
- standard root Work/Agent behavior is preserved unless the task deliberately
  overrides it; any override is runtime-compatible;
- Judge trust matches the Verifier reference's "Actual isolation model": the
  candidate and everything it adds live in WORKDIR, evaluation works with
  WORKDIR read-only, and no authority lives inside WORKDIR;
- any sandbox grant, inner-task layout, and proposed operator policy follow
  [sandbox-design.md](sandbox-design.md);
- complete Judge stdout/stderr and Harness footer visibility match the contributor-confirmed feedback contract;
- every evaluator child process preserves complete Agent-visible output by
  default; capture or redact only actual credentials and contract-declared
  hidden data while retaining ordinary tracebacks, paths, diagnostics, and
  actionable failure detail;
- candidate-owned artifact/configuration/checkpoint failures emit a stable,
  actionable structure with specific code, absolute path, exact field and
  condition where applicable, and safe expected/actual/hint values; broad
  umbrella errors do not hide distinct repairs, while hidden evaluation data
  and internals remain protected;
- the candidate-failure scalar is explicitly derived from the declared score
  domain and direction, and a validator/internal failure cannot reach that
  reward path;
- conditionally, a useful public candidate self-check is an exact read-only
  absolute command baked into Environment, uses only public candidate
  invariants, writes no reward, and truthfully documents its limited scope;
  it may cover a subset and need not share Judge fixtures, diagnostics, schema,
  or implementation. Tasks are not required to have one;
- every evaluator helper and redistributable input referenced under
  `/tests/...` is present in the generated task, with no undeclared external
  evaluator bundle or runner dependency; any approved immutable gated Judge
  input has a task-owned retriever/manifest, exact identity and digest,
  allowlisted runtime route, secret template, and fail-closed disposable
  scratch lifecycle under the Verifier reference;
- every generated regular file is at most 100 MiB; larger required assets are
  deterministically sharded in their native format, with manifests and readers
  updated without changing data/model or evaluation semantics, and no Git LFS;
- evaluator control flow never changes `/tests` ownership, modes, or contents,
  and creates restricted scratch/output outside protected read-only trees;
- isolated Python launchers and `rsi-isolate` commands can import their
  reviewed modules and reach every required public runtime path;
- evaluator control flow implements valid baseline scoring, declared candidate
  correctness failure, successful final reward, and no reward for
  infrastructure/incomplete failure; and
- concrete parser paths handling candidate-controlled data apply reasonable
  bounds where needed; any reachable crash, misclassification, or wrong-reward
  path is corrected without demanding an exhaustive proof of parser totality.
  Attributable candidate compilation or process crashes follow the declared
  candidate-failure behavior; and
- conditionally, distributed Ray/vLLM startup derives one valid Judge IPv4 at
  runtime before initialization, propagates it to every relevant child, never
  falls back to `0.0.0.0`, and leaves no reward on discovery/startup failure;
  and
- conditionally, `lm-evaluation-harness` completeness uses
  `n-samples[task].effective`; logged samples are uniquely grouped by
  `(doc_id, filter)`, every document has exactly the declared filters, one
  filter is selected explicitly for consumption, and the synthetic
  single-task/multi-filter regression passes; and
- no measured result, variance, runtime, or successful verification was invented.

When hidden data participates in a candidate gate, inspect the failure record
for reverse leakage: it may name the candidate-owned file and public condition,
but not which hidden row, ID, hash, position, or content matched.

Do not require forge-resistant Work logs, root-independent execution
provenance, cryptographic attestation, or exhaustive anti-cheat proof unless the
confirmed contract requires it and the current Harness provides its trusted
authority. Candidate-authored audit material is self-reported evidence, not
Judge scoring authority; unsupported assurance is a documented residual risk.

The validator and compiler cannot prove this mapping because neither
reinterprets scientific intent or executes the evaluator. Trace the evaluator
from entrypoint to reward write and trace Dockerfile operations into the scope
gate during this one review.

## Layer 3 — Independent task review

After Layers 1–2, follow Stage 9 in `SKILL.md` and
[independent-review.md](independent-review.md). This is one bounded independent
review workflow, not another Generator audit: one initial review, at most one
targeted re-review, no third review, and no more than two Generator correction
rounds. Execution-only uncertainty belongs to harbor-task-validator unless the reviewer
can cite a concrete delivered defect and reachable consequence.

After Layer 3, a complete self-contained package may be reported as “statically
valid, Harness-compilable, and independently reviewed; execution checks
pending.” Do not build or run the package in this skill. Missing Docker/build
definitions, evaluator assets, or real runtime commands make the package
incomplete rather than a valid compile-only fixture.

## Terminal-Bench rule disposition

RSI-Harness is authoritative. Apply the referenced Terminal-Bench checks as follows:

| Reference rule | RSI AutoResearch disposition |
|---|---|
| Canary in comments | Drop; it is not an RSI-Harness requirement and excludes valid text formats. |
| Dockerfile must not copy solution/tests | Keep and strengthen: Environment contains no private/answer material. |
| apt sanity | Keep as portability/reproducibility review signals. |
| `FROM --platform` | Treat as a portability review signal, not a defect by itself. |
| Absolute instruction paths | Prefer for runtime task file/component paths; do not infer paths from ordinary prose. |
| Shared solution/test output refs | Review for an intentional interface; exact prose documentation is not mandatory. |
| test.sh Python isolation | Adapt: no runtime venv/install; exact tooling is baked into the image. |
| Required metadata/taxonomy | Adapt: category `ML`; subcategory `Training`, `Inference`, `Evaluation`, or `Kernels`. |
| 18,000-second timeout cap | Drop. Long research is valid; use wall-clock timeout formula and contributor confirmation. |
| Terminal-Bench instruction suffix | Drop; RSI-Harness appends submission guidance. |
| GPU type allowlist | Use at most one Work GPU type only when the confirmed contract requires it; otherwise let the caller choose. |
| `allow_internet` true/false | Keep omission; use current `network_mode`/`allowed_hosts`. |
| slug length | Use a lowercase hyphen-separated GitHub-safe name of at most 63 bytes; do not limit token count. |
| package name | Adapt to exact `rsi/<task-directory>`. |
| separate verifier | Invert: forbid it; Judge runs in the clean task image with the task-owned tests injected only there. |
| verifier tooling baked | Adapt: bake it into Environment, not tests image. |
| verifier network fetch | Adapt: default Verifier to no-network and prohibit runtime evaluator/dependency/tool fetches; permit contract-declared evaluation-service calls and the narrow immutable gated Judge-asset exception under the narrowest declared Verifier policy. |
| pip pinning | Keep exact pins with requirements/local/revisioned-VCS exceptions. |
| pytest pins | Bake a compatible exactly pinned pytest when used; do not require one universal version. |
| bare `nproc` | Treat as a resource-review signal; explicit task bounds remain preferable. |
| Compose host binds | Keep and strengthen: no task-authored volumes at all; allow only Harness's exact NVIDIA reservation structure under `deploy`. |

## Harness-specific rejection list

Also reject:

- schemas other than 1.4, Windows, a missing or invalid Work GPU count
  (explicit non-negative integer; zero is valid);
- `visibility`, `model_access`, `judge_model` or `judge_model_effort` in Judge
  metadata, and WORKDIR `/` without `clean_image = false`;
- multi-step tasks/rewards, sidecars of the outer task, unsupported Compose keys or contexts;
- task volumes, artifacts, collect hooks, solution env;
- independent Verifier environment/image or `tests/Dockerfile`;
- MCP, skills_dir, healthchecks, TPU;
- multiple GPU types; one explicit Work GPU type is supported;
- invalid network policies; supported leading-wildcard host patterns are valid;
- Verifier reward written early, legacy `reward.txt`, or runtime evaluator,
  test, dependency, package, or tool installation/fetch. A contract-declared
  evaluation-service call, approved immutable gated Judge-asset retrieval,
  bounded disposable scratch, and inner Harbor tasks under a sandbox grant are
  valid under their references;
- distributed Ray/vLLM without runtime Judge IPv4 derivation, with a hard-coded
  `VLLM_HOST_IP`, with a `0.0.0.0` fallback, or with address/bootstrap failure
  incorrectly converted into a candidate score.
- `lm-evaluation-harness` document completeness inferred from logged-sample row
  count, or multi-filter samples consumed without explicit `doc_id` grouping
  and filter selection.
- obvious fake image references and any literal `/tests/...` dependency absent from the task's own `tests/` tree.

Do not require an image digest. Prefer a Dockerfile and accept real stable tags; when a contributor supplies a digest, preserve and verify it rather than synthesizing one. A prebuilt-image path is an explicit contributor decision, not a fallback for unavailable execution checks.

Do not reject a path merely because it contains `/tmp` or because the Verifier
writes a bounded intermediate. Review actual control flow: scratch stays
outside read-only trees, is restricted and deleted, and does not become
persistent result authority, protected-data leakage, or cross-round state.

## Timeout review

Do not warn merely because a timeout exceeds 18,000 seconds.

Check both timeouts against SKILL.md Stage 5. `agent.timeout_sec` is wall-clock: it continues while Work is paused and the synchronous `rsi-submit` waits for Judge. A 12-hour Work training phase followed by a 12-hour Judge evaluation consumes roughly 24 hours of Agent budget for that cycle.

Treat an unexpectedly training-dominated Judge duration as a compute-placement
warning, not merely a reason to increase timeouts. Unless the contributor
explicitly confirmed the Judge-production exception, move candidate-producing
compute to Work and keep `tests/test.sh` focused on validation and evaluation.

If the approved semantic source's compute exceeds its normal planning reference, preserve the recorded estimate and flag resource review; do not silently cap the task.

Plan at least 10 complete adaptive loops, using 24 hours by default and normal
extension to 48 hours. A proposal-stage flag means its estimated capacity is
fewer than 10 loops in 48 hours; preserve an explicitly confirmed exception and
its marker. Parallel candidate counts and unlimited `max_submissions` are not
loop counts. Proposal estimates do not establish the later validator's measured
cadence acceptance; keep that execution check pending.
