# General independent task review

Use the shared [task review protocol](task-review-protocol.md) for reviewer
independence, inputs, bounded passes, materiality, decisions and the report format.
Apply the following General task checks within that protocol. The re-review is
the final independent pass. The generator may make one final correction afterward;
there is no third review in the General workflow.

## Independent checks

Inspect the approved proposal, task files, evidence, and relevant RSI-Harness
contract. Rerun the included static validator and the read-only Harness compiler
when their prerequisites are available. Do not run stateful or expensive
execution checks.

Review all of the following:

1. **Semantic fidelity:** repository and ref, baseline, scientific loop,
   starting state, deliverable, editable scope, prohibited actions, fixed
   evaluation, reward direction, feedback boundary, resources, network, data,
   and every confirmed proposal decision are preserved without invented facts.
2. **Baseline chain:** the approved semantic source's baseline, Instruction reported result/status, `solution/solve.sh` materialized workspace state, and Judge baseline/no-op path describe the same reference baseline. README identifies the official source and any difference between the reported and Judge protocols. Solution only changes workspace files; it does not train, evaluate, access `/tests`, submit, or write reward.
3. **Agent-facing instruction:** `instruction.md` is layered and scannable, contains Workspace, Reference baseline, Research loop, modification boundary, Evaluation and feedback, and submission checks, and does not burden the Agent with repository URLs, immutable refs, licenses, build provenance, or evaluator internals.
4. **Human maintainer guide:** README is concise enough to read and covers baseline evidence, material protocol differences, environment/evaluation, run/validation, and known limitations without duplicating file inventories or low-level control flow.
5. **Self-contained package:** the Docker build or explicitly contributor-approved real image is usable in principle; available static evidence supports the selected interpreter/platform dependencies and evaluator APIs, while build-only compatibility remains pending execution; every task-owned evaluator, helper, redistributable input, and referenced `/tests/...` asset is included. An approved immutable gated Judge input has a task-owned retriever/manifest and satisfies the Verifier reference's identity, network, credential, scratch, failure, and non-publication contract. There are no placeholders, fake images, undeclared bundles, synthetic runners, or dependencies on the repository that merely contains the skill.
6. **RSI-Harness contract:** task metadata, Work and Judge resources, WORKDIR and Judge trust under the Verifier reference's "Actual isolation model", network policy, timeouts, README run options, Compose usage, any sandbox grant and proposed operator policy under `sandbox-design.md`, and residual trust limitations match the current Harness behavior. Unsupported Terminal-Bench fields or a separate verifier are absent.
7. **Starting-state closure:** trace Dockerfile installs, builds, code generation,
   import probes, repository initialization, and other operations that can write
   WORKDIR. Verify that the baseline representation covers the resulting
   tracked, untracked, ignored, generated, and type-changing paths, remains
   separate from the candidate allowlist, and cannot cause an untouched
   post-build workspace to fail the Verifier's pre-scoring scope/integrity gate.
   Preserve the standard root Work/Agent behavior unless the task deliberately
   requires another identity, and verify any override can access its runtime
   paths. Authoritative manifests, fixed configs, scorer policy, and baseline
   selectors live under `/tests` or in the image outside WORKDIR. Flag
   recursive permission rewrites of large immutable asset trees as an image-size
   and authority risk.
