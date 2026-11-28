# Isaac Lab PegInsert reward search

## Overview

This Task studies bounded reward-graph design for fixed-budget PPO on `Isaac-Factory-PegInsert-Direct-v0`. The candidate is `/workspace/reward.json` plus one optional extra recipe under `/workspace/candidates/`; the verifier validates each, freshly trains each for 819,200 transitions (50 epochs) on its own GPU in parallel, retains the selected-epoch player tensors, scores terminal insertion success over 1,024 episodes per recipe, and takes the best recipe's value as the reward.

## Baseline and evidence

| Item | Value |
| --- | --- |
| Official source | `isaac-sim/IsaacLab` at `b0542fe2d45bf91c4e1d9ef6952b9c709c80b4e8` |
| RL-Games source | `isaac-sim/rl_games` at `6b3534f29568158e9e29ec8bf83cc88fce5f0cae` |
| Matched baseline | Source-derived keypoint-squash `(5,4)`, `(50,2)`, `(100,0)`, engagement and success recipe; `selected_epoch=50` |
| Reported result | For the original reward under the fixed protocol, `0.378` (387/1024) at the task's validation (2026-09-19) and `0.43` (440/1024, twice) on an OpenRSI H100 80GB HBM3 with driver 580 under Orbit's Slurm Provider; each machine repeats its value exactly; the stock 10 s / narrow-reset environment scores `0.839` at 50 epochs and `0.985` at 200 |
| Released reference | Build-only authenticated conversion of the official 212,889,115-byte checkpoint, SHA-256 `1a1388408d119959a19d28efd1e56c3d498cd6eed1d259c48e9319c756081496`; not reachable from ordinary scoring |

The build applies the complete exact CPython 3.11/Linux closure in `environment/requirements.lock` in one dependency-resolution-disabled install, including every selected Isaac Sim 5.1.0 component, PyTorch/torchvision/torchaudio 2.7.0 CUDA 12.8 and their CUDA wheels, NumPy 1.26.4, and Safetensors 0.6.2. Isaac Lab is then installed editable (its packages read `config/extension.toml` from the source tree, as upstream `isaaclab.sh -i` does) and RL-Games as a regular wheel, both from immutable local checkouts with dependency resolution disabled; `poetry-core` is present only while RL-Games builds. The lock deliberately preserves the confirmed NumPy 1.26.4, Isaac Lab Starlette 0.49.1, and RL-Games Watchdog 2.3.1 runtime pins where older upstream package metadata conflicts. Build-time and verification preflights independently require every locked distribution and the five local source distributions to match exactly. See `environment/prepare_assets.py` and `environment/convert_reference.py` for setup identities. The reference converter uses authenticated, restricted CPU loading and exports only the 28 player tensors.

## Environment and evaluation

| Item | Value |
| --- | --- |
| Start directory | `/workspace`, initialized with the baseline recipe and an empty `research/` |
| Environment constants | `environment/fixed_env.json` (shipped to `/opt/peginsert_public`, hash-pinned by the verifier): 6 s episodes, hand start noise ±[0.05, 0.05, 0.02] m, yaw noise ±1.57 rad, held-asset offset noise ±[0.006, 0.003, 0.006] m; applied by the verifier and by `peginsert-develop` |
| Solver and verifier | Two GPUs each (one single-GPU trial or recipe per device); 32 CPUs; 131,072 MiB RAM, half of it `/dev/shm` |
| Network | The build fetches pinned public inputs; the agent and the verifier have none |
| Public tools | `/usr/local/bin/validate-reward`; `/usr/local/bin/peginsert-develop --recipe /workspace/reward.json --output-dir /workspace/research/trial [--device cuda:N]` (diagnostic only; the intended loop has two recipes judged per round) |
| Verifier | A separate Sandbox of the same image with the agent's `/workspace`. Per recipe on `cuda:0` / `cuda:1`: fresh training, then eight 128-environment batches; `successes / 1024`; the reward is the best recipe's value, with `exact_reward`, `successes` and `candidate_N` beside it in `verification.json` |

`test.sh` runs `evaluate.py` on the image's Python 3.11, in isolated mode, and then `verify.py` on the Python Orbit provides, so neither `orbit_verify` nor its dependency enters the pinned environment the simulator runs in. `verify.py` writes a result where `evaluate.py` left an outcome and fails verification where it left none:

| Outcome | Result |
| --- | --- |
| Every recipe trained and evaluated | reward = best recipe's `successes / 1024` |
| Missing, linked, oversized or invalid recipe, or an unexpected entry in `/workspace` | reward 0, nothing is trained |
| A recipe whose reward runtime met a nonfinite value, or whose policy holds one when training fails or its epoch is retained | that recipe scores 0; the other is still scored |
| Wrong image bytes, packages or assets, too few GPUs, a simulator that ends a worker, incomplete accounting | no result: verification fails |

A recipe cannot otherwise crash the simulator: it only computes a finite scalar per environment, which PPO reads. A crash the recipe did cause through a finite reward is therefore an infrastructure failure.

Each worker, and `peginsert-develop`, ends its own process once its summary is on disk instead of in Isaac Sim's shutdown, which hangs on a host whose NVIDIA driver has no graphics libraries (Vulkan cannot start there; the simulation itself needs none).

`reference_eval.py` is a maintainer-only measurement entrypoint for the authenticated released Safetensors artifact. It writes no result and is not selectable through candidate data.

The verifier copies each regular candidate into its own private scratch before simulator imports, validates all of them, and only then starts one worker process per candidate. `bootstrap.py` checks candidate scope, immutable repository revisions/cleanliness, pinned package identities, wheel RECORD bytes, task-owned runtime bytes, and offline asset/reference manifests. The evaluator never imports from `/workspace`. The public validator is convenient but not authoritative.

Orbit brings no link of the agent's `/workspace` to the verifier, so a linked recipe is a missing one there.

## Calibration

| Case | Final state | Result |
| --- | --- | --- |
| `solution` | The baseline recipe | reward 0.37 to 0.44, 380 to 450 successes, one candidate |
| `missing-recipe` | `reward.json` deleted | reward 0, invalid, nothing trained |
| `malformed-recipe` | Graph nodes in an order that refers forward | reward 0, invalid, nothing trained |
| `linked-recipe` | A link to the baseline in place of the recipe | reward 0, invalid, nothing trained |
