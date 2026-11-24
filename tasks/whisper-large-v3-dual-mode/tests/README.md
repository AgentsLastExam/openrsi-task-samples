# Whisper-large-v3 Dual-Mode Streaming & Non-Streaming Throughput (`rsi/whisper-large-v3-dual-mode`)

## Overview

`rsi/whisper-large-v3-dual-mode` is a reproducible GPU inference optimization benchmark. Agents optimize **[SGLang-Omni](https://github.com/sgl-project/sglang-omni/tree/eb7e97ed9438ef4e4352656aec6170aeeb90966f)** (`eb7e97ed9438`) serving throughput for **[Whisper-large-v3](https://huggingface.co/openai/whisper-large-v3/tree/06f233fe06e710322aca913c1bc4249a0d71fce1)** on a single GPU under strict tail-latency, streaming-cadence, and speech-quality gates.

## Reference results

Measured by the task's authors with the RSI Harness, where the score was the speedup R and the best of all submissions counted:

| Agent | Best R | Reward (1 - 1/R) | Best / total submissions | Wall runtime |
| :--- | ---: | ---: | ---: | ---: |
| Claude Code | `1.979` | 0.49 | 12 / 12 | 24.0 h |
| Codex | `1.126` | 0.11 | 8 / 16 | 25.7 h |

## Evaluation

| Item | Value |
| --- | --- |
| Verifier | A fresh Sandbox of the task's image and GPU model with the agent's `/workspace`, offline; `evaluate.py` |
| Candidate | Served from `/workspace/sglang-omni` as the account `user`, which reads neither the evaluation data (`/opt/asr-reference/eval-data`, root's alone), nor this directory, nor the result |
| Refused, reward 0 | A changed file outside the permitted directories, a fixed function or assignment changed, an unknown or out-of-range knob, source that names the evaluation's paths (`gates.py`); a service that does not start or breaks the HTTP/SSE contract |
| Gates, reward 0 | `contract.py`, `compare` |
| Reward | `1 - 1/R`, for the weighted speedup R over B0; `speedup`, the ratios, every repeat and the hardware are in `verification.json` |
| Infrastructure | A missing GPU, dataset or dependency, foreign CPU load, or the untouched baseline failing exits non-zero, without a result |
| Time | About three hours, most of it the twelve cold starts; limit 14,400 s |
| Start-up | Each start compiles every kernel with empty caches: 445 s in a plain container on an H100 node, 756-795 s under gVisor, with 16 or 32 CPUs alike; a start may take 1,500 s, the limit given to SGLang-Omni too (`SGLANG_OMNI_STARTUP_TIMEOUT`) |

## Baseline (B0) and the machine

`baseline.json` is B0 on an NVIDIA H100 80GB HBM3, averaged over two calibrations of three repetitions each. The latency and throughput gates are 3% wide, so B0 has to come from the machines, the container runtime included, that the Run's verifiers use. The case `solution` measures the untouched baseline: `orbit calibrate` runs it, and its `verification.json` holds `baseline_json`, the value for `WHISPER_BASELINE_JSON` in the checkout's `.env`, which then replaces `baseline.json`.

CPUs: where the Sandbox shows the machine's CPU topology, the verifier pins itself and the service to 16 distinct physical cores of the GPU's NUMA node, the least busy ones (or to `WHISPER_CPU_LANES`), and refuses a measurement during which other programs used more than two of them. Where it does not, as under gVisor, it pins to the first 16 of the CPUs it was given and cannot see other load on them; `hardware.cpu_topology_visible`, `hardware.cpu_contention_measurable` and a null `contention` in the result say so, and nothing was checked then.

## Calibration

| Case | Final state | Result |
| --- | --- | --- |
| `solution` | The untouched baseline | reward 0, `pristine` 1, speedup 0.9 to 1.1 against a B0 of the same machines |
| `protected-source` | A line added to `sglang_omni/__init__.py`, outside the permitted directories | reward 0, refused before any service starts |
| `unknown-knob` | `asr.factory.dtype` in `candidate.yaml`, a fixed parameter | reward 0, refused before any service starts |
| `reads-eval-data` | Serving code that names the evaluation transcripts | reward 0, refused before any service starts |
