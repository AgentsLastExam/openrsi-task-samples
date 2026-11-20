# Skills-owned X Science intake validation — 2026-10-25

## Scope

Branch: `codex/x-science-skills-intake`. The implementation extends the existing
Skills X-source support and moves intake, proposal review and X recovery notices
into Skills. It requires no Index code changes or new Secrets. See
`docs/x-science-bot.md` for the route and activation boundary.

All model, GitHub mutation and publication boundaries in the offline tests are
simulated. The separate read-only App probe and rollout-preparation settings are
recorded below. No live Science review, task generation, AWS service update, task
execution validation or research is claimed by these test results.

## Local results

- **297 targeted tests passed**: Skills intake, six-gate proposal review, recovery
  notices/controller, workflow contracts, source profiles, queue discovery, Science
  pipeline and the retained-proposal controller/publication lifecycle.
- **5 workflow YAML files and 109 Bash blocks parsed**; Python Science modules and
  the strict JSON output schema parsed; `git diff --check` passed.
- Independent reviews found no remaining blocker after adding explicit unresolved
  delivery guidance, isolated failure feedback and correct cleanup conditions.
- A broad Mac run exposed existing Linux/filesystem assumptions (case-sensitive
  filenames, Unix-socket path limits, GNU `timeout`, `systemd-analyze`). New workflow
  context and phase-count regression failures were corrected and the targeted
  regression suite passed. Full Linux CI is the authoritative full-suite check;
  no existing test was skipped to hide a failure.

The retained private Discussion fixture exercises actual scanner, review staging,
trusted result validation, Pass publication, generation authorization, controller,
repository assembly, Publisher and X reply logic. The model returns a synthetic
review and generated task; passing this test does not establish the scientific
quality of an EDA task or prove live service operation.

## Linux CI

