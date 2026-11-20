# Prior validation — direct X ingress, 2026-10-24

These results apply to the earlier direct-ingress implementation. They are retained as
history, not proof of the new central intake or live X generation. Current central
Skills-owned intake checks are recorded in `docs/x-science-skills-validation.md`.
The intermediate Index-owned intake was superseded and is not required.

## Results

- Skills targeted suite: **598 passed, 210 subtests passed**. Covers controller state,
  dispatch/source validation, worker/reset workflows, Index end-to-end controller
  scenarios, publication, recovery, Science validation and shared planner adapters.
- Source-profile suite after adding actual workflow payload execution: **6 passed**.
- X ingress: **16 passed** (classification, labels, feature flags, origin/category
  rejection, author gate and default-off workflows).
- X controller E2E: **2 passed** (automatic Pass through private publication/reply and
  duplicate suppression; genuine contributor blocker without premature acceptance).
  These reuse the real controller with synthetic GitHub/Agent/generated-artifact
  boundaries. The retained Science contract exercises ingress, but no model generated
  an EDA package, no real repository was published, and no scientific result was tested.
- Five operational workflow YAML files and all Shell blocks parse; 36 embedded Python
  blocks parse. Changed repositories pass `git diff --check`.

## Linux CI — completed

[Successful full CI run](https://github.com/OpenRSI-Foundation/RSI-Skills/actions/runs/40142546330)
on Skills commit `a7d80ba`:

- Automation, publication and cross-repository dispatch: **1253 passed, 2 skipped**.
- Skills and validators against the Index Harness: **282 passed, 1 skipped,
  691 subtests passed**.
- Existing conditional skips remain; no failing test was skipped to obtain this result.
- Source/recovery regression selection locally: **88 passed**.
- X controller E2E re-run: **2 passed**, with mocked external/model boundaries.
- Five operational workflow files and **118 shell blocks** parsed successfully.
- Both changed skill entrypoints passed skill-creator quick validation.

The first Linux run exposed and led to fixes for a divergent shared planner copy,
Science's documented sibling/YAML dependencies missing from portability checks, and
a `/proc` test observation race when the process disappears during a read. The new
checks allow only explicitly listed Science dependencies; standalone skills retain
the original constraints. The feature Dockerfile adds python3-yaml; its presence in the live AWS image has not been verified.

The recovery review also found that adding an origin marker to every run title broke
Index's exact-title reconciliation. Index titles now remain unchanged; X titles carry
an X marker, and X retry reconciliation matches it. Tests cover existing X runs,
same-number Index runs, and a lost dispatch response without a duplicate POST.

These results supersede the earlier Mac-only full-suite limitation. They do not prove
live App permissions, credentials, AWS generation or actual task publication. No bot
service, App, secret, Discussion, feature flag or default branch was changed. Branch
pushes and the existing test-only CI workflow were the only remote actions.

## Reproduce

Use Python 3.12 with pytest, PyYAML, jsonschema and the existing project test dependencies.
Run Skills tests from the Skills checkout; put its Python environment first on PATH so
Shell subprocesses use the same Python. Set RSI_PUBLIC_CHECKOUT to the paired Index
checkout for ordinary Index controller tests.

For X E2E, set RSI_SOURCE_REPOSITORY=OpenRSI-Foundation/OpenRSI-X,
RSI_SCIENCE_PIPELINE_ENABLED=true and RSI_PUBLIC_CHECKOUT to the paired X checkout, then:

    python -m pytest -q automation/tests/test_end_to_end.py -k actual_public_pass

This variable points the TEST harness to the X ingress helper. Production public Harness
provenance remains pinned independently to Index. Run X ingress checks from X:

    python -m pytest -q checks/test_science_bot.py

Run Skills source and recovery coverage:

    python -m pytest -q automation/tests/test_source_profiles.py automation/tests/test_github_recovery.py

No GitHub token, model credential, live Discussion change or service deployment is needed
for these offline tests. Current integration boundaries are listed in x-science-bot.md / X-SCIENCE-BOT.md.
