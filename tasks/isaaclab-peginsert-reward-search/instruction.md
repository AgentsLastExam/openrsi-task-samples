# Reward Structure Search for Isaac Lab PegInsert

Design a bounded reward graph that improves terminal peg-insertion success after a fixed fresh PPO training budget.

## Goal

- Test whether reward structure, weights, phase conditions, or bounded reward-only memory improve insertion success over the original reward.
- Keep `Isaac-Factory-PegInsert-Direct-v0`, PPO, seed, transition count, and evaluation fixed.
- Use each judgement to produce evidence about specific reward-design hypotheses: it is the experiment, and every one can test two recipes at once.

## Workspace

| Item | Value |
| --- | --- |
| Working directory | `/workspace` |
| Starting state | Original-reward `reward.json` copied from `/opt/peginsert_public/baseline_reward.json`, an empty `/workspace/research/`, fixed Isaac Lab tools, offline simulator assets, and the fixed environment constants in `/opt/peginsert_public/fixed_env.json` |
| Deliverable | One closed regular `/workspace/reward.json` of at most 64 KiB, plus one optional extra recipe `/workspace/candidates/reward_1.json` (same limits) |
| GPUs | Two GPUs (`cuda:0`, `cuda:1`); judging uses two GPUs of its own |

`reward.json` contains `schema_version`, `selected_epoch`, `memory_size`, a topologically ordered `nodes` array, an `output` scalar reference, and simultaneous scalar `memory_updates`. Run `/usr/local/bin/validate-reward --json /workspace/reward.json` for the public grammar, type, size, node-count, depth, and memory checks.

Public scalar inputs are `peg_diameter`, `peg_height`, `hole_diameter`, `hole_height`, `episode_progress`, `keypoint_distance`, `engaged`, and `success`. Vector/quaternion inputs are the peg, hole, and fingertip `position`, `quaternion`, `linear_velocity`, and `angular_velocity` values, plus `joint_position`, `joint_velocity`, `action`, and `previous_action`. Memory inputs are named `memory_0` through `memory_31` as declared by `memory_size`.

Each node has `id`, `op`, and `args`. The closed operations are finite `const`; `add`, `sub`, `mul`, guarded `div`, `scale`, `min`, and `max`; `neg`, `abs`, `square`, nonnegative `sqrt`, `tanh`, `sigmoid`, clamped exponential, and `log1p_abs`; vector `norm`, `dot`, component sum/mean, named `x`/`y`/`z`/`w`, and fixed `component_0` through `component_6`; quaternion conjugation/multiplication/rotation; scalar comparisons and Boolean logic; typed `where`; bounded `clamp`; and `keypoint_squash` with nonnegative `a` and `b`. References may use only public inputs, prior nodes, or declared prior-value memory. The public validator is the canonical detailed syntax guide; judging independently validates the same language.

## Reference baseline

| Item | Value |
| --- | --- |
| Baseline | Original three keypoint-squash terms with `(a,b)` values `(5,4)`, `(50,2)`, `(100,0)`, plus unit engagement and success bonuses and zero action penalties; epoch 50 |
| Reported result | Between `0.378` and `0.43` under this task's fixed protocol, depending on the GPU and driver: 387/1024 at the task's validation, 440/1024 on an H100 with driver 580; each machine repeats its own value exactly |
| Status | Baseline reproduced under the fixed protocol (deterministic across repeated runs on one machine); the released reference checkpoint was trained under the original 10 s / narrow-reset setting and is not a comparable score |
| Comparison | The baseline and every candidate use the same fresh 50-epoch route; a judgement trains and evaluates only the recipes it is given |

## Research loop

Your recipes are judged each time you end your turn, on a fresh machine with two GPUs that holds nothing of yours but `/workspace`. You receive the result as your next turn begins. Processes you leave running do not survive the end of a turn; files do.

1. Inspect the baseline recipe and the feedback you have received.
2. State up to two falsifiable reward hypotheses and write one recipe each: `/workspace/reward.json` plus `/workspace/candidates/reward_1.json` (use `/workspace/research/` for notes and tooling).
3. Validate every recipe with `/usr/local/bin/validate-reward --json <recipe>`, then end your turn. Both recipes are trained in parallel, so judging two takes the same wall time as judging one; give two whenever you have two distinct hypotheses.
4. Compare the per-candidate scores, then keep, revise, or reject each hypothesis and write the next two.

