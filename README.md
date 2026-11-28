# OpenRSI task samples

Six OpenRSI tasks, chosen to cover as many runtime cases as possible. Five are in the Task
format of [Orbit](https://github.com/AgentsLastExam/orbit) (`schema_version = "0.2"`) and run
with it; `nemotron-lightning-swe-sft-frontier` is still in the Harbor format of RSI-Harness
(`schema_version = "1.4"`), and [why](#nemotron-lightning-swe-sft-frontier) is below. Each task
was copied from the repository it is maintained in; the five as RSI-Harness runs them are in
this repository's history at `bf442d8`.

```text
tasks/       the six tasks
RSI-Harness/    the harness the tasks were written for
.agents/skills/ the local Docker and cluster validator/runner pairs of RSI-Harness
                (.claude/skills links here)
```

## How a run works

The agent works in a Sandbox until it ends its turn. Orbit saves the Sandbox, runs the task's
`tests/` in a fresh machine of the task's own image that holds only what the agent hands in,
gives the agent the score and the feedback, and boots its next turn from the saved state. This
repeats at most `[agent].validation_rounds` times within the agent's time limit. The state the
last turn leaves is then judged once more, and that is the run's score, so each instruction
tells the agent to leave its best result in place. The contract is Orbit's
[task-authoring.md](https://github.com/AgentsLastExam/orbit/blob/main/docs/specs/task-authoring.md).

## Tasks

| Task | Collection | Agent / verifier | Time / one judgement | Reward (0 to 1) |
|---|---|---|---|---|
| [`whisper-large-v3-dual-mode`](tasks/whisper-large-v3-dual-mode) | OpenRSI-AI-Infra-Bench | 1 H100 / 1 H100 | 24 h / 4 h | Optimize a production serving stack: the share of serving time saved against a measured baseline, under latency and accuracy gates |
| [`isaaclab-peginsert-reward-search`](tasks/isaaclab-peginsert-reward-search) | OpenRSI-Index | 2 GPU / 2 GPU | 21 h / 5.5 h | Isaac Lab GPU simulation: the success rate of a policy the verifier trains from scratch on the agent's reward graph |
| [`kissing-numbers`](tasks/kissing-numbers) | openphysics-bench | 8 CPU / same | 6 h / 70 min | The exact checker's score of sphere configurations, divided by 100 |
| [`lean-taylor-helicity`](tasks/lean-taylor-helicity) | openphysics-bench | 8 CPU, 32 GB / same | 6 h / 75 min | The points of the Lean 4 theorems proved, divided by 100; the verifier compiles the submitted code inside bubblewrap |
| [`science-ising3d`](tasks/science-ising3d) | RSI-Harness sample | 4 CPU / same | 6 h / 1 h | The share of 26 public rubrics that an LLM Judge finds met, after an Agent Judge audits the trajectory |
| [`nemotron-lightning-swe-sft-frontier`](tasks/nemotron-lightning-swe-sft-frontier) | OpenRSI-Index (d153) | 8 GPU, 1 TiB / 8 GPU | 120 h / up to 47.75 h | RL of a 30B MoE model, RSI-Harness only |

Each task's design, verification and calibration cases are in its `tests/README.md`.

## Run

```bash
cd /path/to/orbit
uv run orbit lint /path/to/openrsi-task-samples/tasks/kissing-numbers
uv run orbit calibrate /path/to/openrsi-task-samples/tasks/kissing-numbers --config run.toml
uv run orbit run /path/to/openrsi-task-samples/tasks/kissing-numbers --config run.toml
```

| Task | Providers that serve it | Also needs |
|---|---|---|
| `kissing-numbers` | `docker:runc`, `docker:kata`, `docker:gvisor` | — |
| `lean-taylor-helicity` | `docker:gvisor`, `docker:kata` (the container features `user_namespaces` and `mount`) | about 12 GB of image |
| `science-ising3d` | `docker:runc`, `docker:kata`, `docker:gvisor` | both Judges configured (`[verification.llm]`, `[verification.agent]`) |
| `whisper-large-v3-dual-mode` | `docker:runc`, `docker:gvisor` or `slurm` with an H100; run with `slurm` (gVisor) | B0 measured on the Run's own machines in `WHISPER_BASELINE_JSON` ([why](tasks/whisper-large-v3-dual-mode/tests/README.md#baseline-b0-and-the-machine)); about 3 h per judgement |
| `isaaclab-peginsert-reward-search` | `docker:runc`, `docker:gvisor` or `slurm` with two NVIDIA GPUs, graphics libraries not needed; run with `slurm` (gVisor) | about 40 min per judgement |

Every round boots from a snapshot, so `daytona`, which saves none, and `firecracker`, which saves
eight in a row, serve none of these Tasks; `slurm` refuses one that sets `storage_mb`, as the
three CPU Tasks do.

## nemotron-lightning-swe-sft-frontier

This task is unchanged. Its own launch guard stops every run until six gate records exist that
no one has made, its version 3 image has not been built and its score needs a calibration file
that does not exist yet (its `README.md`, "Version 3"). To run it, Orbit would also need what
it does not have: a broker that gives the agent and the verifier Daytona Sandboxes of their own,
read-only data of the operator's mounted into a Sandbox (328 GB of teacher weights) and a
verifier longer than one Slurm allocation; the task also scores its best round, where Orbit
judges the state the agent leaves.

With RSI-Harness it runs on a Slurm cluster with an exclusive 8-GPU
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
