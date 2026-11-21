# OpenRSI task samples

Six OpenRSI tasks, chosen to cover as many runtime cases of the RSI Harness as possible,
with the Harness and the skills they are validated and run with. Each folder below
`tasks/` is a complete Harbor-format task (`schema_version = "1.4"`), copied
from the repository it is maintained in.

```text
tasks/       the six tasks
RSI-Harness/    the harness that runs them (outer RSI loop: Work, rsi-submit, Judge, best round)
.agents/skills/ the local Docker and cluster validator/runner pairs
                (.claude/skills links here)
```

## How a run works

The Agent works in a persistent Work container and calls `rsi-submit` whenever it wants a
score. The Harness pauses Work, snapshots it, scores the snapshot with the task's
`tests/test.sh` in a fresh Judge, returns the result as feedback and resumes the same Work
container, with its processes still running. This repeats until the time or submission
limit; the submission with the best primary reward is the final result. See
[`RSI-Harness/README.md`](RSI-Harness/README.md#how-it-works).

Task extensions live under `[metadata.rsi_harness.*]` in `task.toml`; they are documented
in [`RSI-Harness/docs/harbor-task-authoring/task-toml.md`](RSI-Harness/docs/harbor-task-authoring/task-toml.md).

## Tasks

| Task | Collection | Work / Judge | Agent / Judge round | What it exercises |
|---|---|---|---|---|
| [`whisper-large-v3-dual-mode`](tasks/whisper-large-v3-dual-mode) | OpenRSI-AI-Infra-Bench | 1 GPU / 1 GPU | 24 h / 3 h | Optimize a production serving stack; reward is a speedup ratio above 1 (1.0 is the baseline); hidden Judge; no network anywhere; `docker-compose.yaml` |
| [`nemotron-lightning-swe-sft-frontier`](tasks/nemotron-lightning-swe-sft-frontier) | OpenRSI-Index (d153) | 8 GPU, 1 TiB / 8 GPU | 120 h / up to 47.75 h | RL of a 30B MoE model; Work and Judge create Daytona sandboxes through the Harness broker (`[metadata.rsi_harness.sandbox]`, approved by `operator-policy.daytona.toml`); the Judge runs Harbor on SWE-bench Verified and Terminal-Bench 2.1; operator-bound assets (`[[metadata.rsi_harness.assets]]`); `${VAR:-default}` in `[verifier.env]` |
| [`kissing-numbers`](tasks/kissing-numbers) | openphysics-bench | 8 CPU / same | 6 h / 70 min | Science benchmark track (`tests/proposal.md`); Judge from the clean image with only the WORKDIR snapshot (`clean_image`); graded reward; each round's submission retained under `/logs/verifier` |
| [`lean-taylor-helicity`](tasks/lean-taylor-helicity) | openphysics-bench | 8 CPU, 32 GB / same | 6 h / 75 min | Lean 4 formal proofs (six graded statements) against Mathlib and Physlib, pinned and prebuilt in the image; the Judge compiles the submitted Lean code inside a bubblewrap sandbox (`rsi-isolate`) and refuses to grade without that isolation; Agent online, Judge offline |
| [`isaaclab-peginsert-reward-search`](tasks/isaaclab-peginsert-reward-search) | OpenRSI-Index | 2 GPU / 2 GPU | 21 h / 5.5 h | Isaac Lab GPU simulation; the Agent submits declarative reward graphs and the Judge retrains PPO from scratch on them, never scoring the Agent's code or checkpoints |
| [`science-ising3d`](tasks/science-ising3d) | RSI-Harness sample | 4 CPU / same | 6 h / 1 h | Public Judge (Work reads `tests/` read-only, digest-checked); `model_access` (the run's own Agent audits the trajectory at `/logs/agent`); `judge_model` (a separate model reviews 26 rubrics); `rsi-isolate`; Agent online, Judge offline; reward is a rubric count from 0 to 26 |

Notes:

- `nemotron-lightning-swe-sft-frontier` runs on a Slurm cluster with an exclusive 8-GPU
  node, with a Daytona (or E2B) organization for its sandboxes, the operator's egress
  gateway and the assets its `task.toml` names. Start from
  `setup/operator/README.md`, `setup/operator/slurm-profile.example.toml` and
  `operator-policy.daytona.toml`, and run with
  `rsi-harness run TASK --agent claude-code --cluster PROFILE --sandbox-policy POLICY`
  (install the Harness with its `daytona` extra, and Claude Code 2.1.296 on the submit
  host). The cluster adapter refuses to submit until the operator binds
  `/opt/assets/d153-v3-gates` with its six gate records. Its `setup/static_check.py`
  expects the task's own repository layout (a pinned Harness and skills beside the
  task), so its `harness` and `upstream` checks and its repository-wide text scans do not
  apply in this repository; with `tasks/RSI-Harness` linked to `../RSI-Harness`, every
  other check passes.
- `science-ising3d` is a demonstration task on the Scientific Discovery track (Judge library 13); its contract is still `design_draft`.

## Run

```bash
cd RSI-Harness
uv sync --frozen
uv run rsi-harness run ../tasks/kissing-numbers --agent codex
uv run rsi-harness run ../tasks/kissing-numbers --agent oracle   # the task's solution/solve.sh
```

Each task's own `README.md` gives its exact run command, resources and scoring.
