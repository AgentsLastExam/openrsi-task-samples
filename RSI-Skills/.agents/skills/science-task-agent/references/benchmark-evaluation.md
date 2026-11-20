# Verifier design

Verifier implements the fixed scientific comparison inside each disposable
Judge. Its source and redistributable required assets live in the generated
task's `tests/` directory; it is not a second image or an external bundle. An
approved immutable gated Judge asset whose terms prohibit publication may use
the narrow retrieval exception below.

Judge is normally a validator and evaluator of an already materialized
candidate, not the place that produces the candidate. Do not put full training,
fine-tuning, search, distillation, or other candidate optimization in
`tests/test.sh` merely to keep the submitted interface config-only, reproduce
fixed seeds, compensate for a missing baseline checkpoint, or increase trust in
the run. Those computations belong in Work and their closed artifact belongs in
WORKDIR. Judge-side candidate production is valid only when the
contributor explicitly approved the exception after reviewing its irreducible
scientific/trust reason, per-submission cost, iteration loss, and
execution-validation impact. If the approved semantic source does not establish
those facts, retain Work-side production unless the complete Stage 6
contributor-decision criteria establish a contributor-owned compute choice is required.

## Actual isolation model

On `rsi-submit`, RSI-Harness pauses Work and runs `/bin/bash /tests/test.sh` in
a disposable hidden Judge:

- Judge starts from the clean task image, not from Work, and its writes are
  discarded after the round;
- the effective WORKDIR is mounted read-only at the same path;
- the task's complete `tests/` tree is injected only into Judge, at `/tests`;
- `/logs/verifier` receives the reward, and `/logs/agent` holds the Agent's
  prompt, captured output, and manifest.

Trust follows from this:

- image files outside WORKDIR are trustworthy authority;
- everything in WORKDIR is candidate-controlled, including manifests, configs,
  sidecars, and launchers placed there;
- Agent changes outside WORKDIR never reach Judge, so the candidate and every
  dependency it adds must live in WORKDIR;
- `/logs/agent` is Agent-authored; it may feed optional diagnostics, never
  reward authority.

Benchmark requires the clean-image Judge; keep `clean_image` omitted or true.
Work snapshots (`clean_image = false`) are not supported on this route. Use an
absolute WORKDIR other than `/`. Do not declare `visibility`, `model_access`,
`judge_model`, or `judge_model_effort`. Do not add `tests/Dockerfile` or
`environment_mode = "separate"`; RSI-Harness rejects them.

Judge cannot inherit Work's live model server, GPU memory, open files, or background processes. The scoreable candidate must be completely materialized and flushed before submission; Verifier reloads it from disk while WORKDIR is read-only. Put unavoidable disposable runtime/cache scratch outside WORKDIR and never use scratch as a result, feedback, or cross-round state channel.

Treat injected `/tests` as read-only authority: never chmod, chown, or write
`/tests`, except the `rsi-isolate` case under "Child processes and isolated
launchers". Pre-create restricted evaluator output and scratch outside `/tests`
and outside a read-only candidate WORKDIR.

## Fixed evaluation contract

Translate the approved semantic source into exact constants:

- public development/proxy workload;
- reserved fixed workload and seeds;
- input generation and preprocessing;
- candidate and immutable baseline/reference interfaces;
- correctness tolerances and failure behavior;
- warmup, repetitions, synchronization, ordering, aggregation, units, clipping, and per-run budget;
- visible stdout feedback versus hidden information;
- Judge runtime network mode, exact approved evaluation endpoints, and required
  runtime credential variable names;
- scalar `reward` direction.

If a value changes the scientific comparison and is absent from the approved
semantic source and repository evidence, record it for the consolidated Stage 6
decision. Ask only if the complete contributor-decision criteria hold;
otherwise select a conservative contract-compatible value. Do not invent a
hidden split just because hidden evaluation is preferred. Do not hide a
requirement the contributor must satisfy; instructions describe the outcome
while tests may reserve concrete cases.