8. **Evaluation and reward:** `tests/test.sh` invokes the real fixed evaluation, uses preinstalled tooling, and performs no runtime evaluator-code, test, dependency, package, or tool fetch. A contract-declared evaluation-service call or approved immutable gated Judge-asset retrieval must use the narrowest matching Verifier network policy, exact endpoints when allowlisted, and runtime credential templates; the gated asset additionally requires its task-owned manifest/retriever, exact identity/digest verification, disposable private scratch, fail-closed no-reward behavior, and no persistence or publication. Do not reject either approved network path as a generic runtime fetch. Correctness gates precede scoring. Formal Judge evaluation has an explicit evaluation batch and per-device memory plan for its declared topology rather than blindly inheriting training settings. Candidate-producing training, fine-tuning, search, distillation, or optimization normally runs in Work and leaves a complete artifact; Judge validates and evaluates it. Treat Judge-side candidate production without an explicit contributor-confirmed exception, irreducible reason, per-submission cost, iteration impact, and execution-validation impact as `MAJOR`; config-only convenience, missing baseline artifacts, fixed seeds, or trust preference do not establish the exception. A valid baseline/no-op remains separately scoreable, while normal candidate submissions evaluate only the candidate and use its absolute metric. Reject an automatic live baseline pass unless the contributor explicitly chose it after reviewing its compute and failure cost; semantic-source wording such as `matched`, `delta`, or `ratio` does not by itself authorize the Generator to make that choice. The primary finite `reward` follows the declared formula and direction and is written exactly once only after complete evaluation. When Ray/vLLM distributed execution needs a routable host address, inspect the actual startup path: it derives the Judge IPv4 at runtime before initialization, rejects zero/ambiguous/invalid results, propagates the value to children, contains no hard-coded address or `0.0.0.0` fallback, and treats bootstrap failure as infrastructure with no reward. When `lm-evaluation-harness` logs samples, verify document completeness comes from `n-samples[task].effective`; any sample processing groups unique `(doc_id, filter)` records, requires every declared filter per document, and consumes one explicit filter aligned with its metric. Missing or malformed result structure must be incomplete/infrastructure with no reward. Do not require either conditional framework check of unrelated evaluators.
9. **Terminal outcomes:** trace baseline/no-op, declared candidate correctness failure, successful scoring, timeout, crash, dependency/infrastructure failure, and incomplete evaluation. Confirm each path produces the declared reward or no reward. After fixed-runtime preflight, attributable compile failure, illegal memory access, and candidate process crash follow the declared candidate-failure behavior; ambiguous crashes remain infrastructure. The candidate-failure scalar must be the fixed protocol's declared outcome, chosen consistently from its score domain and direction rather than assumed to be universal zero; a valid finite reward is a completed Harness submission, while a missing or malformed reward is a Verifier error.
10. **Feedback and integrity:** feedback is complete and actionable by default. Redact only runtime credentials and data that the confirmed feedback contract explicitly keeps hidden; ordinary paths, tracebacks, evaluator diagnostics, Judge control flow, and child-process output are not secret merely because they were not pre-approved line by line. Candidate-owned artifact, configuration, and checkpoint failures identify the exact absolute path, field, failed condition, and useful repair detail; distinct repairs are not hidden behind a broad bucket. Flag a parser only when a concrete bounded input reaches a crash, misclassification, or wrong reward path; do not require a proof of totality over all inputs. Evaluator control flow never mutates `/tests`. If a public candidate self-check exists, confirm only that its documented scope is truthful, read-only, public-only, optional/advisory, and that Judge independently reruns its task-owned authoritative checks. The self-check may cover a useful subset and need not share Judge fixtures, diagnostics, schema, or implementation. Its absence is not a defect. Require anti-hard-coding, anti-fabrication, or anti-overfitting controls only for a concrete path that violates the confirmed task contract; do not invent a broader adversarial-security target.
    Trace child-process stdout and stderr: preserve the complete stream unless
    its actual contents include credentials or contract-declared hidden data;
    selectively capture or redact those contents while retaining actionable
    failure detail. If a
    candidate file is checked against hidden material, diagnostics identify only
    the candidate file and public rule, not the matching hidden row, ID, hash,
    position, or content. For `python -I` or `rsi-isolate`, inspect the actual
    launcher/import/access path; the launcher lives under `/tests` or in the
    image outside WORKDIR, the isolated child can reach every required public path,
    and Judge does not switch users itself.
11. **Truthful handoff:** reported checks were actually run, pending execution checks remain labeled pending, officially reported results remain not yet reproduced where applicable, and no runtime, variance, security, or reproducibility claim exceeds the evidence.

Do not reject a complete task merely because authorized Docker/GPU execution checks remain pending. Do reject a compile-only fixture, a task whose evaluator cannot run from the delivered package, or a task that changes the approved research semantics.

Missing `solution/solve.sh`, a Solution that launches training/evaluation, a
fabricated or protocol-mismatched reported result presented as matched, or a
Judge that scores a different baseline is normally `MAJOR` because it breaks the
approved comparison. Prose density by itself is `MINOR` unless it hides or
contradicts an executable requirement.
