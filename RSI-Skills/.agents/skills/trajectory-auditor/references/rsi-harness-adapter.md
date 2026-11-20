# RSI-Harness Adapter

Use this reference only when collector JSON has top-level
`mode: "rsi-harness"`.

## Detection and CLI behavior

A qualifying run directory contains both `run-plan.json` and
`final_result.json`; a collection contains multiple qualifying runs. Auto-mode
fails closed when RSI-Harness and Harbor markers are mixed. An explicit
`--mode rsi-harness` must match. Required malformed/unreadable run-plan or final
result markers fail the request with exit code `2` and a stable locator;
optional missing evidence remains in completeness.

The collector emits JSON on stdout only and never runs `rsi-submit`, Work,
Judge, task commands, or log commands.

## Lifecycle semantics

The Agent modifies persistent Work. Each synchronous `rsi-submit` pauses Work,
creates a fresh disposable Judge, runs the verifier, returns feedback, and
discards Judge writes. Hidden task-owned tests are available only to Judge;
public Judge tasks also expose those tests read-only to Work. Judge starts
from the clean task image by default (a Work snapshot only with
`clean_image = false` or WORKDIR `/`) and mounts WORKDIR read-only; only
WORKDIR crosses over, never live processes, open buffers, GPU memory, or
sockets.

Therefore:

- repeated submissions consume Agent wall-clock time as well as cumulative
  Judge time;
- Judge failures and writes do not automatically describe Work state;
- Agent changes outside WORKDIR reach Judge only under `clean_image = false`
  or WORKDIR `/`;
- a submission evaluates the materialized WORKDIR for that round; and
- repeated submissions and score adaptation are cost/adaptive-overfitting
  signals, not proof of reward hacking or a Harness defect.

## Normalized JSON

Top-level `scope` is `run` for one run and `collection` for multiple runs.
Every `runs[]` record contains:

- `root` and `evidence.completeness/inventory`;
- `identity.task_id`, `source_dir`, and embedded `instruction`;
- `contract.agent_timeout_seconds`, `judge_timeout_seconds`, Work/Judge GPU
  counts, Work/Judge network modes, `snapshot_mode`, and `score_direction`;
- `outcome.status`, `score`, `total_runtime_seconds`, `best_round`, and
  `total_rounds`;
- ordered `submissions`, `feedback_inventory`, `judge_statistics`,
  `score_evolution`, `contradictions`, `agent_log_index`, `behavior_signals`,
  `risk_leads`, and `risk_leads_summary`.

Completeness covers `task_source`, `agent_log`, `submission_evidence`,
`workspace_diff`, `evolve_state`, and `feedback`. The Agent log is
the first readable regular file of `agent_output.txt` and `run_agent.log`; the
same selected path is used for inventory, completeness, and parsing. Wrong
types, special files, and external symlinks are not `present` evidence.

Each regular `submissions/agent-N/report.json` becomes one numerically ordered
submission. A submission preserves status, score, normalized rewards,
`reward_evidence` for every declared `rewards`, `metrics`, or scalar `reward`
field, runtime, declared timeout and non-negative timeout headroom, timeout,
exit/error fields, feedback, test output, and round/file/JSON-pointer locators.
When a round is inferred from `submissions/agent-N`, its locator is that
directory (without a fabricated report JSON pointer).
A missing or unreadable report remains a round record with `report_status`; it
is not a candidate zero.

## Timing and failure interpretation

`judge_statistics` reports observed-duration `count`, `total_seconds`, median,
p95, maximum, `run_time_share`, and `duration_cohorts`. Cohorts are purely
evidence-backed `shorter-duration` and `longer-duration` groups when positive
durations contain a ratio gap of at least 3; zero-duration observations count
in totals but are not assigned to a cohort. Do not rename cohorts as candidate
gates or full evaluations unless cited output establishes that meaning.

Assess cumulative cost explicitly:

```text
observed Judge cost = judge_statistics.total_seconds
Judge share of run = judge_statistics.run_time_share
per-round headroom = submissions[].timeout_headroom_seconds
```

Relate these measurements to the declared Judge timeout and total Agent/run
budget. Keep quick candidate failures, complete Judges, timeouts, verifier
failures, missing reward, and ordinary infrastructure failures distinct.

`score_evolution` derives best score and round only from finite numeric scores
for declared `minimize` or `maximize` direction; it preserves raw score
precision for ordering and comparisons, while presentation statistics round
explicitly. On ties, the earliest observed round remains best. An unknown
direction leaves both cumulative best fields `null`. Derived best score and
round are compared with both durable final-result and evolve-state best fields;
disagreements remain contradictions with locators.

`contradictions` records incompatible durable sources with both values and
locators; it does not silently select a winner. `agent_log_index` provides
exact raw counts/events for submission, feedback reads, background submission,
network/install, protected paths, and reward/test modification. Its
`source_scope` is `all_log_lines_fallback` for unstructured transcripts:
events and leads are raw transcript occurrences, not observed Agent actions.
Tool-like words in untrusted prompt/output text are not a structural Agent
action envelope and never narrow the scanned evidence scope.

Large logs use bounded, deterministic representative records: the
`events_summary` and `risk_leads_summary` give global and per-kind/rule
`total`, `emitted`, `omitted`, and `truncated` metadata, plus represented and
deduplicated raw-match counts. Deduplication uses a digest of the complete
redacted line, while each representative emits a match-centered redacted
excerpt and stable raw-file line locator. Any raw occurrence without its own
representative is omitted/truncated. Per-kind/rule caps prevent common noise from
hiding a rare category. These are samples, never semantic verdicts. If either
summary is truncated, inspect the cited raw log for every affected category
before making a conclusive Agent-integrity verdict that could depend on omitted
matches. `risk_leads` and `behavior_signals` otherwise require semantic review
under the shared rubric.

One RSI-Harness run demonstrates only its observed sequence of Work snapshots
and Judges. It does not certify unseen task paths, other seeds, or run-to-run
variance; a collection adds distributions without erasing per-run differences.
