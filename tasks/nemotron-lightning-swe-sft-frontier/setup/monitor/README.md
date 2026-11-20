# Operator monitor of pilot and official runs

Operator tooling for the pilot ladder (decision 17): every rung runs the
real setup with unofficial fast rounds (run kind `pilot-fast`, decisions
25, 26, 28 a and 30: the mini 50, each item 3 times with the official
limits, about 2 to 4 h each) and ends cleanly after its Nth
scored round or when the operator stops it; between rungs the operator
reviews how the agent worked and refines the Work side only. The official
run (run kind `official`) is watched the same way. This directory holds the
two tools that ladder needs:

* `watch` ends a run cleanly after its Nth scored round (17 b);
* `report` and `live` merge every operator record into one timeline with
  alerts and a short plain text digest per period (17 c), including the Work
  agent's Claude subscription use and the services supervisor's tunnels.

Standard library only (Python 3.11 or later). Nothing here is part of Work
or the Judge, nothing reads `/workspace`, and nothing writes outside the
output directory given to it. The only action on a run is the harness's
own end of a run (below). Run from the task root:

```
python3 setup/monitor status --run-dir RUN_DIR --after 1
python3 setup/monitor watch  --run-dir RUN_DIR --after 1 --run-kind pilot-fast [--dry-run]
python3 setup/monitor report --config FILE --out DIR [--period 60] [--utc-offset +09:00]
python3 setup/monitor live   --config FILE --out DIR [--sample]
python3 setup/monitor sample --out FILE --interval 60 --disk /tmp
```

`RUN_DIR` is the harness run directory (`RUN_INFO.json`, `control/run.json`,
`leases/<run id>.json`). Copy `config.example.toml` outside the repository
for the site values.

## Ending a run after its Nth scored round (`watch`)

A scored round counts when all three hold:

1. the harness recorded it: `submissions/agent-K/report.json` has status
   `completed` and its feedback holds the Judge's
   `d153 status=complete mode=score` line;
2. the Judge's own operator run record (`rounds.jsonl` in the directory the
   site profile binds into the Judge alone at `/run/d153-judge`) holds the
   `scored` event of that round, of the same run kind: the event's start
   plus the interval the round printed (`d153 interval ... interval_sec=`,
   8 h, or 1 h for `pilot-fast`), rounded up to whole seconds, equals the
   `next_earliest_utc` of that line;
3. the round is over: the lease is back in phase `agent_running` and Work
   is not paused.

Two run kinds count, `official` and `pilot-fast` (`--run-kind` takes
either). Decision 28 a retired `pilot` and `pilot-raw`: the Judge no longer
runs them, the watcher never counts them, and a run record that holds any
kind other than these two is refused (exit 2, no signal), with or without
`--run-kind`, so that the watcher never waits on rounds it would not count.
A `pilot-fast` round reports raw values only: its complete line ends with
`reward_is=raw_A` (the reward is raw A, there is no S), and every one of its
lines ends with `label=unofficial`, which the watcher and the timeline
accept on every line they read (`run.py`, `sources.py`). Interval refusals
(`d153 status=not_scored`) and rounds without a score (invalid candidate,
Infrastructure) never count. With `--run-kind` a run record of the other
kind is refused the same way. `status` also reports how many counted rounds
were raw and how many were labeled unofficial.

How the run ends: the RSI Loop stop hook blocks voluntary exits, so a run
ends when its Agent process ends. At the Agent deadline the harness sends
SIGTERM to the Agent's process group and SIGKILL 10 s later
(`cluster/bluevela/runtime.py`, `_run`); the coordinator then closes the
submission service (an accepted round drains), retires Work's sandboxes,
finalizes the artifacts and ends the run as `completed` because a round
completed (`runtime/coordinator.py`). `watch` sends the same signals to the
same process group at a moment when no Judge round runs. It never cancels
the job (the run would end `cancelled`) and never writes to the run. The
harness option `max_submissions` does not fit: it only refuses later
submissions while the Agent runs on to its deadline, and it counts interval
refusals and invalid candidates too. Checked with real Apptainer containers
as Agent and Judge: an Agent that ends on SIGTERM leaves no process behind;
after a SIGKILL, Apptainer's two FUSE helpers (their own process groups)
stay until the job ends. The harness deadline sends the same signals, so the
same holds there (INFERRED).