Except with a submission budget of 1, every `rsi-submit` exposes the complete captured `tests/test.sh` stdout/stderr stream to Work through `/run/rsi-harness/feedback/agent-N.log` and reports a footer with round, status, reward, optional score, exit code, timeout flag, duration, remaining submission budget, and any error. `rsi-submit --list` exposes the submission history. The 1,000,000-byte `output_limit_bytes` default bounds the in-memory/report copy, not the separately streamed durable `agent-N.log`; do not use it to claim that the Agent cannot access the complete log. Treat every printed line, traceback, child-process output, and shell diagnostic as Agent-visible. Preserve them by default and redact only runtime credentials or data the confirmed contract explicitly keeps hidden. If the scientific protocol requires one final evaluation the Agent cannot iterate on, set the task field `[metadata.rsi_harness.verifier] max_submissions = 1`, not a README run option (one final judge, RSI-Harness `docs/harbor-task-authoring/task-toml.md#max_submissions`; not with managed sandboxes or `model_access`), define an external post-run evaluation, or revise the approved semantic source; do not mislabel the in-Harness Judge as hidden.

## Conditional immutable gated Judge asset retrieval

Use runtime retrieval only when the approved contract already identifies one
exact fixed evaluation asset, its terms prohibit republishing it in the task or
image, and Judge-only retrieval through an operator credential is explicitly
authorized. This exception does not permit downloading evaluator code, tests,
packages, dependencies, or tools.

Keep a task-owned retriever and manifest under `/tests` containing the official
source, immutable revision/object identity, expected cryptographic digest, and
license/access boundary. Declare the narrowest Verifier allowlist, including
documented redirect or storage hosts required by that source, and supply only a
runtime secret template through `[verifier.env]`. Fetch into mode-0700
Judge-private scratch outside `/tests` and the read-only candidate WORKDIR;
verify the digest before parsing, never print the credential or protected
content, and delete the asset before exit. Missing credentials, denied access,
network failure, or identity/digest mismatch is actionable infrastructure
failure and writes no reward. Never persist or publish the retrieved bytes.

## Benchmark scoring

Use one finite scalar primary key named `reward` unless the confirmed protocol genuinely needs another name. All Harness reward keys share one score direction during aggregation, so avoid publishing secondary values that have incompatible directions.

A valid no-op/baseline candidate should receive its real continuous baseline score, commonly near a normalized 1.0, rather than Terminal-Bench's conventional zero. Correctness failure may receive a documented score such as 0.0 only when that is part of the fixed score definition. Missing/malformed reward means Verifier error, not a zero score.

By default, a candidate submission evaluates only that candidate and uses its
absolute fixed-protocol metric as reward. `solution/solve.sh` materializes the
reference baseline so it can be scored in a separate no-op/baseline
submission; it does not provide a measured score by itself. Use a matched
official result or one separately authorized baseline run as reference. If
neither exists, label the fixed-protocol baseline `not yet reproduced` rather
than rerunning it inside every candidate submission.

Do not add a live baseline pass merely to print a delta. For a fixed baseline
`B`, maximizing `candidate - B` ranks candidates exactly as maximizing the
candidate metric, while the extra pass increases GPU time and failure surface.
A live paired baseline is exceptional. For a fixed baseline, a requested delta
or ratio may be derived by Work from the baseline's prior Judge feedback and
the current candidate's absolute Judge result. Use live paired evaluation only
when the confirmed protocol explicitly requires both artifacts to be measured
in the same Judge run. Words such as `matched` mean the same fixed protocol
unless the contributor explicitly confirms live pairing. Without that
confirmation, generate candidate-only scoring.

“Evaluates only the candidate” does not mean “trains a candidate from its
configuration.” It means Judge reloads the candidate artifact produced in Work,
applies its correctness gate, and measures it. When an explicitly confirmed
Judge-production exception exists, name that choice and budget separately from
candidate-only versus paired-baseline scoring.

Implement that distinction in control flow, not only in prose. If the confirmed
protocol assigns a scalar to candidate-caused correctness failure, catch only
the expected correctness outcome, print the complete safe diagnostic, and finalize
that declared scalar. Do not turn import errors, missing dependencies, CUDA
failures, timeouts, incomplete cases, or other infrastructure faults into the
same score.

For performance tasks:

- for CPU-only workloads, use a monotonic host timer; for GPU workloads,
  synchronize the measured device before and after each timed region;
- use fixed warmup/repetition counts and robust aggregation;
- gate every score on output/gradient correctness;
- aggregate across cases so one noisy shape cannot dominate;
- clip ratios only as declared in the approved semantic source;
- print units and enough aggregate diagnostics to support research without revealing reserved cases.

