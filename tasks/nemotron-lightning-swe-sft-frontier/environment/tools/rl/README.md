# The RL stack in this image

What is installed, where, and how the parts reach each other. The method is
yours; nothing here prescribes a configuration.

## Where things are

| Part | Location |
| --- | --- |
| Python venv of the stack (CPython 3.12, torch 2.11.0 for CUDA 13.0) | `/opt/venvs/rl` |
| Miles `5e392cf2` with the AutoEnvScaling patch (DPPO, colocated serving guards, startup timeout) and the Lightning patch (the `nemotron3` loss mask, the MTP head kept off, the bridge mode resume backport, `moe_shared_expert_overlap` and the flex backend carried from the arguments to the bridge provider) | `/opt/rl/miles` (editable install) |
| Megatron-LM `4716f75` with the MambaStack full recompute patch (upstream `118933a85` ported, so `--recompute-granularity full` applies to the hybrid stack's layers; dataset helpers prebuilt) | `/opt/rl/Megatron-LM` (editable install) |
| Megatron-Bridge `07d61e1` | `/opt/rl/Megatron-Bridge` (installed copy) |
| SGLang `77bf840` with the Nemotron 3 reasoning parser fix (a tool call ends the reasoning); its optional Rust gRPC module `sglang.srt.grpc._core`, which nothing imports, is not built (the image has no Rust toolchain) | `/opt/rl/sglang` (editable install of `python/`) |
| AutoEnvScaling, lineage `lightning-main` at `720d5d9` (release `5d89c4d` plus the operator's additions, among them the Codex proposer route and the `exp2-lightning` presets with the `alltoall` MoE token dispatcher; the environment route runs the same commit) with d153's `harbor_env = "d153"`, whose trials run in your Daytona sandboxes | `/opt/rl/autoenvscaling`, on the path of `/opt/venvs/rl` |
| AutoEnvScaling's commands (`aes`, `autoenvscaling`) and Harbor 0.23.0 | `/opt/venvs/aes` (its own venv, so Harbor's dependencies never move a package under SGLang or Miles); AutoEnvScaling is an editable install of `/opt/rl/autoenvscaling` there, so in both venvs its repository paths (the `AES_ROOT` its Miles launcher puts on the Ray workers' `PYTHONPATH`, `rubrics/`) are that tree |
| `harbor` for the stack | `/opt/venvs/rl/bin/harbor`, a link into `/opt/venvs/aes` (AutoEnvScaling looks for `harbor` next to its interpreter first) |
| d153 adapters (`d153rl.harbor_env`: Harbor trials in your brokered sandboxes; `d153rl.modelrelay`: the relay that carries a trial's model calls) | `/opt/task-tools/rl/d153rl` |
| The Pi runtime layer (Node.js v22.19.0 and Pi 0.80.6, the versions AutoEnvScaling's Pi agent pins) | `/opt/d153/pi-layer/pi-layer.tar.gz` and its record `pi-layer.json` |
| Six small files of the released revision (tokenizer, chat template, configs) | `/opt/d153/rl-tokenizer` |
| What the image build installed: commits, patch digests, the lock | `/opt/d153/image/rl.json`, `/opt/d153/image/aes.json`, `/opt/locks/rl.txt`, `/opt/locks/aes.txt` |

The image sets no environment variables for the stack. `rl-env COMMAND`
(this directory) runs a command with `/opt/venvs/rl/bin` first on `PATH`,
`MILES_DIR`, `MEGATRON_DIR` and `AES_ROOT` set to the trees above (the
variables AutoEnvScaling's Miles launcher reads) and `CUDA_HOME` set to the
Work CUDA toolkit `/opt/cuda-work`, which SGLang and FlashInfer use when they
compile a kernel at first use.

## How the parts connect

* Training and serving: Miles trains with Megatron through Megatron-Bridge
  (`--megatron-to-hf-mode bridge`, Hugging Face weights loaded directly) and
  serves the current weights with SGLang engines behind a router on the same
  GPUs. AutoEnvScaling's Miles rollout function and its file bridge run inside
  that job; its `exp2-lightning` presets hold the published reference
  configuration with only what Lightning needs changed.
* Trials: AutoEnvScaling runs every Harbor trial through the `harbor` command.
  With `harbor_env = "d153"` Harbor builds `d153rl.harbor_env.D153BrokerEnvironment`,
  one brokered sandbox per trial (one of your Daytona sandboxes, network
  none) from the environment's pinned image; its
  `stop` ends the sandbox whatever the delete flag, so a trial never holds
  more than one sandbox.
* Pi: the d153 environment unpacks the layer archive at the file system root
  of a trial's agent sandbox (`tar -xzf pi-layer.tar.gz -C /`, after checking
  the archive against its record), which puts `node`, `npm` and `pi` where
  AutoEnvScaling's Pi agent (`autoenvscaling.evals.pi_agent:PiAgent`) looks
  first, so it installs nothing. Harbor's own `pi` agent installs Node.js and
  Pi over the network instead, which a sandbox with network none refuses. The
  archive needs glibc 2.28 or later in the sandbox image; the environment
  refuses a musl or older glibc image with an error that says so.
* The model relay carries every model call of a trial to the server you name
  in Work (the instruction, "Reinforcement learning in this image"); see
  "The d153 environment" below.

## The d153 environment

Settings are a JSON object in the file that `D153_HARBOR_ENV` names (or
Harbor's environment kwargs: `d153`, a mapping, and `d153_config`, a path);
AutoEnvScaling's trial lifetime kwarg `sandbox_timeout_sec` sets the
sandbox lifetime. Every key is optional:

| Key | Default | Meaning |
| --- | --- | --- |
| `model_url` | none | the model server in Work that a trial's model calls go to, `http://127.0.0.1:<port>/<path>` (the path of its API, such as `/v1`); without it no relay runs |
| `relay_port`, `relay_sid` | `24680`, `d153` | where relayd listens inside the sandbox; the agent's base URL is `http://127.0.0.1:<relay_port>/s/<relay_sid><path>` (`d153rl.harbor_env.pi_base_url()` prints it) |
| `relay_mode` | `strip` | `strip` sends only the model endpoints below `<path>` to the server and answers anything else with 404 (a server's own POST endpoints, such as weight updates or cache flushes, stay out of a sandbox's reach); `session` forwards `/s/<sid>/...` unchanged to a session proxy (a URL without a path) |
| `relay_endpoints` | `["/chat/completions", "/completions", "/responses"]` | the endpoints below `<path>` that `strip` forwards |
| `network` | `none` | every sandbox has network none whatever the task declares (your grant); `task` follows the task's policy (`none` or `public`) |
| `cpus`, `memory_mb`, `disk_mb` | `4`, `8192`, `10240` | the sandbox shape, at most the provider's ceiling |
| `oversize` | `refuse` | a task asking for more than the shape is refused before anything is created; `clamp` runs it at the shape and records that |
| `lifetime_sec` | `21600` | the sandbox lifetime (at most the grant's) |
| `capacity_wait_sec` | `900` | how long a create waits, backing off from 5 to 60 s, when the provider refuses for capacity |
| `quota_wait_sec` | `3600` | how long a create or pull waits for room under your grant's live limits |
| `start_budget_sec` | the task's build timeout | the time a start may take: Harbor cancels a start after the task's `[environment] build_timeout_sec` (600 s unless the task sets it), so every wait above ends `start_reserve_sec` (`180`) before it, with an error that says so |
| `broker_threads` | `384` | broker calls at once, shared by every environment of the process; a running trial keeps about two in long polls, so give it three or more per concurrent trial |
| `handle_linger_sec` | `600` | how long an image handle is kept after its last sandbox, for the next trial of that image |
| `pi_layer` | `auto` | the layer archive (`auto`: the image's copy; `null`: none) |
| `blocked_hosts` | `[]` | host names written to `/etc/hosts` in a public sandbox |
| `records` | none | a JSON lines file of the environment's events (pulls, capacity waits, the CPU count, the relay, stops) |

What it does with a trial:
* One broker sandbox per environment, from the task's `docker_image`, which
  must be pinned by sha256 digest (a task with only a Dockerfile is refused:
  your grant cannot build images). Its `stop` ends the sandbox whatever the
  delete flag, so a trial holds one sandbox at a time.
* Every exec carries, lowest precedence first, the CPU variables below, the
  environment the image declares, and Harbor's own variables, and runs in
  the exec's directory, else the task's `workdir`, else the image's working
  directory. The image's environment is read once at start from a root exec
  and sent again on every exec (the broker applies it too; sending it lets a
  pinned value override it and be checked), without the root exec's account
  variables (`HOME`, `USER`, `LOGNAME`, `MAIL`, `HOSTNAME`), so an exec as
  another user gets that user's `HOME`. A numeric user is passed as its uid.
* A start, exec or pull cancelled by Harbor (its build or agent timeout)
  leaves nothing behind: a sandbox still being created is destroyed when the
  create returns, a running command is killed with its process group before
  the cancellation goes on (so it cannot write under a verifier in the same
  sandbox), and a pulled image handle nobody took is released.
* `nproc` reads 48 inside a 4 vCPU sandbox (measured by the operator), so
  each exec gets `OMP_NUM_THREADS`, `PYTHON_CPU_COUNT` and
  `PYTEST_XDIST_AUTO_NUM_WORKERS` set to the smallest of the shape's vCPUs,
  the cgroup CPU limit and `nproc` (GNU `nproc` and pytest-xdist read them;
  a value the image or the task sets wins; a tool that counts CPUs another
  way still sees 48).
* In a trial's agent sandbox (not a separate verifier's) the Pi layer is
  applied and, with `model_url`, relayd starts on the image's
  `/opt/miniconda3/bin/python3.11`, else on the bundled CPython 3.11. The
  relay reads each answer whole before passing it on, so a streamed answer
  arrives at once when it ends.

## Checks you can rerun

`selftest.sh` (this directory) is the image's CPU self test: pins and patches,
imports, the Lightning config, Miles' `nemotron3` loss mask and MTP shim
tests, SGLang's parser tests, the `exp2-lightning` arguments against Miles'
own parser (the `alltoall` dispatcher among them) and through the bridge
provider's `finalize()`, MambaStack's full recompute, AutoEnvScaling and
Harbor, the Pi layer, the glibc and libstdc++
symbol versions of every compiled module, and that every shared object of
`/opt/venvs/rl` loads with all its libraries and symbols resolved and every
top-level module with one imports (torch first; the CUDA driver stub stands
in when no driver is mounted, and what also fails in the operator's Miles
image is listed in `/opt/locks/rl-builds.json`, not counted). A kernel that
compiles at first use, or anything that needs a GPU, is not covered. It
needs no GPU, weights or network.

Facts about the stack (from reading the code and CPU tests; GPU behaviour
depends on what you run):

* Miles' `qwen3` loss mask is wrong on the Nemotron template (each assistant
  turn loses its first tokens); the `nemotron3` type renders the first message
  alone and diffs every later block against a rendered prefix.
* Newer Megatron-Bridge rebuilds the MTP head from
  `mtp_hybrid_override_pattern`; the Lightning patch clears it, so no
  auxiliary MTP loss reaches the trunk and the released MTP tensors stay
  untouched.
* In bridge mode the trainer recomputes the behaviour log probabilities, so
  MoE routing can differ between rollout and training (no rollout routing
  replay).
* SGLang's attention backend `auto` keeps the Mamba layers on a safe kernel;
  the parsers are `nemotron_3` (reasoning) and `qwen3_coder` (tools).
