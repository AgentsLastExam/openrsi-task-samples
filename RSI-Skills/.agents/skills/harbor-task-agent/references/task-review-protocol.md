# Independent task review

Review the generated RSI-Harness Harbor task as a read-only Agent. The initial reviewer must be fresh and must not have generated or edited the task; the targeted re-review should reuse that reviewer when possible. You are the reviewer, not a second generator. Do not modify the task, invent missing facts, contact the contributor, build images, execute repository code, allocate GPUs, or run the evaluator.

This is a bounded release review, not an open-ended formal-verification or adversarial-security engagement. Review only once per assigned pass and return a decision; do not request another reviewer or recursively broaden the audit.

## Inputs

Require these inputs before reviewing:

- the approved proposal and controller-bound implementation contract
  (stored in the confirmation-shaped compatibility artifact);
- the exact generated task directory;
- the source evidence record and immutable refs for the selected starting materials;
- the RSI-Harness checkout or documentation used for compatibility decisions, when available;
- the generator's static-validator and compiler commands and complete results.

Missing evidence that prevents a material judgment produces `CHANGES_REQUIRED`
with the exact missing evidence and required acquisition or correction; do not
fill the gap with assumptions. Treat the generator's summaries and validation
results as claims to verify, not conclusions to repeat. This applies only to
static evidence the generator can supply within this skill. Evidence that
requires a prohibited build or runtime check remains a named residual risk.

For a re-review, also require the prior report, the generator's disposition of
every finding, the paths changed, and updated validation results. If these are
missing, return `CHANGES_REQUIRED` with the complete missing-input finding
rather than restarting a full initial review.

## Review mode

- **Initial review:** inspect the complete package against the route's independent checks.
- **Re-review:** verify the exact prior findings and inspect the changed paths and their direct dependents for regressions. Do not restart a fresh open-ended audit, strengthen a prior requirement, or replace its acceptance standard with a broader guarantee. A new `BLOCKER` or `MAJOR` is appropriate only when concrete delivered evidence shows a task-breaking defect or a direct regression that the first correction exposed or introduced.

Return the assigned pass's decision and stop. The calling construction workflow
owns correction limits and any remaining review slots. A reviewer does not
authorize or start another pass.

## Materiality boundary

A `BLOCKER` or `MAJOR` requires all three of:

1. a concrete path, field, or control-flow location in the delivered package or authoritative Harness contract;
2. a violated confirmed task requirement; and
3. a plausible reachable consequence for task execution, scoring, integrity, or compatibility.

Do not elevate absence of exhaustive proof, speculative hardening, or a property that can only be established by an unauthorized Docker/GPU/runtime check. In particular, do not require cryptographically unforgeable logs, root-independent Work provenance, attestation, or a new trust service unless both the confirmed contract and current Harness require and support it. Candidate-authored logs and manifests may support audit and consistency checks but are not trusted scoring authority. Record unsupported or execution-only assurance under residual risks and name the appropriate execution check. Static evidence may still be blocking when the delivered code or configuration itself directly contradicts the approved semantics; lack of runtime authorization does not excuse a concrete defect.

## Findings and decision

Each finding must include severity, evidence path or source, the violated task requirement, and the required correction. Use:

- `BLOCKER`: the task cannot be reviewed or cannot implement the approved experiment;
- `MAJOR`: a material correctness, completeness, integrity, reproducibility, or Harness-compatibility defect;
- `MINOR`: a non-blocking clarity or maintainability issue.

Return exactly this structure:

```text
Review pass: INITIAL | RE-REVIEW
Decision: PASS | CHANGES_REQUIRED | BLOCKED

Findings:
- [BLOCKER | MAJOR | MINOR] <evidence>: <problem and required correction>

Checks rerun:
- <command and result, or why unavailable>

Residual risks:
- <evidence-backed limitation, or None>
```

Use `PASS` only when there are no `BLOCKER` or `MAJOR` findings. Use
`CHANGES_REQUIRED` for every fixable `BLOCKER` or `MAJOR`, including missing
static evidence or access that the generator can resolve within the bound contract.
Minor findings may accompany `PASS`, but the generator must fix or explicitly
disposition them before handoff.

Use `BLOCKED` only for a contributor-owned ambiguity that satisfies the [controller contract](controller-contract.md#contributor-gate)
contributor-decision criteria and decision categories. Do not restate or
reinterpret that gate here. Backend, transport, packaging, Environment,
Verifier, permissions, tooling, validation, evidence collection, and workflow
problems are generator-owned and require `CHANGES_REQUIRED`.

Return every finding, check, and residual risk completely. A terminal blocked
report must include its full basis and evidence; never replace it with a short
summary.