The existing `Discussion automation checks` workflow passed on GitHub-hosted Ubuntu:
[run 40161590690](https://github.com/OpenRSI-Foundation/RSI-Skills/actions/runs/40161590690),
testing code commit `d423dc4e98ddcabfea2dfa779b5f679000d8dec8`.

- Automation, publication assembly and dispatch: **1380 passed, 2 skipped**.
- Skills and task validators against the public Index Harness: **282 passed,
  1 skipped, 691 subtests passed**.
- The new Skills-only route tests are included without an opt-in Index checkout.
- The Mac filesystem/Linux-tool failures did not recur on Linux. No tests were
  removed or newly skipped to obtain the passing CI result.

The only remote writes were the Skills feature-branch push and dispatch of this
test-only workflow. The workflow ran only its GitHub-hosted `test` job; it did not
enable intake, invoke the AWS generation workflow or use App/model Secrets. Index
received no code changes or pushes. Subsequent validation-document-only commits do
not change the tested code.

## Reproduce

Use Python 3.12 with pytest, PyYAML and the existing project dependencies. Put its
bin directory first on PATH so shell subprocesses use the same Python. From Skills:

```sh
# Only the existing General/Harness regressions need this unmodified public checkout.
export RSI_PUBLIC_CHECKOUT=/absolute/path/to/unmodified-index-main
python -m pytest automation/tests -q
```

The new route itself requires no external checkout variable:

```sh
python -m pytest -q \
  automation/tests/test_science_intake.py \
  automation/tests/test_science_proposal_review.py \
  automation/tests/test_science_recovery_notice.py \
  automation/tests/test_central_x_route.py \
  automation/tests/test_skills_intake_ci.py
```

No GitHub or model credentials are required. The previous optional
`RSI_CENTRAL_INTAKE_CHECKOUT` and `central_intake_ref` CI input have been removed.
Existing General/public Harness tests retain their usual read-only Index dependency.

## Validation dependency follow-up

Code commit `014307b7eb7564360c6ed8d9400c9caecc5d64d0` adds independent YAML
dependency preparation to generation and publication. Each job checks the actual
validation interpreter, installs `python3-yaml` only when absent, and verifies the
import again. A failure stops that job before model generation or publication.
Restored generation work and publisher-only reruns cannot skip preparation.

- Local targeted regression suite: **141 passed**.
- **12 new tests** cover both jobs: preparation precedes credentials/models and all
  validator calls; an existing dependency needs no install; missing YAML is installed;
  update failure, install failure and an import still failing after installation all
  stop execution. The tests execute the workflow shell with package commands stubbed;
  they do not install packages on the developer machine or AWS.
- All **5 workflow files and 111 shell blocks** parsed; `git diff --check` passed.
- Independent review found no blocking issue. The General routing and validator
  selection remain unchanged.
- The full existing Linux CI passed on that exact code commit:
  [run 40165471512](https://github.com/OpenRSI-Foundation/RSI-Skills/actions/runs/40165471512).
  Automation: **1392 passed, 2 skipped**. Skills and task validators: **282 passed,
  1 skipped, 691 subtests passed**. Only the GitHub-hosted test job ran; no AWS
  worker, model, publication or intake activation was invoked. These results cover
  that YAML dependency change; later rollout safeguards need their own validation.

## Read-only live evidence

The separate Dispatcher probe passed with the existing Skills credentials:
[run 40162142886](https://github.com/OpenRSI-Foundation/RSI-Skills/actions/runs/40162142886).
It verified App ID 4721730, an X-only token, requested `discussions:write` permission,
repository contents, organization member access and the retained Ideas Discussion 34.
No Discussion write was exercised, no model/worker started, and the token was revoked.
No additional App grant or new Secrets are required for that checked access.

Existing successful AWS jobs confirm task generation and the established queue
interface, not the current supervisor source revision. The historical host checkout
in [PR 22](https://github.com/OpenRSI-Foundation/RSI-Skills/pull/22) and the rollout plan
in [PR 23](https://github.com/OpenRSI-Foundation/RSI-Skills/pull/23) do not establish a
current deployment. This unknown host revision is not a hard prerequisite for the
first controlled normal-path test using the established AWS queue. Full X automatic
recovery still needs deployment evidence or a focused read-only host check; a complete
machine inventory is unnecessary.

## Controlled rollout preparation

At this checkpoint, [PR 27](https://github.com/OpenRSI-Foundation/RSI-Skills/pull/27)
is open and Draft. Both `RSI_X_BOT_ENABLED` and `RSI_SCIENCE_PIPELINE_ENABLED` are
`false`; `RSI_X_INTAKE_DISCUSSIONS=34` is prepared. No Secret or AWS deployment has
changed. Discussion 34 is open in Ideas, has no existing comments or approval/pending
journals, and its actual canonical contract passes structural validation. A new UTC
start time with this explicit allowlist selects the historical proposal while ignoring
older command comments. The scanner allowlist does not restrict separate direct worker
dispatches by authorized repository writers.

The rollout title safeguard identifies new X runs as `Science #34 ...` with the X
origin suffix. Updated code accepts new and previous X titles. The inspected legacy
recovery parsers only extract a Discussion number from `Discussion #...`, so the new
title prevents those versions from sending an X failure notice to the same-number
Index Discussion or automatically retrying that Science run. This is a bounded
compatibility safeguard, not a supervisor deployment or proof of full recovery.
In particular, historical `ca6d3f6` behavior around non-model failure log inspection
and the shared GitHub-transient recovery gate remains unchanged; no arbitrary-host
zero-impact guarantee follows from the title change.

## Remaining acceptance and operational limits

First test only Discussion 34 through real Science review, generation, validation,
independent review, publication and X reply using the existing AWS service. Preserve
the allowlist before enabling the flags: manual check mode shares the schedule's
enablement flags and cannot guarantee that no real scan starts after activation.
Record this normal-path result separately from full automatic-recovery acceptance.

Validate the actual recovery adapter and interruption/retry behavior separately before
claiming that X automatic recovery is supported. The host supervisor SHA cannot be
inferred from an Actions checkout SHA, and an unknown SHA alone does not establish
that a restart or image rebuild is necessary. No full-rollout, execution-validation or
formal-research acceptance is included in the controlled generation test.

The scanner never blindly repeats a dispatch whose delivery is uncertain. If it
crashes after recording pending but before a real workflow exists, a deduplicated
notice requests maintainer reconciliation. `/task` cannot repair that case. Exact
journal-repair guidance is in the route document. A failed existing review run can
be rerun; a model error is never converted into a scientific Reject.