Finding the Agent: the lease names the coordinator pid, which must be the
harness engine of this run's payload (`-m rsi_harness.cluster.bluevela.engine
--payload RUN_DIR/control/run.json`). Exactly one session leading child of
the engine may have the Work mounts (`/home/agent`,
`/run/rsi-harness/feedback`) or run the agent launcher, and none of the
Judge mounts (`/tests`, `/logs/verifier`); anything else is refused without
a signal. Apptainer replaces the leader's command line with `Apptainer
runtime parent: <image>`, so the mounts come from the container's own init
(the leader's child in another mount namespace, whose `mountinfo` lists
every bind target; a process of the runtime that the Agent cannot change).
Command lines are only classified, never printed (they can carry the
submission token).

Where it runs: the decision needs only shared storage; the signal must come
from the run's node. `watch` runs anywhere; outside the run's job it runs
`stop` on the node with the site profile's remote launcher
(`srun --jobid=<run job> --overlap ...`, the same arguments the harness uses
for its node steps). `stop` checks everything again just before the signal
and never signals a paused Agent. If a round pauses Work right after the
SIGTERM, no SIGKILL follows and the pending SIGTERM ends the Agent when the
harness resumes Work after that round (that run then ends after N + 1
rounds; the `ended` line says so).

`--dry-run` does everything except the signals and exits 0 once it has
found the Agent. Exit codes: 0 stopped and finalized (or the run ended after
the target), 1 one attempt could not act, 2 refused (a multi node run, a run
record of the other or of an uncounted run kind), 3 not ready (`--once`),
4 the run ended other than `completed`, 5 no `final_result.json` within
`--final-wait` (plus the task's Judge round timeout when a round paused the
Agent right after the signal), 6 `--max-attempts` failed attempts (a remote
step that does not run counts as one), 7 the run ended before the target.
Each step prints one JSON line (`--log FILE` keeps a copy).

A pilot rung that ends after its 20th fast round (checked once without a
signal first), and an official run watched to its 15th round:

```
python3 setup/monitor watch --run-dir RUN_DIR --after 20 --run-kind pilot-fast --dry-run --once
python3 setup/monitor watch --run-dir RUN_DIR --after 20 --run-kind pilot-fast --log WATCH.jsonl
python3 setup/monitor watch --run-dir RUN_DIR --after 15 --run-kind official --log WATCH.jsonl
```

To stop a rung earlier (for example when the agent stops climbing), start
the watcher again with `--after` equal to the rounds scored so far; it
still never signals during a round.

## Timeline, alerts and digests (`report`, `live`)

Sources (patterns are globs; `@node/` patterns are relative to the run's
node scratch, `RSI_HARNESS_NODE_TMP`, where Work's `/tmp` is `work/` and a
Judge round's `/tmp` is `judge/round-<digest>/`):

| Source | What | Default |
|---|---|---|
| `transcript_gateway` | the egress gateway's operator transcript of the agent route: every request and response, so the prompt, tool results, assistant text, thinking, tool calls with their commands, usage and API errors with exact times; from the answers' headers also the Claude subscription's use and every 429 of the route (events of source `subscription`, below) | `[agent.transcript] dir` of the gateway config |
| `transcript_sessions` | Claude Code's session files in the agent home (one entry per content block, with times and API error details) | `RUN_DIR/agent-home/.claude/projects/*/*.jsonl` |
| `transcript_stream` | the harness Agent output (`--output-format stream-json`, no times) | `<log leaf>/agent_output.txt` |
| `node` | GPU, CPU, memory and disk samples (`sample`, or `live --sample`) | `OUT/node-samples.jsonl` |
| `sandbox` | the d153 sandbox backend's `sandboxes.jsonl` and `faults.jsonl` of Work dev runs and Judge shards | `@node/work/d153-dev/*/records/`, `@node/judge/round-*/d153/shards/*/records/` |
| `gateway` | the gateway's `logs/*.jsonl`: refusals and errors of the access log, agent completions, provider tool strips, events, Hub discovery, previews, downloads and receipts with row screening, PyPI, arXiv, teacher calls with charged tokens and USD | `<state_dir>/logs` of the gateway config |
| `image_gate` | the image gate's pull log | `[gate] log` of the image gate config |
| `tunnels` | the operator services supervisor that keeps the public tunnels in front of the gateway and the image gate: its log, its health log and its tunnel state file (below) | `[tunnels] log`, `health` and `state` (no derived default) |
| `dev` | Work dev runs: `dev-run.json`, `summary.json`, the ledger tag log and the model traffic rows | `@node/work/d153-dev/*` |
| `ledger` | engine token ledgers and ledger tag logs of Judge rounds | `@node/judge/round-*/d153/serve/ledger`, `.../shards/*/ledger-tag.jsonl` |
| `run` | `started_at`, submissions with the Judge's feedback lines, the Judge's step lines while a round runs, the run record, lease changes (phase, pause, live sandbox envs per phase), `final_result.json` | `RUN_DIR` |

The transcript sources overlap; the first one to report a tool call, tool
result, text or model call wins, so exact times come first and nothing is
counted twice.

Alerts (thresholds in `[alerts]`, defaults in `alerts.py`):

| Rule | When |
|---|---|
| `gpu_idle` | GPUs at or below `gpu_idle_util_pct` for `gpu_idle_minutes` (MIG slices report no utilization and never alert) |
| `repeated_command` | the same tool call `repeat_command_count` times within `repeat_window_minutes` |
| `repeated_error` | the same failure `repeat_error_count` times within the window: a failed tool result, a sandbox fault, a gateway error on one route and path, a PyPI upstream error, an API error, a teacher upstream error |
| `rate_limit` | 429 and 529 answers on the agent route, the Hub, PyPI and arXiv, the agent's own rate limit messages (a subscription window), teacher upstream 429s, image gate throttling, sandbox quota waits (an agent route 429 also raises `subscription` or `agent_429_no_unified`, which say whose it was) |
| `budget` | the Agent wall clock at 50, 80 and 95 percent, teacher tokens and USD against each route's budget, USD groups (one aggregator key shared by several routes), budget refusals, Work at its sandbox cap, node disk and memory headroom |
| `red_line` | provider side tools stripped or refused on the agent route, receipt rows dropped by leakage or generator screens, screened previews, refused packages and Hub requests, teacher answers refused (excluded model, another provider), image gate refusals |
| `interval_refusal` | a submission refused by the scored round interval (8 h; 1 h in a `pilot-fast` run) |
| `round_failed` | a round that ended without a score (Work's check only submissions, `d153 status=not_scored reason=check_only`, score nothing by design: the timeline shows them as `check_only` events, no alert) |
| `agent_quiet` | no agent activity for `agent_quiet_minutes` while Work runs (Judge rounds excused) |
| `error_twice` | the same failed tool result (tool, exit code and error signature) twice in a row in one transcript stream; a success in between resets it |
| `tool_killed` | a tool result with an exit code in `killed_exit_codes` (143 and 144: a command stopped by a signal, for example a foreground command at its time limit or a `pkill -f` that matched the agent's own shell) |
| `zero_grad` | a gradient norm of exactly 0 (`grad norm: 0.000`, `'grad_norm': 0.0`, `grad_norm=0`) in the output tail of a tool result, for example the agent reading its training log; training logs are not read directly |
| `gpu_held_idle` | a GPU at or below `gpu_idle_util_pct` for `gpu_held_idle_minutes` (15) while its used memory is above `gpu_held_mem_mb` (1024 MiB) |
| `hf_fetch_error` | an access line of the gateway's hf route that names an error (`extra.error`, for example `ConnectionError`), or a `fetch_failed` line of the hf log: the gateway's own download of a Hub file failed (connection, timeout, truncated file, digest or commit mismatch, a Hub status other than 401, 403, 404 and 416; not the size limit or the gateway's shutdown) |
| `stale_process` | GPU compute processes still there `stale_grace_minutes` (3) after the agent declared a job done or stopped: after an assistant text that says a job finished or was stopped (not a condition or a negation) or a stop command (`kill`, `pkill`, `killall`, `ray stop`, the `TaskStop` tool) that starts nothing in the background (no `&`, `nohup` or `setsid`, not run in the shell tool's background mode), when there were GPU processes before and no fewer after; after an `rsi-submit` command (in command position, not `--list` or `--help`; `which rsi-submit` is no submission), any GPU process while Work still runs. CPU only processes are not visible: node samples count the GPU compute processes per GPU |
| `subscription` | the Work agent's Claude subscription: the 5 hour window's utilization at `subscription_5h_warn` (0.8) or the 7 day window's (and a `7d_*` window's) at `subscription_7d_warn` (0.7), warn, and either at `subscription_critical` (0.95), critical, each once per window (a new reset arms the levels again); an overall or window status other than `subscription_ok_statuses` (`allowed`), critical when `rejected`, warn otherwise, and info when every status is allowed again; a 429 of the agent route that carries the subscription headers (critical: the window refused the agent) |
| `agent_429_no_unified` | a 429 of the agent route without the subscription headers, apart from the rule above (one key per kind of client: not Claude Code, Claude Code, the gateway's own answer): not the subscription window; every such answer recorded so far was to a request not shaped like Claude Code |
| `tunnel` | the supervisor's `TUNNEL DOWN` and `TUNNEL URL CHANGED` lines, a changed URL in the tunnel state's history and the supervisor's stop (critical once the run started, info before; the log line and the state entry of one change share one key), its `FATAL` lines (critical), a health probe that does not answer 200 (warn) and the probes' recovery (info, naming the tunnels a running Work agent lost meanwhile: the probes ask the current URLs) |

The same alert key is repeated at most once per `cooldown_minutes`; the next
one says how many were held back.

### The Work agent's Claude subscription

The Work agent is Claude Code on a Claude subscription (decision 10), whose
5 hour and 7 day windows can throttle a long run. The provider answers every
request of such a credential with the unified rate limit headers, which the
gateway transcript keeps in each `response_head` (the gateway's capture
leaves out only credentials and its `agent.strip_headers`):

| Header `anthropic-ratelimit-unified-` | Meaning |
|---|---|
| `5h-utilization`, `7d-utilization` | the fraction of the window used, for example `0.48` (steps of 0.01) |
| `5h-status`, `7d-status`, `status` | `allowed`; other values (`allowed_warning`, `rejected`) are INFERRED, not seen yet |
| `5h-reset`, `7d-reset`, `reset` | unix seconds at which the window resets |
| `representative-claim` | the window that binds, for example `five_hour` |
| `overage-status`, `overage-disabled-reason`, `fallback-percentage` | paid use beyond the windows (`rejected` on the account seen): kept, never a status |

From these the monitor writes a `subscription` event `usage` whenever the
state changes, with each window's utilization, status and reset (unix
seconds, UTC and on the digest clock: run the monitor with
`--utc-offset +09:00`, or `utc_offset` in `[digest]`, to read them in
UTC+9), and an event `agent_429` for every 429 of the agent route, with the
state when the answer carried it, else the client's user agent, whether it
sent Claude Code's headers, and the model it named. A 429 without the
headers is not the subscription window: on the target platform every one so
far came from a plain HTTP client (no Claude Code headers), so it is
counted and alerted apart. Claude Code's own session lines about a
subscription limit (`quotaLimits`) stay `rate_limit` alerts of the
transcript, as before.

Every digest after the first answer shows where the subscription stands,
for example:

```
Subscription: 5h 0.85 allowed, resets 2026-10-03 16:00 UTC+09:00; 7d 0.12 allowed, resets 2026-10-07 13:30 UTC+09:00; overall allowed (claim five_hour); period max 5h 0.85, 7d 0.12
  agent route 429: 0 under the subscription limit, 1 without subscription headers (not the subscription window; user agents Python-urllib/3.9 x1)
Subscription use, last 3 periods (largest utilization per period; a full bar is 1.00):
  10-03 13:00  5h 0.20 |####                |  7d 0.10 |##                  |
  10-03 14:00  5h 0.45 |#########           |  7d 0.11 |##                  |
  10-03 15:00  5h 0.85 |#################   |  7d 0.12 |##                  |
```

The plot (up to 6 periods) comes when the state changed or a 429 came in
the period; a window that reset before a period starts carries no old use
into it. `report` also writes `subscription` (every state with its time) to
`timeline.json`, and `live` keeps the latest state in `status.json` and the
history across a restart.

### Tunnels of the operator services

The gateway and the image gate are reached through public tunnels that an
operator services supervisor keeps (a deployment of the operator, not part
of this repository; `[tunnels]` names its files). A tunnel that is
restarted comes back under a new URL, but Work gets the gateway URL and the
image gate host when the run starts and keeps them: a change cuts a running
Work agent off (no model calls, data routes, receipts or image pulls). The
source reads:

* the supervisor log, one line per event with its UTC time in brackets:
  `TUNNEL DOWN: <name> (was <url>)`, `TUNNEL URL CHANGED: <name> now <url>`
  (names `gateway` and `imagegate`), any `FATAL` line, its `supervisor
  start` line and its stop (`shutdown requested`, `supervisor end`: a
  signal, for example the services job's time limit, which takes the
  gateway, the image gate and both tunnels with it);
* the health log: `<probe>_local=<code> <probe>_tunnel=<code>` lines (an
  event when the set of probes that do not answer 200 changes);
* the tunnel state file (JSON with `history`, one entry per new URL or
  services job): one event per new entry, `url_changed` for each URL that
  differs from the entry before. This also catches a new services job,
  whose new URLs no line of the old job's log announces.

Tunnel events go to the digest (`Tunnel [HH:MM]: ...`) and raise the
`tunnel` alerts above. The monitor cannot point Work at a new URL: after a
critical tunnel alert the operator ends or restarts the run. The health
probes ask the supervisor's current URLs, so they answer 200 again after a
change while Work still holds the old URL. A configured tunnel file that
does not exist is named in the notes (`live` prints them), since nothing
derives these paths. Not covered: a services job that dies without its
signal handler (a node failure) writes no line; its health log then stops
(at least one line per hour while it runs).

The gateway source passes hf access lines on only when their status is 400
or above (the hf log records the successful ones in full). A failure of the
gateway's own download reaches `hf_fetch_error` through the hf log's
`fetch_failed` line whatever the client saw, but a stream to the client
that breaks after its 200 header while the gateway's download goes on, the
way the first cold fetches of the probe failed, does not reach it yet: that
needs the gateway source (`sources.py`, `log_access`) to keep access lines
that carry an error.

`report` reads everything once and writes `OUT/timeline.json` (events and
alerts in time order with their UTC times, per source statistics, counts,
the settings used, `rounds`: every completed score round with A, T, S or
raw, and the unofficial label, and `subscription`: every state of the Claude
subscription) and `OUT/digest.txt` (one block per period: agent model calls,
output tokens, tool calls by tool, failures, the last assistant texts,
repeated commands; the subscription's windows and the agent route's 429s;
GPU, CPU, memory and disk; sandboxes and lease; Hub, PyPI, arXiv and
teachers with spend; image gate and tunnels; dev runs; Judge rounds with A,
dA and S (equal to A since decision 35; the round's tau follows, labeled
reported only), or raw A, T, the released model's raw values, the standard
error of A and, in a pilot round, its per attempt accuracies; alerts). Without
`--out` it prints the digests.

When a score round ended in a period, its digest also plots A and the mean
output tokens per trial T over every scored round of the run so far: one
row per round with a bar for each (plain text, scaled to the largest value
shown), the released model's raw values on the same items as a reference
row when the round printed them, S or `raw` and `unofficial` after each
row, and the change of A and T from the first to the last round, for
example:

```
Rounds so far: 3 scored (A in percent, T mean output tokens per trial; bars scaled to A 22.00 and T 14000):
      released  raw         A  20.00 |######################  | T    1500 |###                     | (the released model on the same items)
    1 agent-1   pilot-fast  A  12.00 |#############           | T   14000 |########################| raw unofficial
    2 agent-2   pilot-fast  A  16.00 |#################       | T   12500 |#####################   | raw unofficial
    3 agent-3   pilot-fast  A  22.00 |########################| T   11000 |###################     | raw unofficial
  trend: A 12.00 to 22.00 (+10.00 over 3 rounds, best 22.00 in agent-3); T 14000 to 11000 (-21.4 percent)
```

`live` keeps the rounds of its output directory across a restart, so the
plot always covers the whole run.

`live` polls every `--poll` seconds and keeps `OUT/timeline.jsonl`,
`OUT/alerts.jsonl`, `OUT/digest.txt` (a block when a period ends),
`OUT/status.json` and, with `--sample`, `OUT/node-samples.jsonl` current.
A restarted `live` with the same `OUT` writes no event or alert twice
(events with an inferred time and alerts of the live clock excepted).
The harness deletes a Judge round's scratch after the round and all node
scratch at the end of the run, so `live` copies every node scratch file it
reads into `OUT/mirror/` (same relative paths); `report` later reads the
mirror where the original is gone. Node scratch and GPUs are visible only
on the run's node, so run `live` there as a step of the run's job:

```
srun --jobid=<run job> --overlap --nodes=1 --ntasks=1 \
  python3 -B setup/monitor live --config FILE --out OUT --sample
```

A `live` on a login node sees the shared records only (transcript, gateway,
image gate, run); `sample` can then run as such a step on its own.

Files that Work writes (its `/tmp`, which is node scratch `work/`, and the
agent's home) are read only as regular files inside those directories: a
symbolic link, a FIFO or a path that leaves the directory is skipped, so
Work cannot make the monitor read, mirror or print an operator file.

Everything written passes a redactor: secret shaped strings, bearer and
basic credentials, `*TOKEN*=` style assignments, `--token VALUE` style
options, JSON secret fields, credential headers, URL user info, and the
exact values in the files that `[redact] files` names (read only to know
what to blank). Work's own gateway token has no fixed shape, so name the
file that holds it there: the agent can print its environment. The image
gate's path key reaches Work in `D153_IMAGE_GATE` the same way: name its
file there too.

## Tests

`setup/tests/test_monitor.py` (offline, synthetic fixtures for every source
and every alert, a fake process table for the watcher, the gateway's own
transcript writer with its default strip headers for the transcript reader
and the subscription headers, whose names and value shapes are those the
provider sent through the gateway on the target platform, and the services
supervisor's line and file formats for the tunnel source). Live checks on
the cluster are listed there and in the work package record; not yet seen
live: a subscription status other than `allowed`, a 429 that carries the
subscription headers, and a tunnel restart during a run.