Only after that explicit contributor confirmation, run
baseline and candidate under the same Judge/device state and randomize or
balance their order to reduce drift.

For stochastic quality tasks, fix seeds/workload and use enough repetitions or matched comparisons to distinguish expected gain from ordinary noise. Preserve the approved semantic source's justification; do not claim measured variance before reproduction.

## Candidate diagnostics and public self-checks

Classify a failure by the information that proves it before formatting
feedback. A failure in candidate-owned artifacts, configuration, or checkpoint
structure is not hidden evaluation information. Report it completely enough
for the Agent to repair without guessing.

Use one stable structured diagnostic record, for example `status =
"candidate_invalid"` with a deterministic nonempty `errors` list. Each error
must contain:

- a stable, specific `code`;
- the absolute candidate-owned `path`;
- the exact `field` when the failure concerns structured data; and
- the failed `condition` in plain language.

Include safe `expected`, `actual`, and a short `hint` when they make the repair
clear. Collect independent candidate errors in one pass when practical. Do not
collapse distinct repairs into a broad bucket: `missing_artifact` names the
missing absolute path; trainer state may distinguish `epoch_incomplete`,
`eval_loss_missing`, and `loss_mismatch`; tokenizer/checkpoint checks may
distinguish `missing_tokenizer_file`, `chat_template_mismatch`,
`vocab_mismatch`, and `model_max_length_mismatch`. Adapt codes to the actual
artifact rather than copying irrelevant examples.

Validate candidate-controlled inputs with reasonable file-size, structural,
collection/string, and numeric bounds where a concrete parser path needs them.
Reject clearly invalid types and non-finite values before they can corrupt the
score. A parser issue is material when a concrete bounded input can reach a
crash, misclassification, or wrong reward path; static review does not require
a proof of totality over every possible input. Expected bound/type violations
are candidate-invalid; parser, dependency, or storage failures remain
infrastructure unless concrete control flow proves candidate attribution.

Do not print runtime credentials or contract-declared hidden inputs, answers,
or per-example outcomes. Avoid dumping whole candidate files when naming their
path, field, condition, and relevant value is more actionable. Ordinary
tracebacks, paths, evaluator internals, and Judge decision details remain
visible unless the confirmed contract explicitly protects their underlying
data. A confirmed candidate-invalid outcome prints the complete structured diagnostic record and, when the
fixed protocol assigns such failures a score, finalizes the declared finite
candidate-failure scalar. Derive that scalar from the score domain and
direction; `0.0` is only a common maximization example, not a universal rule.
An internal validator exception, dependency failure, timeout, or incomplete
check is infrastructure failure and writes no reward.

RSI-Harness treats any valid finite reward, including the declared
candidate-failure scalar, as a completed submission. It consumes one
submission but does not itself fail-close the research run. Missing or
malformed reward instead produces a Verifier error. Design and document the
candidate-invalid path with those semantics.

