# Ordinary Harbor Adapter

Use this reference only when collector JSON has top-level `mode: "harbor"`.
Ordinary Harbor lifecycle semantics are not RSI-Harness Work/Judge semantics.

## Detection and CLI behavior

A qualifying trial directory has a structurally trial-shaped `result.json`.
Markers below Agent, verifier, workspace, tests, Solution, submission, or
feedback artifact boundaries are not roots. A requested directory may be a
trial or a job containing child trials. Auto-detection fails closed when Harbor
and RSI-Harness markers are mixed. An explicit `--mode harbor` must match the
detected evidence. `--task-dir` is optional and must be absolute. A file input
is accepted only for a recognized marker and binds to its parent root. A direct
marker or directory is refused only when it is within an artifact boundary of a
structurally qualified enclosing run; an unrelated ancestor directory with the
same name is not an artifact boundary.

The collector writes normalized JSON only to stdout and returns code `2` with
an `error:` diagnostic for collector failures. It never executes evidence.
Required malformed/unreadable `result.json` markers fail the entire request
with a stable file/JSON-pointer locator; optional missing evidence stays in
completeness.

## Normalized JSON

The top level contains:

- `schema_version`, `mode`, `scope`, and `input.path/resolved_root`;
- `evidence`, which is aggregate job evidence only when `job` exists; otherwise
  it is a compatibility/first-run alias that must not drive job-wide
  conclusions;
- `runs`, containing leaf trials in deterministic path order; and
- for a requested Harbor root with aggregate `result.json` plus child trials,
  `job`, containing the root aggregate `result` and evidence inventory.

`scope` is `trial` for one ordinary leaf trial and `job` for multiple trials or
an aggregate job root, including a one-child job. The aggregate `job.result` is
context, not another trial.

Each trial in `runs` contains:

- `root` relative to the input root;
- `evidence.completeness` and `evidence.inventory`;
- `timings.total_seconds`, `environment_setup_seconds`,
  `agent_setup_seconds`, `agent_execution_seconds`, and `verifier_seconds`;
- `outcome.reward`, named `outcome.rewards`, and
  `outcome.exception_category`;
- `task_source`, `action_index`, and `risk_leads`.

Use `runs[].evidence` for every per-trial decision, including completeness and
all three verdicts.

Completeness records `task_source`, `agent_trajectory`, the four individual
`verifier_stdout|stderr|reward|exception` sources, aggregate
`verifier_evidence`, and `workspace_diff`. Inventory entries carry `kind`,
`status`, and a `locator`.

## Phase and evidence semantics

Treat the timing fields independently:

| Field | Meaning |
| --- | --- |
| `environment_setup_seconds` | Observed Environment setup phase. |
| `agent_setup_seconds` | Observed Agent setup phase. |
| `agent_execution_seconds` | Observed Agent execution phase. |
| `verifier_seconds` | Observed verifier phase. |
| `total_seconds` | Result-level elapsed duration, not necessarily a sum reconstructed by the auditor. |

Durations come from supported explicit duration fields or ISO-8601 start/end
pairs. Complete multi-step phases may be summed; incomplete, reversed, or
mixed-timezone observations remain `null`. Do not turn unavailable timing into
zero.

Task-source resolution precedence is `--task-dir`, `task_id.path`,
`config.task.path`, then the retained trial `task/` directory.
`task_source.attempts` preserves failed earlier candidates;
`status: unresolved` is evidence missing for specification comparisons. A
resolved source includes `source`, requested and resolved paths, and
`within_input`; inspect needed files read-only and cite them directly.

`action_index` normalizes ATIF steps/tool calls, structured observations,
timestamps, and embedded `subagent_trajectories`. Its locators include file,
JSON pointer, and step. Message-only records remain timeline context, but
`risk_leads` scan only Agent-originated actual tool invocations. They may flag
reward/test/evaluator writes, path-like Solution reads, external fetch/install,
score fabrication, or prohibited-path actions; every lead still requires the
shared rubric's semantic evidence chain.

Missing ATIF does not erase observed timings or task/verifier evidence, but the
Agent-integrity verdict is `INCONCLUSIVE`. Verifier stdout, stderr, reward, and
exception artifacts are complementary; distinguish a verifier failure from an
Agent failure and from an infrastructure failure.

A completed trial proves only its observed path. A job report preserves every
trial's completeness, timings, outcome, and verdict rather than treating one
successful child as certification of the rest.
