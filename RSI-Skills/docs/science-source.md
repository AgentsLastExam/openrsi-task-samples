# Science integration provenance

The initial Science skills were imported from OpenRSI-X commit
`b2d77e75471d344cec31bc243d59df3235eda5fe`, under
`science-rsi/RSI-Skills`. That initial import bundled Judge v7, SHA256
`474448d9408cd3bc8b1fa5cf7cb1deb59b81b31a4055cf8175db1f94b6fe8867`.

Interview adaptations reuse intake answers, preserve an already approved
contract, support the Index destination, and embed portable schema references.
The public Index mirror links to the pinned public generation references;
the private worker installs both Science and generic generation skills.
The published validator bundle carries the Science execution overrides.

Both Draft branches merge current main. This integration changes no Harness
implementation. `RSI_SCIENCE_PIPELINE_ENABLED` must explicitly equal `true` in
both repositories before Science automation is enabled. No deployment settings
were changed during development.

The retained EDA Discussion was tested through independent Stages 1–6 preparation.
It stopped before READY on an overly strong interpretation of Judge error handling;
that blocker conclusion has been withdrawn (see the dated report correction). No task
was generated. See the [failure evidence](science-forward-test-20261023/forward-test-report.md).
This result must not be represented as successful task generation or execution.

## Runtime synchronization for Discussion #46

The failed generation run [40593843031](https://github.com/OpenRSI-Foundation/RSI-Skills/actions/runs/40593843031) checked out Skills `59d6aff8f90f1e75c96435045708b7895ab1e110`. It bundled Judge v7 and a public validator with SHA256 `0e04ed58880f50c3437ea986a3223ec403479a53426a7ea73281c97062c8c6b6`. That pair cannot implement the approved mandatory per-rubric check bindings. Proposal review passed; preparation stopped before task generation.

The Science generation skill, references, validator and tests are now synchronized from official X main commit `96561416a98c0fdd021d5fd613a9c724bccf8ba3` (PRs #43/#44), retaining Skills' Python dependency instructions. Judge v8 is copied byte-for-byte, SHA256 `7392d8b1990f1d8077ec60da521f97ce141f4557ac1834add09142fd1a9987e0`; the matching validator SHA256 is `b46af06cbb3ad848246d07414b0bcb2ce5f42ba50da11b5571eb4b5ac1a7e05f`. Existing published tasks and their pinned libraries are unchanged. Adoption requires explicit required-check bindings; passing a checker never independently awards scientific credit.

Assumption invocation failures can return `FAILED` with diagnostic evidence and a recovery handoff. The controller raises an operational failure before writing confirmation, state or result bindings. `BLOCKED` remains reserved for a genuine contributor decision. This transport status neither grants readiness nor starts execution or research.

## Large raw-evidence transport (Discussion #46 retries)

The subsequent failed runs 40597276331 and 40597360603 correctly loaded release 8 but could not stage the raw candidate into the fixed 256 MiB public-Judge tmpfs. Release 8.1 is synchronized with X PR #48, commit `945989639b07fced0d57179f433571d5dfd936b7`; its exact library SHA256 is `89c778e5b458fd679fc5bc7e92c0dbeba0be40ba7da0936d450940a696ff1c23`.

This opt-in interface streams the complete frozen raw candidate to disk, grants trusted checkers read-only access to it, and stages a bounded explicit model-review selection with a full raw hash inventory and omission disclosure. Required recomputation and checker bindings remain mandatory. Raw data is not replaced by candidate summaries. The source and frozen candidate are rechecked before scoring, and storage exhaustion yields infrastructure/no reward. Existing tasks keep their immutable libraries.

Validation: 307 Linux root/UID Science tests passed, 12 platform-conditional skips, 338 subtests passed; a 300 MiB toy raw submission completed under an actual 256 MiB noexec tmpfs and private 0700 logs; 33 pipeline/boundary tests passed. This does not establish #46 throughput or execution readiness. No General, Harness, Index, workflow or AWS configuration changes are needed.