For a complex artifact task, generate an optional public self-check when useful
under the contract in
[environment-design.md](../../harbor-task-agent/references/environment-design.md#optional-candidate-self-check).
Document its exact absolute command and actual limited scope in the Agent
instruction. It may cover a useful subset and may use its own diagnostics,
schema, fixtures, and implementation. Judge still reruns its independent
task-owned gate and never trusts the self-check's earlier result. Omit the
self-check when all meaningful validation requires hidden data or the
deliverable is simple source code.

When a candidate-owned file is compared with hidden exclusions, answers, or
reserved examples, the match location is hidden evidence. Report the
candidate-owned file and the public rule it violated, but not the matching row,
ID, hash, offset, reserved item, or nearest hidden content. A whole-file
`data_boundary` diagnostic can be actionable without revealing which hidden
record triggered it.

## Child processes and isolated launchers

Every inherited child stdout/stderr byte reaches the Agent-visible verifier
log, and complete output is the default because paths, tracebacks, framework
messages, evaluator diagnostics, and Judge control flow are normally useful
repair evidence. Capture or redact only when the actual stream includes runtime
credentials or data that the confirmed feedback contract explicitly keeps
hidden. In that case, preserve and emit the remaining actionable detail rather
than replacing the failure with a generic summary. Restrict and delete any
scratch used for selective filtering; it is neither a result artifact nor a
cross-round channel.

When using `python -I`, do not assume the script directory or sibling modules
remain importable. Use an installed fixed package or a small reviewed launcher
that inserts exactly one trusted module root before executing the entrypoint.
Keep the launcher under `/tests` or in the image outside WORKDIR.

When Judge runs candidate code that must not reach Judge files, outputs, or
hidden inputs, run it through `rsi-isolate`. RSI-Harness mounts it read-only in
every Judge and it needs `python3` 3.8 or later in the image. It isolates the
command whether Judge is root (local Docker: a dedicated unprivileged uid) or
not (clusters: Landlock), so Judge must not switch users itself: no `setuid`,
`setgid`, or `setgroups` calls, `su`, `runuser`, `setpriv`, or `chroot`. Those
work only as root and crash a cluster Judge. For example:

```bash
rsi-isolate run --read "$STAGE" --read "$CANDIDATE" --write "$SCRATCH" \
  --no-network --timeout 600 --cwd "$SCRATCH" \
  -- python3 -I "$STAGE/run_candidate.py"
```

- The command reads only system paths, its own executable, and `--read`
  paths, and writes only `--write` paths plus a private `HOME` and `TMPDIR`.
  `/tests`, WORKDIR, `/tmp`, and a virtual environment outside `/opt` stay
  closed unless granted (a root Judge without Landlock confines the command
  only by file permissions); `/logs/verifier` cannot be granted. Grant exactly
  the trusted modules and inputs it imports and the candidate files it needs;
  keep hidden inputs ungranted unless the trusted code genuinely requires them.
- Under a root Judge the command runs as another user, so every `--read` path
  must be readable, and its parent directories searchable, by other users, and
  concurrent calls must not share a `--write` path. Stage trusted inputs in a
  mode-0755 scratch directory rather than changing `/tests`.
- `--no-network` removes internet sockets. `--timeout SEC` ends the command and
  everything it started. stdin, stdout, and stderr are the caller's, and
  `--pass-fd FD` keeps another descriptor, such as an IPC socket, open. The
  environment is only `PATH`, `HOME`, `TMPDIR`, and each `--env NAME[=VALUE]`.
- It exits with the command's status (`128+N` for signal `N`) or its own:
  `123` isolation unavailable; `124` timeout; `125` usage error, refused grant,
  or setup failure; `126` or `127` command not executable or not found. The
  command can exit with the same codes, so classify a candidate run's status
  as that candidate process's exit under this reference's failure rules, never
  as proof of an infrastructure failure. Instead run `rsi-isolate isolation`
  once before the first candidate: its `123` is an infrastructure failure and
  writes no reward. One exception: when a root Judge's check fails because
  Landlock is unavailable and `/tests` is open to other users (its stderr says
  so), `chmod 0700 /tests` and run the check once more. Stop a running call with `SIGTERM`, not `SIGKILL`, so it
  can end the command.

RSI-Harness's `docs/harbor-task-authoring/task-toml.md` gives its complete
grant and isolation rules.

## `lm-evaluation-harness` result cardinality

Apply this section when the fixed evaluator uses `lm-evaluation-harness`,
especially with `log_samples=True` or more than one filter. Treat its returned
structures according to their declared meanings:

- `result["n-samples"][task]["effective"]` is the authoritative number of
  documents actually evaluated. Require an integer (not `bool`) equal to the
  fixed expected document count. Never use `len(result["samples"][task])` as a
  document-completeness check.
- `result["samples"][task]` contains document-by-filter records. When reading
  it, group by `doc_id`; require the expected number of unique documents, no
  duplicate `(doc_id, filter)` pair, and exactly the filter set declared by the
  fixed task configuration for every document. Normalize a task with no
  explicit filter list to the framework's default filter.
- Select one declared filter explicitly for every downstream sample or metric
  consumer. Keep the selected sample filter aligned with the corresponding
  aggregate metric key; never count multiple filters as additional examples or
  silently mix their outputs.

Missing or malformed `n-samples`, incomplete filter coverage, duplicate sample
keys, an unknown selected filter, or a disagreement between effective count
and the fixed workload is an incomplete/evaluator failure: emit no reward. A
safe diagnostic names only the task, expected document count, effective
document count, and declared filter count; do not print sample contents.

During Layer 2, exercise this contract with a small synthetic single-task,
multi-filter result before accepting the generated evaluator. For expected
document count `N` and declared filter count `F`, the positive case contains
`N × F` sample rows, passes completeness, and yields exactly `N` rows for the
selected filter. Negative cases cover an effective-count mismatch, a missing
filter for one document, a duplicate `(doc_id, filter)` pair, and an unknown
selected filter. Keep this generator regression outside the delivered task
unless the task already has an appropriate task-owned evaluator test suite.

## Reward and output lifecycle

`tests/test.sh` and helpers use stdout/stderr for contributor-visible feedback,
knowing that Work receives the complete stream. Bounded intermediate files are
valid when required by the evaluator or a library. Keep them outside read-only
trees, restrict and delete them, and do not use them as persistent result
authority, a hidden feedback channel, or cross-round state. A plain reference
to `/tmp` is not itself a write; inspect actual control flow.

The sole evaluator-authored result file is the final Harbor reward:

```text
/logs/verifier/reward.json
```

Keep evaluation results in process memory. Stdout/stderr is streamed feedback, not a result file. After every required check and metric calculation succeeds:

1. verify the scalar is finite and within any declared domain;
2. print the complete aggregate feedback and reward to stdout/stderr;
3. write one final `reward.json` containing `{"reward": <number>}`; direct
   exclusive creation is a preferred simple implementation, not the only valid
   mechanism;
4. return normally.

Never write a partial reward early. Do not use `reward.txt`. On timeout,
ambiguous crash, dependency error, incomplete cases, or infrastructure failure,
leave no reward file. Harness ignores `test.sh`'s exit code when it finds a
valid reward, so a nonzero exit after writing reward does not invalidate it.

Do not classify solely from the word “crash.” After the fixed evaluator,
dependency, device, and input preflight succeeds, a compile failure, illegal
memory access, or candidate process crash attributable to candidate-controlled
code follows the protocol's declared candidate-failure behavior. Ambiguous
attribution and evaluator/runtime failures leave no reward.

Before considering the evaluator complete, trace these terminal paths directly
through its actual control flow:

1. valid baseline/no-op produces the declared continuous baseline score;
2. a candidate-caused correctness failure produces the declared failure score,
   if the protocol defines one, and its Agent-visible diagnostic is complete
   for candidate-owned evidence without exposing hidden evidence;
3. successful evaluation writes exactly one final reward; and
4. attributable candidate runtime failure follows the declared candidate-failure behavior; and
5. infrastructure, ambiguous crash, and incomplete evaluation write no reward.

Size `verifier.timeout_sec` under SKILL.md Stage 5.

## Runtime hygiene

- Default Verifier to `no-network`. A fixed external evaluation-service call is
  permitted only when the approved contract requires it and the Verifier
  declares the narrowest matching network policy, preferably an exact-host
  `allowlist`. `public` requires an approved general-egress boundary.
- Never fetch evaluator code, tests, packages, dependencies, or tools at
  runtime. A contract-declared evaluation API call or approved immutable gated
  Judge asset retrieval may use an ordinary network client under the declared
  Verifier policy; neither authorizes unrelated egress. Redistributable data and
  checkpoints remain packaged or baked.
- Supply service credentials only through runtime `[verifier.env]` templates;
  never place secret values in task files, images, logs, or feedback.
- No `pip install`, package-manager install, environment creation, or dependency resolution. Bake exact tooling into the image outside WORKDIR.
  Inner Harbor tasks run in managed sandboxes follow
  [sandbox-design.md](../../harbor-task-agent/references/sandbox-design.md).
- If using pytest, bake an exactly pinned version compatible with the task.
  Add `pytest-json-ctrf` only when the task truly uses that plugin;
  RSI-Harness does not require CTRF.
- Stream contributor-visible output. Internal bounded scratch is allowed under
  the lifecycle rules above.
- Prefer a deterministic task-bounded worker count; review host-derived
  `nproc` against declared resource limits.
- Use absolute paths such as `/tests/...`, `<effective-workdir>/...`, and `/logs/verifier/reward.json`.
- Keep `tests/` below the 100,000-entry/1-GiB injection limit.

## Distributed vLLM and Ray host addressing

Apply this section only when the Verifier uses Ray, vLLM data parallelism,
multi-node vLLM, or a pinned vLLM execution path that requires a routable host
address. Ordinary single-process evaluators do not need `VLLM_HOST_IP`; do not
turn this into a task-wide or Harness-wide default.

RSI-Harness attaches each no-network Judge to a private internal Docker bridge.
The container has a dynamically assigned IPv4 but no public route. A framework
that tries to infer its address by contacting a public endpoint may therefore
fall back to `0.0.0.0`, after which Ray can wait forever for a nonexistent
`node:0.0.0.0` resource.

Before the first Ray/vLLM initialization, import with initialization side
effects, or vLLM subprocess launch:

1. resolve the current container hostname with `socket.getaddrinfo(...,
   family=AF_INET, type=SOCK_STREAM)`;
2. deduplicate results and reject unspecified, loopback, link-local, multicast,
   and otherwise invalid IPv4 addresses with `ipaddress.IPv4Address`;
3. require exactly one remaining address, optionally checking that it is locally
   bindable;
4. set `os.environ["VLLM_HOST_IP"]` for in-process initialization and pass the
   same derived value in every relevant child-process environment; and
5. if discovery, validation, propagation, or initialization fails, emit a clear
   sanitized infrastructure category, terminate promptly, and write no reward.

Never put `VLLM_HOST_IP` in `task.toml`, Dockerfile, Compose, or another
generation-time constant. Never use `0.0.0.0` as a fallback. Static validation
can recognize common distributed launch patterns and assignments, but the
Generator and independent reviewer must inspect actual import/startup ordering,
filtering, propagation, and no-reward control flow.

## Defenses against an untrusted candidate

Choose controls matched to the task:

- define change detection against the finalized post-build WORKDIR, and verify
  that the pristine no-Agent state passes before assigning any candidate-caused
  failure; Git `HEAD` does not represent ignored or untracked build products;
- when task-specific defenses require them, validate changes against a task-owned manifest under `tests/`;
- when task-specific defenses require them, compare prohibited source/config/dependency files to task-owned reference hashes under `tests/`;
- keep baseline/reference code and hidden inputs only in `/tests` when they must be secret;
- invoke candidate functionality in a subprocess with a minimal environment and explicit absolute commands where practical;
- treat candidate-adjacent manifests, sidecars, configs, and baseline selectors
  as untrusted input; compare them against authority under `/tests` or in the
  image outside WORKDIR;
- avoid importing candidate-controlled test frameworks, plugins, startup hooks, `sitecustomize`, shell profiles, or working-directory modules into the evaluator process;
- neutralize task-relevant environment variables and Python/plugin auto-loading;
- validate outputs independently instead of trusting candidate-reported metrics;
- randomize non-semantic case order without changing the fixed workload;
- reject hard-coded per-case behavior using held-back cases and invariants;
- ensure evaluator, timing, and reference code are not candidate-owned;
- never expose hidden inputs, per-example errors, or trajectories unless the confirmed feedback policy permits them.

These are optional defenses selected from the confirmed threat model, not a requirement for a separate evaluator delivery. Every referenced manifest, hash list, input, runner, or helper must either be included under `tests/` or be intentionally visible in Environment and documented. No static pattern proves anti-cheat safety. Review the actual candidate execution boundary and document residual risk in README.

Candidate-authored logs, manifests, and audit records may support consistency
checks but are not trusted scoring authority. Do not add or
require a cryptographic chain, root-independent provenance, remote attestation,
or another trust service unless the confirmed contract requires that property
and RSI-Harness supplies the trusted boundary. The absence of unsupported
attestation is a residual limitation, not a task defect.

## Required baseline solution

Generate `solution/solve.sh` for every task. It idempotently restores or
materializes the approved reference baseline in candidate-owned workspace paths
from starting assets already present in the Environment. For a no-op baseline,
it clears candidate-owned changes and restores the starting policy or
configuration. It must not train, evaluate, access `/tests`, call `rsi-submit`,
write reward, or print an expected result. RSI-Harness runs it only with
`--agent oracle` (the validator's Judge check), as the Work user in WORKDIR;
model Agents never see it. The Judge's baseline/no-op path remains responsible
for the real score.

Prefer an official evaluation-ready artifact. If the approved baseline can only
be produced by a long training run and no suitable artifact or restorable
starting state exists, apply the complete Stage 6 contributor-decision criteria to that
baseline gap. Ask only if it holds; otherwise resolve it conservatively without
hiding training inside Solution.