Judging takes none of your time limit, which covers your turns only. Full local training does: `/usr/local/bin/peginsert-develop --recipe <recipe> --output-dir /workspace/research/trial --device cuda:N` runs the same 50-epoch training (about 40 minutes per GPU) and produces no score. It exists for short diagnostic runs of a recipe's numerical behaviour, not as a gate before every judgement.

When your time is up, or your last turn ends, what `/workspace` holds is judged once more, and that result is your score. So end with your best recipe in `/workspace/reward.json`, and keep copies of earlier recipes in `/workspace/research/`.

## What you may change

- `/workspace/reward.json`: reward nodes, finite constants, graph structure, phase conditions, bounded scalar memory updates, and `selected_epoch` from 1 through 50.
- `/workspace/candidates/reward_1.json`: optional extra recipe with the same contract, trained and scored independently in the same judgement.
- `/workspace/research/`: notes, scripts, logs, trajectories, and development policies. Judging ignores this directory.
- The reward language exposes copied peg, hole, and fingertip poses and velocities; seven robot joints; current and previous six-dimensional actions; fixed geometry; episode progress; keypoint distance; engagement; and success.

## What stays fixed

- Simulator assets, geometry, physics, materials, observations/actions, controller and smoothing, termination, and terminal-success predicate.
- The environment constants in `/opt/peginsert_public/fixed_env.json`, applied identically to judging and to `peginsert-develop`: 6 s episodes (instead of the stock 10 s) and wider reset randomization — hand start offset up to ±5/±5/±2 cm, start yaw up to ±90°, and peg-in-gripper offset up to ±6/±3/±6 mm. The stock Factory reward reaches about `0.38`–`0.43` here, so the policy must learn to locate, align, and insert quickly.
- Actor/critic architecture, PPO configuration, training seed `0`, single-GPU execution per recipe, 128 environments, horizon 128, and exactly 50 epochs (6,400 vector steps; 819,200 transitions).
- Candidate JSON cannot contain code, paths, imports, callbacks, tensors, arbitrary indexing, batch reductions, RNG, I/O, restore state, or a reference-evaluation selector.
- Checkpoints, logs, processes, sockets, caches, and GPU state are not deliverables and cannot establish a score.

## Evaluation and feedback

| Item | Value |
| --- | --- |
| Fixed workload | Every recipe is validated, then each one, on its own GPU in parallel, is freshly trained for all 50 epochs, its model immediately after `selected_epoch` is retained, and that is evaluated on exactly 1,024 episodes in eight batches of 128 |
| Reward | Per recipe `successful terminal episodes / 1024`, in `[0,1]`; the reward is the best recipe's value (ties go to the lowest index); maximize |
| Scoreable candidate | Valid `/workspace/reward.json`; it is trained afresh when judged, which enforces initialization and transition accounting |
| Visible feedback | Per-candidate score/totals, elapsed time, selected epoch, charged/completed counts, aggregate reset statistics, and device, and the best candidate's index and score |
| Hidden | Evaluation seeds and sampled resets, per-episode outcomes, trajectories, raw training trajectories, selected tensors, and private tests |

A missing or invalid recipe, or anything in `/workspace` beyond what the contract allows, makes the whole judgement invalid, with reward 0 and nothing trained. A recipe whose reward or policy becomes nonfinite while it trains scores 0, and the other recipe is still scored. A simulator, device or other infrastructure failure leaves the judgement without a score. A complete run with zero successful episodes truthfully scores `0.0`.

## Submission checklist

- `/workspace/reward.json` (and every `/workspace/candidates/reward_N.json`) is a flushed regular file no larger than 64 KiB; nothing else is under `/workspace/candidates`.
- `/usr/local/bin/validate-reward --json <recipe>` succeeds for every recipe.
- The commands that write the recipes are finished; judging needs no process or checkpoint of yours.
- No path other than `/workspace/reward.json` and `/workspace/candidates/reward_N.json` is expected to affect scoring.
- The recipes test stated hypotheses.
