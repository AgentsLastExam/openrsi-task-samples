# Sandbox design

Use managed sandboxes only when the fixed evaluation or Work research genuinely
needs containers: an agent benchmark such as Terminal-Bench or SWE-bench, a
multi-service system under test, or a development split the Agent runs.
Otherwise omit the sandbox table. RSI-Harness's
`docs/harbor-task-authoring/sandboxes.md` and `docs/sandbox-operator-guide.md`
are authoritative; `sample_tasks/harbor-in-judge`, `swebench-in-judge`, and
`vllm-in-judge` are worked examples.

## Request

- Use brokered environments (`version = 2`), run by stock Harbor. Version 1
  profiles only run offline commands in cached images.
- Target local Docker, or a remote backend (E2B, Modal or Daytona) on a
  cluster (the operator guide's "Remote backends" section lists what each
  refuses).
- Request only the phases that need containers: `environments.judge` for the
  fixed evaluation, `environments.work` for Agent research.
- Request the narrowest `network` (`none`, then `allowlist`, then `public`),
  `pull` for digest-pinned images, and `build` only for an inner task without a
  prebuilt image. Public children of a `no-network` phase are indirect egress;
  record them in the leakage review.
- Tighten `limits` to the task's need, at least `max_envs_live` and
  `max_env_lifetime_sec`.

```toml
[metadata.rsi_harness.sandbox]
version = 2

[metadata.rsi_harness.sandbox.environments.judge]
network = ["none"]
pull = true

[metadata.rsi_harness.sandbox.environments.judge.limits]
max_envs_live = 3
max_env_lifetime_sec = 3600
```

## Inner tasks

- Hidden held-out inner Harbor tasks live under `tests/`, for example
  `tests/tasks/<name>/task.toml`; Judge runs them from `/tests`.
- A public development split lives under `environment/` and is baked into the
  image outside WORKDIR. It carries no `solution/` and never a held-out task.
- Inner tasks pin images by digest. Remove answer-revealing content from those
  images, such as future commits in `.git`. An inner task whose network is
  `none` installs nothing at run time.
- The static validator treats each directory containing `task.toml` under a
  phase root granted by `version = 2` as an opaque inner task: outer Verifier
  rules skip it; package hygiene still applies.

## Running Harbor

- Pin `harbor==0.21.0` in the task image outside WORKDIR.
- In Judge, run `PYTHONPATH=$RSI_SANDBOX_PYTHONPATH HARBOR_TELEMETRY=0 harbor
  run --env rsi_sandbox_harbor:ManagedSandboxEnvironment ...` with `--jobs-dir`
  in Judge scratch; without Harbor, use `rsi-sandbox`.
- To run the candidate in a child, stage a scratch copy of each inner task with
  the candidate and a task-owned `solution/solve.sh` wrapper, and run
  `-a oracle`. Serve a candidate model in Judge instead, as `vllm-in-judge`
  does.
- An inner verifier shares its container with candidate code, so its reward is
  not authority: score outputs downloaded into Judge, or state the limitation
  in README.
- Candidate code that runs in Judge goes through `rsi-isolate` (Verifier
  reference, "Child processes and isolated launchers"): grant only the staged
  inner tasks it needs, never `/tests`, and pass the sandbox endpoint with
  `--env` only when the candidate itself drives children.
- The outer evaluator reads each `<jobs>/<job>/<trial>/result.json`
  (`verifier_result.rewards`, `exception_info`), requires exactly one trial per
  expected task, ignores `harbor run`'s exit status, and writes
  `/logs/verifier/reward.json`. A broker, environment, or Harbor
  infrastructure error writes no reward; the samples' `harbor_reward.py`
  scores it 0, so do not copy that error path.
- Child files are not part of WORKDIR. Work copies anything it submits into
  WORKDIR before `rsi-submit`.

## Operator policy

Ship a proposed `operator-policy.toml` beside `task.toml`: a grant covering the
request, with host pools, registries, and `run_limits`. Its header comment
lists what the operator must review: the builder exception when `build` is
granted, indirect egress of `public` children, and images to pre-pull. Start
from the closest sample's policy and shrink it. Task metadata grants nothing;
the operator reviews this file before running the task.

## Timeouts

- Judge: size `verifier.timeout_sec` under SKILL.md Stage 5. Give Harbor the
  remaining round budget less a reserve so the evaluator reports before the
  timeout, and keep `max_env_lifetime_sec` within `verifier.timeout_sec`.
- Work: a child's lifetime keeps running while Work is paused for a Judge
  round; budget it against `agent.timeout_sec`.
