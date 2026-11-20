# Operator files (templates)

Two local files configure a d153 run on a cluster. Both stay outside the
repository with the operator's other local configuration; the repository
keeps only the templates, with placeholders where a site value goes.

| Template | Local copy | What it holds |
|---|---|---|
| `setup/operator/slurm-profile.example.toml` | the cluster profile (`--cluster PROFILE`) | Slurm partition, account and QOS, storage roots, binaries, node resources, and the phase scoped binds |
| `operator-policy.daytona.toml` (task root) | the sandbox policy (`--sandbox-policy POLICY`, mode 600) | the Daytona grant of Work and of every Judge round (decision 2 of V3_PLAN.md): shapes, live counts, registries, budgets, the Daytona key file and region |

Where the queue is slow, `setup/operator/held/` runs the harness's jobs
inside a node held in advance ("Held allocation" below).

## Profile

* One exclusive node with 8 GPUs, single node (the Judge reaches its
  Daytona sandboxes only through the broker socket on that node). The pinned harness asks Slurm for
  `--exclusive` only for multi node runs, so `exclusive = true` has no
  effect here: the run job asks for the task's 64 CPUs, 1 TiB (1048576 MiB
  in version 3; 512 GiB in v2) and 8 GPUs, which is the whole node only
  where a GPU node has 64 CPUs. The harness asks for the larger of the
  profile's `min_memory_mb` and the task's `memory_mb`, so the profile's
  524288 is only a floor.
* Version 3 launch guard: `task.toml` declares the Judge asset
  `/opt/assets/d153-v3-gates` (a directory, at least 6 entries), and the
  profile binds it read only for the Judge from an operator directory
  (`/srv/site/d153/v3-gates` in the template). Put one small record in it
  per work package WP-v3-2 to WP-v3-7 of `V3_PLAN.md` (its commit and the
  gate it passed) only once that package has landed and passed its gate,
  and write it only with `setup/gate_record.py write`: one schema for
  WP-v3-2 to WP-v3-7 and WP-v3-10, exactly `WP-v3-N.json`, mode 0444, from
  passing check reports only (each report's `ok` true, every required
  check id of the package present, the tree clean at the recorded commit,
  and for WP-v3-7 the Daytona sizing of `setup/daytona_quota.py` fitting
  the stated quota). The guard counts entries only, so nothing else may
  sit in that directory: the tool refuses to write beside any other entry,
  and the check reports and their evidence stay outside it, on operator
  storage (`--evidence-root`). `setup/gate_record.py verify --gates-dir DIR`
  rechecks every record, its mode and, when the evidence root is readable,
  each evidence file's sha256; `setup/gate_record.py required WP-v3-N`
  lists a package's check ids (WP-v3-3 to WP-v3-6 have none planned yet, so
  no record can be written for them until they are).
  Until then the cluster adapter refuses to submit any run of this task
  (`cluster data preparation is incomplete; refusing GPU submission`), and a
  profile without the bind is refused too (`declared cluster asset is not
  covered by its phase bind`). Never bind it into Work. If the Judge image
  lacks the mount point, WP-v3-2 adds it.
* `submit_binary`: the harness puts `--tmp=<storage_mb>M` (1 TiB) on the run
  job. A site whose GPU nodes declare no temporary disk to Slurm
  (`sinfo -o %d` prints 0) refuses such a job at submission ("Requested node
  configuration is not available"), and the dry run does not show it. There
  `submit_binary` is the absolute path of `setup/operator/sbatch-drop-tmp`,
  which drops exactly that argument; the run script still refuses to start
  when `apptainer.temp_root` on the node has less than `storage_mb` free.
  Check the printed run submission once with `sbatch --test-only` (same
  arguments, the wrapper in front).
* `qos = "long"`: the run job asks for agent + verifier + margin =
  432000 + 171900 + 900 s = 604800 s = 168 h (`--time=10080` minutes),
  exactly the limit of a QOS that allows 7 days. The round timeout of
  171900 s (47 h 45 min) is the largest that keeps the job within it, and
  it lets a round in which every trial runs to its agent cap complete: the
  longest, a released segment of 500 x 2, then needs 160924 s (44.7 h);
  with the measured decode rate it needs about 21.4 h at the p95 of the
  high case (`task.toml` states the arithmetic).
* `mount_policy = "scoped"` with explicit binds per phase:
  * Work and Judge: the pre staged GLM-5.3-Flash weights, read only, at
    `/opt/assets/teachers/GLM-5.3-Flash` (the staged path of
    `environment/data-policy.json`; 73 entries, checked file by file by the
    Judge's preflight; stage them on a login node before the run, then
    `python3 setup/gen_teacher_manifest.py --verify-dir DIR`).
  * Judge only: the run record directory at `/run/d153-judge`, writable.
    The Judge appends its scored round events there and refuses a score
    round within 8 h of the previous scored start (1 h in a `pilot-fast`
    run). Make a new empty directory for every run (every pilot rung and
    the official run get their own) and never list it in `work_binds`. The task image holds an
    empty directory at `/run/d153-judge` as the bind target, and the Judge
    accepts that path only as a mount point: without the bind a score round
    ends as `infrastructure_error code=run_record` before any evaluation.
  * Stub runs only (calibration, control, FINAL, gate, raw baseline): the
    read only binds their plan needs (`setup/calibration-agent/codex`). The
    stub runs as the native build of `setup/stub_native.py` (the bundled
    harness copies only a native Agent CLI into Work; "Submit shell").
  * Work and Judge, for rollouts on outside SWE tasks (decisions 32 and
    39): a directory holding `pins.jsonl`, read only, at
    `/opt/assets/outside-pins`, the same directory in both phases (version 3:
    the Judge's environment gate requires the pin of every `outside_pin`
    environment to be this file's pin of that instance, and a round whose
    candidate lists one without the Judge bind ends as an infrastructure
    error, never as the candidate's fault). Work cannot reach the image gate's registry
    API, so resolve the pins of the whole datasets beforehand on a host that
    reaches the gate:
    `D153_IMAGE_GATE=<gate host>/<path key> /opt/venvs/data/bin/python
    /opt/task-tools/rollouts.py resolve --source KIND FILE --out
    DIR/pins.jsonl` inside the task image (KIND `swe-gym`, `swe-smith` or
    `swe-rebench`; FILE: the rows, JSON lines or parquet). The file is keyed
    by instance id, and `SWE-bench/SWE-smith` and `SWE-bench/SWE-smith-py`
    share every instance id, so pin one of them (readiness C14 pinned
    SWE-smith-py, the `swebench/swesmith.x86_64.*` images, and kept the
    `jyangballin` pins in a separate file); since decision 39 `run` takes
    all three sources. Rows the adapter refuses and images the gate did not
    pin are listed in `DIR/pins.jsonl.failed.jsonl`; a rerun that names
    that file as `--pins`, the gate as `--registry` and a new file as
    `--out` keeps the pins it has and asks the gate for the rest. The image holds no directory at the target, so the
    container runtime has to create it.
* Work isolation check (new with harness 4e59f4e, kept in the bundled
  ede1e7c, never met by the runs on 6ff60ae): before any Agent time the run job probes Work with
  its exact argv and fails the run closed when Work sees a Judge only path
  (the task source, the run root, the logs, the image cache, node scratch,
  `judge_authority_root` or a `judge_binds` source not also in
  `work_binds`), the Engine's process, or, for the no network Work, an
  interface other than loopback (`cluster/bluevela/runtime.py`
  `_check_isolation`; the verdict is written to `isolation_check.json`). No
  setting skips it. Keep `[apptainer] network_isolation` at its default
  `"namespace"`: Work's own network namespace keeps loopback, which
  reinforcement learning inside Work needs (Ray, SGLang and NCCL talk over
  loopback TCP, INFERRED), while `"seccomp"` passes the check only when Work
  cannot create any IP socket, loopback included. Where the site's
  `apptainer.conf` gives containers no PID namespace (the check then reports
  that Work sees the Engine's process), set
  `process_namespaces = "harness"`. Run the dry run and a short smoke on the
  site before any rung: the template's binds pass the path rules by
  construction (no Judge only source is bound into Work), but the site's
  mounts decide the rest.
* `walltime_margin_seconds = 900` is part of the wall time arithmetic in
  `task.toml`.
* `[storage] run_root` holds Work's `/workspace` and `/home/agent` and, under
  `judge-rounds/agent-N/workspace`, a copy of `/workspace` for every
  submission (interval refusals and check only rounds included), made file
  by file while Work is paused and kept after the round. Size it for the
  submissions times `/workspace` (a full candidate alone is about 66 GB), and
  put it on storage whose small file creates are fast: Work writes one
  sample file per consumed example there, and every snapshot copies each of
  them again. On a shared parallel file system one create took 0.22 s (200
  files in 43.7 s from a compute node) and 0.35 s (300 in 105.8 s from a
  login node) in two windows of 2026-10-07 and 0.3 ms at other times, so in
  such a window 30,000 samples would cost about 2 h to write and as long
  again in every snapshot (INFERRED); node scratch (Work's `/tmp`) took 4 ms
  for 200 files. Time 1000 creates under the run root before a rung.
* `[builder]` is required by the profile loader but used only when the
  image cache has no valid SIF for the task (next section). Where the site
  has no podman, place the SIF first; a run whose dry run prints `False` on
  its `Cache hit:` line would submit a build job that cannot run there.

### Codex behind the gateway

Cluster runs copy the host `codex` binary into Work and skip the Docker image
setup that writes a Codex model provider. The bundled harness (ede1e7c) names
the provider at launch instead: with `RSI_AGENT_API_BASE_URL` set, every
Codex command carries `-c model_provider=rsi_proxy` and sets that provider's
`name`, `base_url` (from `OPENAI_BASE_URL`, which the harness sets to
`RSI_AGENT_API_BASE_URL`), `env_key = "OPENAI_API_KEY"` and
`wire_api = "responses"` with `-c` (`src/rsi_loop/harness/agent/codex.py`
`_PROVIDER_FLAGS`; harness 6ff60ae passed none). A command line `-c`
overrides every config file, so a provider of any other name in a system
config (as the P6 and P7 Codex arms used, with their retry, stream idle and
transport settings) is no longer the one Codex uses. Give the provider's
other settings to `rsi_proxy` itself, in a system config file bound read
only through `work_binds`
([`codex-system-config.example.toml`](codex-system-config.example.toml)):

```toml
# codex-system-config.toml: no secret here; Codex reads the key from
# OPENAI_API_KEY, which the harness sets from RSI_AGENT_API_KEY.
model_provider = "rsi_proxy"

[model_providers.rsi_proxy]
name = "rsi_proxy"
base_url = "https://<gateway>/agent"  # equal to RSI_AGENT_API_BASE_URL
env_key = "OPENAI_API_KEY"
wire_api = "responses"
request_max_retries = 100
stream_max_retries = 100
stream_idle_timeout_ms = 1800000
supports_websockets = false
```

The launch flags set only the four keys above, so the retry, stream idle and
transport keys of this table stay in force (INFERRED: Codex merges its config
layers key by key and a `-c` override replaces only the key it names; this
is the documented behavior of `-c`, not yet measured with Codex 0.162.1 on
the new pin, so check `request_max_retries` in a Work shaped probe before a
Codex arm runs on it).

Append the bind to the profile's existing `work_binds` (a profile sets the
whole list, so keep every entry it already has, such as the teacher weights
and the outside pins):

```toml
[apptainer]
work_binds = [
  # keep the existing entries of the profile here
  { source = "/srv/site/d153/ops/codex-system-config.toml", target = "/etc/codex/config.toml", read_only = true },
]
```

* Bind the file, not the `/etc/codex` directory. The harness binds its Stop
  hook at `/etc/codex/hooks.json` before the profile binds, and a directory
  bind would hide it.
* Keep `base_url` equal to `RSI_AGENT_API_BASE_URL` (its form per backend:
  `setup/egress_gateway/README.md`, "Work side"). The no-network Work pins
  only that host, and Codex retries an unreachable host without a bound, so a
  mismatch stalls the Agent instead of failing the run.
* Use `RSI_AGENT_API_KEY` without `--agent-auth local`. With both, the runtime
  still installs the local `auth.json` in Work (the full ChatGPT login,
  refresh token included) while the network pin follows the API key. A
  Codex launcher should refuse any `--agent-auth` argument, and the run's
  checks should find no `/home/agent/.codex/auth.json` inside Work.
* Codex merges this system layer with the user config the harness writes
  (`[features] hooks = true` only): in a Work shaped apptainer probe with
  Codex 0.162.1 on harness 6ff60ae the provider came from this layer
  (requests reached its `base_url`; without the layer Codex went to its
  built in provider) and the Stop hook of the user layer fired.
* The operator stub agent is the Codex of stub runs, and it ignores every
  flag; the provider matters only for a real Codex arm.
* Optionally add `[features]` with `plugins = false`, `remote_plugin = false`
  and `apps = false`, so Codex opens no startup connections to other hosts.

`setup/tests/test_codex_system_config.py` pins the bundled harness behavior
this relies on (run it with the harness's own environment).

## Task image (SIF)

The harness looks for the task image in its image cache before it builds
anything. `rsi-harness run` (with `--dry-run` too) plans
`<image_cache>/<key>.sif` with a sidecar `<key>.sif.sha256`, where the key
is a sha256 over the harness's cache schema and the content digest of
`environment/` (the build context: paths, modes and bytes). When the SIF
exists and the sidecar verifies its bytes, the run uses it and submits no
build job. The harness's own build job converts the Dockerfile with podman
and then Apptainer; on a site without podman the operator builds the SIF
with Apptainer and places it in the cache instead (M2 does it this way):

1. From a clean checkout of the run's commit (no bytecode below
   `environment/`), on a build node with at least 16 CPUs (the compile
   steps run 16 jobs), network access for the pinned downloads, and
   scratch for `APPTAINER_TMPDIR` and `APPTAINER_CACHEDIR` with room for
   the unpacked image and the SIF (the base weights and the baked datasets
   make it hundreds of GB; the readiness C1 build took 3 h 30 min on 16
   CPUs and wrote a SIF of 115.7 GB):

   ```bash
   python3 environment/tools/build.py check-context --official
   python3 environment/tools/build.py apptainer-def --out "$SCRATCH/d153.def"
   apptainer build --fakeroot "$SCRATCH/d153.sif" "$SCRATCH/d153.def"
   ```

   Before the official build, write `environment/pool-excluded.json` with
   `setup/gen_pool_exclusions.py` (its text has the command) over the
   previous image's pool: it lists the pool rows the Judge's protected
   n-gram screen refuses, which the build leaves out, and `check-context
   --official` refuses an incomplete list or one made with another
   benchmark part of `tests/assets/protected-shingles.bin` (the list
   records that part's digest, so a table rebuilt after a change of
   `instruction.md`, `README.md` or `GENERATOR_REVIEW.md` alone keeps it
   valid). The
   definition runs every step of the Dockerfile (both stages, the
   recorded web replays included; `check-context --official` refuses a
   context without them) and keeps the Dockerfile's per command build
   variables. `apptainer-def` can also split the same build into stage
   builds (`--stage`, `--steps`, `--base-sif`, `--stage-file`) that run as
   separate jobs; the last one must run the `authority` step. The task
   allows 43200 s for the build.
2. The run command of the task README with `--dry-run` (from the task
   root, with the run's profile and policy) prints the cache path on its
   `Image:` line and `False` on its `Cache hit:` line.
3. Copy the SIF to that path and write its sidecar in `sha256sum` format
   next to it: `cd <image_cache> && sha256sum <key>.sif > <key>.sif.sha256`.
4. Run the dry run again: its `Cache hit:` line reads `True`. Then freeze
   the authority from this SIF
   (`setup/prepare.py authority --sif <image_cache>/<key>.sif`).

The key covers the modes of every file and directory below `environment/`,
so a checkout made under another umask has another key: always take the
path from the dry run of the checkout that is launched. A symbolic link at
`<image_cache>/<key>.sif` to the SIF works as well as a copy (the sidecar
names `<key>.sif`; checked with a dry run on the target cluster). With a
cache hit the dry run reads the whole SIF to check the sidecar (about 80 s
for 115 GB there), the real submission reads it twice more on the submit
host and the run job once more on the node.

`prepare.py authority --sif` runs Apptainer over the image and reads the
Judge trees and the released weights in it (about 6 min there): run it in
a job, not on a login node. It writes `tests/assets/prepared-authority.json`
of the checkout it runs in, and `raw-baseline freeze` writes
`raw-baseline-fast.json` there too. Every run freezes a copy of the task
directory it is launched from, so launch every stub run and every rung from
that checkout, or commit both files first: without the authority every
Judge round ends as an infrastructure error.

Any change below `environment/` changes the key and needs a new SIF and so
a new authority freeze, because the Judge checks the image against
`tests/assets/prepared-authority.json` in every round. The protocol identity
takes only the Judge view of that file (the NeMo Evaluator and serve venvs,
the layers, the verify mirror, the protocol environment root, the released
weights and the CUDA foundation lock of the train venv, the LoRA merge
stack until P2), so a SIF that
changes only the Work side (Work tools, Work locks and venvs, web replays,
baked data) keeps the identity and the calibration: `setup/prepare.py
authority` replaces the frozen authority then, also under a frozen
calibration, and prints the old and new Work side digests. A different
Judge view is refused; it needs the old authority and calibration removed
deliberately first, and a new calibration. A change of `instruction.md`
alone changes neither the image nor the identity.

## Policy

Copy `operator-policy.daytona.toml`, replace the Daytona key file
placeholder and the image gate host placeholder (the gate's public name,
Work's only registry), and keep everything else unless a measurement says
otherwise. Install the harness venv with the `daytona` extra (`uv sync
--extra daytona` in the bundled RSI-Harness, `daytona==0.227.0`), and make
sure the compute node reaches Daytona's API and toolbox proxy (or set
`proxy` in `[environments.host.daytona]`). `setup/tests/test_policies.py`
recomputes the reservation header and resolves the grant through the pinned
harness (`resolve_env_grant` with a unit parent and
`validate_cluster_sandbox` with `multi_node=False`).

Before any run on Daytona (V3_PLAN.md, "Sandboxes on Daytona"; VERIFIED
facts measured on 2026-10-30 with the organization's key of then, which had
`write:sandboxes` only, and on 2026-11-04 with its replacement):

* The key. The key of 2026-10-30 got 403 on a delete and an empty listing.
  Its replacement of 2026-11-04 deletes and lists (MEASURED 2026-11-04 from
  the operator host with `setup/daytona_live_checks.py keymode`: a delete
  answers in about 0.24 s, a read finds nothing about 1.5 s later, and a
  listing by labels finds a new sandbox, at worst about 1.5 s after its
  create; the same key file on the cluster login host, compared by hash;
  the old key now answers 401). The bundled harness (ede1e7c, since its pull
  request 40 at b30cbe3) deletes with it; for a key that may not delete it keeps the
  stop path, where a refused delete becomes a stop confirmed by a read that
  finds nothing (a sandbox still starting is waited for first; one kill can
  take up to about 270 s, 330 s for the first). Its broker records every
  sandbox it creates in the run's sandbox ledger,
  `<run_id>.sandboxes.jsonl` beside the run's lease (on a cluster the run's
  `leases` directory under the profile's `run_root`), which `rsi-harness
  recover` and `cleanup` read beside the listing; its template build
  sandboxes carry no labels, so only that ledger names them. A sandbox
  still there after its stop is a leftover: the kill fails naming it, the
  ledger keeps it, and the next `recover` tries again. Keep the run's
  `leases` directory until `setup/daytona_reap.py count` reads 0 after the
  run. A later key rotation could drop delete or list again: the egress
  check refuses the launch then.
* The shape. Every sandbox asks 4 vCPU, 8192 MiB and 10240 MiB, the
  organization's ceiling; Daytona runs any larger request at 4 vCPU, 8 GiB
  and 10 GiB without saying so, so never raise a per container value in a
  local copy. Measure that the largest SWE-bench Verified and Terminal-Bench
  2.1 images with the d153 runtime layers fit in 10 GiB (WP-v3-7).
* The quota. Daytona cannot pause a sandbox: the broker freezes Work's
  sandboxes with signals before a round, so they keep counting and billing
  beside the Judge's 84. With Work's 80 and 4 for probes the peak is 168
  sandboxes (672 vCPU, 1344 GiB of memory, 1680 GiB of disk). Once the
  owner states the quota, run `python3 setup/daytona_quota.py --vcpu N
  --memory-gib M [--disk-gib D] [--sandboxes S] --policy POLICY
  --task-toml task.toml`: it prints the largest Work cap that fits (at
  least 16) and the peak's hourly cost (about 56 USD at 168, INFERRED from
  the list prices of the operator's run kit), and exits 1 when the
  committed cap does not fit; a smaller cap changes the policy, `task.toml`
  and the instruction together. The owner approves the spend first.
* Isolation. Any key of the organization can exec into any of its
  sandboxes: the environment route runs in an organization of its own, and
  nothing else of the organization runs beside a d153 run (the operator's
  own exp2 runs included).
* Network. The organization must allow per sandbox network settings, or
  its own policy replaces Work's none (outbound is open by default):
  measure that a Work sandbox has no network before the first run, and
  that pulls from `mirror.gcr.io`, `ghcr.io` (the 2 derived images, readable
  anonymously or set up in the organization) and the image gate's public
  host work.
* The CPU count. `nproc` reads 48 in a 4 vCPU sandbox; the cgroup aware
  count is a gate item of WP-v3-7 before `gate-swe` and `gate-tb21`.

Work's live cap is 80 in version 3 (96 since decision 38 for P5, 40 from
decision 36 for P3, 12 before), to be checked against the quota as above.
The harness takes the task's request when it names one, so `task.toml`
(`[metadata.rsi_harness.sandbox.environments.work.limits] max_envs_live`)
and the policy change together: a policy that permits less refuses the
run (`requested 80, operator permits 40`), and a policy that permits more
grants only the task's 80. The policy's other Work caps (containers 80,
CPUs 320, memory 655360 MiB, disk 819200 MiB, 320 running execs) and the
host's pools (`pool_cpus` 768, `pool_memory_mb` 1572864, `pool_disk_mb`
3932160) go with it; the reservation is then 658 of 768 CPUs, 1346347 of
1572864 MiB and 1679360 of 3932160 MiB. The harness refuses a run whose
pool sizes differ from a reservation still outstanding (`sandbox pool
capacity differs from outstanding reservations`), so a run with other
pools is admitted only after the previous run's reservation is released
(as P3 was after P2's). Set the monitor's `work_env_cap`
(`setup/monitor/config.example.toml`) to the same 80.

The broker client of the SWE path (`tests/d153nel/broker.py`, and Work's
byte equal `environment/tools/d153nel/broker.py`) waits on the grant's live
quotas (`LIVE_QUOTAS`) and, since the sync with `main`, on the provider's
capacity. On the bundled harness (ede1e7c, since b30cbe3) a Daytona refusal for capacity
(a rate limit or the organization's quota) that a read by name proves made
nothing is answered as `quota` with the field `provider_capacity`
(`sandbox_envs.py` `env_create`); a create that no runner took is one only
within a queue timeout, which the policy's `queue_timeout = "off"` never
asks for (the organization refuses it, harness pull request 48), so such a
create fails after the harness's 180 s as an ordinary setup error; the
client waits on it during sandbox start with backoff from 5 to 60 s, for at
most 900 s (its `capacity_wait` events and the `capacity_waits` counter),
then raises it. Any other provider refusal at create is a `SetupError` that
the harness answers with code `infrastructure`, which the client replays at
most 6 times within seconds. When either gives up, the backend records a
start fault and raises `SandboxInfraError` (`tests/d153nel/backend.py`),
which the eval loop retries as an infrastructure error. A broker
`quota_wait` in a round's `records/faults.jsonl` therefore never means the
organization's quota; its `field` names the grant quota it met. The
Terminal-Bench 2.1 environment (`tests/tbenv/d153rl`) waits on both refusal
shapes with the same backoff (its own `capacity_wait` events); the SWE
phase's wait on the rolled back `infrastructure` refusal is open work of
WP-v3-5.

A Work sandbox still live at a submission also costs time: the harness
freezes every live Work sandbox, one after another (`SandboxEnvs.freeze`;
on Daytona its processes are stopped with signals and the sandbox stays
started), before it pauses Work and copies `/workspace`, and all of it
counts against the hour (ten minutes before decision 38) of the agent route
snapshot, which the Judge measures at its own start. The time per sandbox
is not measured on Daytona (on E2B it was INFERRED at about 32 s from E2B's
documented pause rate). The instruction tells the agent to destroy every
sandbox before the snapshot and why, and names no number. In P2 no round
froze one (the harness lease showed Work with no sandbox env from 11:38:46
KST, before round agent-1, through the end of round agent-2); round
agent-1 failed the snapshot check for another reason: its snapshot phase
(Work paused, `/workspace` copied) ran from about 11:43:16 to 12:00:46 KST,
about 17 minutes, with no sandbox live; after the agent moved unreferenced
files out of `/workspace`, round agent-2's took about 30 s (12:07:48 to
12:08:18 KST). Time the freeze on Daytona (freeze N idle sandboxes one
after another, with the organization otherwise idle) before the first v3
pilot and scale it to the live cap.

The tools (offline tests in `setup/tests/test_operator_tools.py`, no live
test): `setup/daytona_prewarm.py` fills Daytona's image cache,
`setup/daytona_reap.py` counts and ends leftovers (`count` before a launch,
`reap` after an abnormal end), `setup/daytona_egress.py` checks Work's
network none before every launch, all with the stop cleanup and the local
ledger of `setup/daytona_ops.py` and `setup/daytona_ledger.py`
(`D153_DAYTONA_LEDGER`, default `d153/daytona-ledger.jsonl` under the
user's cache directory; keep
one ledger on the host that runs the tools), and the key from the file in
`D153_DAYTONA_KEY_FILE`. A launch kit's Daytona precheck before every
submission is, in this order,

```bash
D153_DAYTONA_KEY_FILE="$DAYTONA_KEY_FILE" python3 setup/daytona_egress.py --report "$OUT/daytona-egress.json"
D153_DAYTONA_KEY_FILE="$DAYTONA_KEY_FILE" python3 setup/daytona_reap.py count --run-root "$RUN_ROOT" --report "$OUT/daytona-before.json"
```

(`$RUN_ROOT` is the cluster profile's `run_root`)

and the launch goes on only when both exit 0. The egress check creates one
ephemeral sandbox the way the broker creates Work's (block all, no
allowlist, 4 vCPU, 8 GiB, 10 GiB, from a pinned SWE-bench Verified image the
prewarm cached), tries TCP connections to public hosts on port 443 with
every tool the image has, and ends the sandbox: it passes only when every
attempt failed and the sandbox is gone, and only when the key still lists
and deletes (a listing by the probe's labels found it, and its cleanup was
a delete; `key_mode` in the report), the key mode the WP-v3-7 record
states and `count` relies on. Network none on Daytona holds only
while the organization allows per sandbox network settings (outbound
internet is open by default, and the harness never checks the setting), so
it runs at every launch, not once. Any other result (a connection that
succeeded, no probe tool, a failed create or exec, a sandbox left behind)
refuses the launch; ask the organization's owner about its network
settings before trying again. The count then must report `live_sandboxes`
0 and no unconfirmed candidate (it also sees an egress probe sandbox that
was not ended). It reads, without writing it, the harness's run sandbox
ledger of every run under `--run-root` (`<run_id>.sandboxes.jsonl` beside
each run's lease), which also names the broker's template build sandboxes
that carry no labels and no lease names, so it needs no `rsi-harness
recover` first; an entry without a sandbox id whose name finds nothing is
unconfirmed for the harness's 360 s (its create may still land). With a key
that can list, the listing covers the whole organization, and any sandbox
that no d153 label or d153 source names is reported as `foreign` and
refuses the launch too: the organization stays exclusive to the run. After
an abnormal end, `reap --run-id RUN --run-root "$RUN_ROOT"` (or
`rsi-harness recover --cluster`) ends the run's sandboxes, its unlabelled
template build sandboxes by the ledger's metadata and name.

## Submit shell

Set `APPTAINER_NO_MOUNT=bind-paths`, leave the legacy bind variables unset,
set no proxy variable, and give the Work agent its gateway settings
(`setup/egress_gateway/README.md`, "Work side"). Mode variables
(`RSI_D153_MODE`, `RSI_D153_RUN_KIND`, `RSI_D153_SEGMENT`, `RSI_D153_SUBSET`,
`RSI_D153_ACCEPTED_AT`, `D153_GATE_ONLINE_ENV`), `D153_RECEIPT_PUBKEY` and,
in version 3, `D153_ENVROUTE_PUBKEY` (the environment route's receipt key,
`python3 setup/env_route pubkey --config FILE`, which the Judge's candidate
gate checks every route receipt of `environments.jsonl` with) reach the
Judge through `task.toml` `[verifier.env]`; the task README lists when each
one is set. A Judge round whose candidate lists route environments without
it ends as an infrastructure error.

* `python3` in this file is a Python 3.11 or later (the harness venv's
  works; a site's system `python3` can be older), and `rsi-harness` runs the
  checkout's own `RSI-Harness/src` (on `PYTHONPATH`, or installed editable):
  every run freezes the harness source it runs from.
* The harness copies the `claude` it finds on `PATH` into Work and runs it
  there, and the dry run does not print its version: put the native Claude
  Code build that was checked through the gateway's agent route first on
  `PATH` and compare `claude --version` (`RUN_INFO.json` records it as
  `agent_version` after the submission). The bundled harness (ede1e7c, since 4e59f4e)
  refuses a script launcher (a file starting with `#!`, such as npm's
  wrapper) and pins Claude Code 2.1.296
  (`src/rsi_loop/harness/agent/versions.py`); another version still runs,
  with an `agent_version_mismatch` event in the run's record. The gateway's
  agent route was checked with 2.1.289, so either check 2.1.296 through the
  route before a rung or keep 2.1.289 and the recorded mismatch
  (`setup/prepare.py launch-check` reports both). Stub runs need the stub as
  `codex` instead, as a native binary: build it once per checkout with
  `python3 setup/stub_native.py --out "$STUB_NATIVE"` (a directory outside
  the repository; see the tool's text for static linking) and put
  `$STUB_NATIVE` first on `PATH` with `D153_STUB_DIR="$STUB_NATIVE"` set for
  `setup/prepare.py`, which checks that the build holds this checkout's stub
  byte for byte; `codex --version` prints `codex-cli 0.0.1` (the harness
  records the difference from its Codex pin as an `agent_version_mismatch`
  event; a stub never calls a model). A real Codex CLI found there would be
  run with the model `stub`.
* `D153_IMAGE_GATE=<gate host>/<path key>` carries the gate's secret path
  key into Work: name it in `RSI_AGENT_SECRET_ENV_NAMES=D153_IMAGE_GATE` (the
  harness then blanks its exact value in the agent output it keeps) and list
  the path key file in the monitor's `[redact] files`. `D153_RECEIPT_PUBKEY`
  in `RSI_AGENT_EXTRA_ENV` as well makes Work's `egress.py` check the
  gateway's receipt key against it, and `D153_ENVROUTE_PUBKEY` there makes
  Work's `envroute.py` and `validate-candidate` check the route's.
* The submission blocks: the harness waits on its jobs, prints the run
  job's id (`Submitted run job: N`) but not the run directory, and `Ctrl-C`
  cancels the run job; since `ede1e7c` a SIGTERM or SIGHUP to the harness
  does too, unless it started with that signal ignored (`nohup` ignores
  only SIGHUP), so never kill the harness of a live run. Start it detached
  (`nohup setsid COMMAND > LOG 2>&1 < /dev/null &`); the run directory is
  the newest `<run_root>/<run id>/` whose `RUN_INFO.json` names that job as
  `run_job_id`. A run that should end
  before its Slurm limit (a stub run, a smoke) gets a lower limit right
  after the submission: `scontrol update JobId=<run job> TimeLimit=HH:MM:SS`
  (a user may lower a job's limit, not raise it).
* Work reaches the gateway and the image gate through the operator
  services' tunnels, and a new services job or tunnel has new URLs that a
  running Work agent never learns: submit only when the services job
  outlives the run's agent time plus one round, and take the agent settings
  and the policy's Work registry from the current URLs every time.

## Held allocation

Where an 8 GPU job waits long in the queue, the operator can hold a node
ahead of time and run the harness's jobs inside it. `setup/operator/held/`
holds a shim for the six Slurm commands of the profile; with `HOLD_JOB`
set, every job the harness submits (the run job, and the image build job
on a cache miss) runs as one step of the held job, and without it every
command passes straight to Slurm. `setup/tests/test_held_shim.py` drives
the harness's own `SlurmScheduler` through it against a fake Slurm.

What the harness sees, and how the shim gives it:

| Profile binary | Harness call | Through the shim |
|---|---|---|
| `submit_binary` | `sbatch --parsable ... SCRIPT` | the request is checked against the held job, recorded under `HOLD_STATE_DIR` and handed to a detached supervisor; prints a shim job id (16 digits: `10^15 + hold * 10^4 + n`, above any id Slurm issues) |
| `status_binary` | `squeue --noheader --jobs=ID --format=%i\|%T`, and `--format=%j` for the name check | `PENDING` until the step starts, `RUNNING`, then `COMPLETING` while the step's accounting is read; nothing once it ended (as after a purge); the name list includes active shim jobs |
| `accounting_binary` | `sacct --noheader --parsable2 --allocations --jobs=ID --format=JobIDRaw,State%32,ExitCode` | the step's own accounting row (`sacct --jobs=HOLD.STEP`), so `COMPLETED 0:0`, `FAILED 3:0`, `OUT_OF_MEMORY`, `TIMEOUT` or `NODE_FAIL` come from Slurm; a cancelled job reads `CANCELLED by UID` |
| `cancel_binary` | `scancel ID` (on an interrupt) | SIGCONT and SIGTERM to the step, SIGKILL `HOLD_KILL_WAIT` seconds later (30, as the site's KillWait), or the waiting step dropped |
| `control_binary` | `scontrol show hostnames` (multi node only) | passed through |
| `remote_binary` | `srun --jobid=ID --overlap ...` (the watcher's stop) | a running shim id becomes the held job's id |

The supervisor waits while the held job is pending, then runs
`srun --jobid=HOLD --nodes=1 --ntasks=1 --cpus-per-task=C --exact --mem=M
--gres=gpu:G --time=T --output=... --error=... SCRIPT` with the submission
environment less its Slurm input variables (`SLURM_*`, `SRUN_*`,
`SALLOC_*`, `SBATCH_*`, except `SLURM_CONF`), from a copy of the script
made at submission (as sbatch copies it), and writes the output and error
files that the harness named (`%j` is the shim id). Inside the step,
`SLURM_JOB_ID` is the held job's id; `HELD_SHIM_JOB_ID` names the shim
job. The step does not use `--overlap`, and a full node step (all CPUs,
all memory, all GPUs) starts beside the held job's batch step and beside
the monitor's and the watcher's `--overlap` steps. Partition, account,
QOS, constraint, `--tmp` and `--exclusive` are recorded but not applied,
since the held job already has its allocation (the run's driver checks
node scratch itself).

The shim refuses, before any record exists:

* more than one node or task, or more CPUs, memory or GPUs than the held
  job has;
* GPUs, CPUs or memory that the active shim jobs of the same held job
  already hold, so a second 8 GPU run is refused while one is pending or
  running, and so is any job beside the run's 64 CPUs (checked under a
  lock, so of two concurrent submissions exactly one is accepted).
  `HOLD_QUEUE=1` lets such a job wait as a queued job would (its step
  limit is then cut when its `srun` starts, not when the step does), and
  `HOLD_OVERLAP=1` lets steps share CPUs and memory (never GPUs);
* a time limit beyond what the held job has left less `HOLD_END_MARGIN`
  (300 s, in whole minutes, since Slurm rounds a step's limit up to the
  minute); `HOLD_ALLOW_SHORT=1` accepts the job and cuts its step limit to
  that, so it ends as `TIMEOUT` (SIGTERM, then SIGKILL after KillWait)
  before the held job ends, instead of being cut down with it;
* a held job that has ended, and an existing release file.

A cancel follows `scancel` of a batch job: the job reads `CANCELLED` even
when its script catches SIGTERM and exits 0, and once the step has ended
(`COMPLETING`) `scancel` is refused as Slurm refuses it, so the step's own
end stands. If the step was created in the instant `scancel` ran, the
supervisor sends the SIGTERM itself.

When the held job ends under a running step (its release file, a node
failure), Slurm first records the step with the held job's end,
`COMPLETED 0:0`, and only seconds later with its own, `CANCELLED 0:15`.
The shim therefore takes a `COMPLETED` row only when `srun` saw the task
exit 0 and the held job still runs; otherwise it waits for the step's own
row (up to `HOLD_ACCOUNTING_WAIT`, 180 s), and a held job that ended under
the step reads `CANCELLED` with `srun`'s status.

The held job is never cancelled through the shim: `scancel` refuses its
id (also written with leading zeros), its `batch` and `extern` steps and
any scancel by filter (user, name, partition, state) while a hold is
known, and `scontrol` refuses any change to it. This holds without
`HOLD_JOB` too, for every held job a record names.

One difference from a batch job remains: the step's `srun` and its
supervisor live on the login node that submitted it (detached from the
terminal and from the harness). A login node restart ends `srun`, and Slurm
then ends the step; the record reads that end back from accounting, as it
does when only the supervisor dies. A supervisor error never marks a job
`FAILED` while its `srun` still runs, and when the records cannot be read
(a shared storage fault) `squeue` and `sacct` answer with the transient
error the harness retries, rather than one that ends its wait. Run the
harness on one login node inside `tmux`, and detach rather than close
that session: since `ede1e7c` the SIGHUP of a closed session makes the
harness cancel the jobs it submitted.

### Setting it up

1. Hold the node. The held job must cover the largest job it will run
   (P1: 8 GPUs, 64 CPUs, 512 GiB, 68 h of wall time) plus the B checks run
   before it:

   ```bash
   #!/bin/bash
   #SBATCH --job-name=d153-hold
   #SBATCH --partition=SITE_GPU_PARTITION
   #SBATCH --account=SITE_ACCOUNT
   #SBATCH --qos=long
   #SBATCH --nodes=1
   #SBATCH --gres=gpu:8
   #SBATCH --cpus-per-task=64
   #SBATCH --mem=1600G
   #SBATCH --time=4-00:00:00
   #SBATCH --output=/srv/site/d153/hold/hold_%j.out
   echo "$SLURM_JOB_ID $(hostname) $(date -u +%FT%TZ)" > /srv/site/d153/hold/HELD
   while [ ! -e /srv/site/d153/hold/RELEASE ]; do sleep 60; done
   ```

2. A copy of the run's profile with the binaries pointed at the wrappers of
   a checkout on shared storage (everything else unchanged):

   ```toml
   [scheduler]
   kind = "slurm"
   submit_binary = "/srv/site/d153/repo/nemotron-lightning-swe-sft-frontier/setup/operator/held/bin/sbatch"
   status_binary = "/srv/site/d153/repo/nemotron-lightning-swe-sft-frontier/setup/operator/held/bin/squeue"
   accounting_binary = "/srv/site/d153/repo/nemotron-lightning-swe-sft-frontier/setup/operator/held/bin/sacct"
   control_binary = "/srv/site/d153/repo/nemotron-lightning-swe-sft-frontier/setup/operator/held/bin/scontrol"
   cancel_binary = "/srv/site/d153/repo/nemotron-lightning-swe-sft-frontier/setup/operator/held/bin/scancel"
   remote_binary = "/srv/site/d153/repo/nemotron-lightning-swe-sft-frontier/setup/operator/held/bin/srun"
   ```

   The shim records the run job's `--tmp` without applying it, so this
   copy needs no `sbatch-drop-tmp` ("Profile" above). With `HOLD_JOB`
   unset the shim hands `--tmp` to Slurm unchanged, so a run outside a hold
   keeps the profile with that wrapper.

3. In the submit shell (`setup/prepare.py` passes its environment on to the
   harness), and in the shells of the watcher and of `heldslurm.py jobs`:

   ```bash
   export HOLD_JOB="$(cut -d' ' -f1 /srv/site/d153/hold/HELD)"   # or the id sbatch printed, while it is pending
   export HOLD_STATE_DIR=/srv/site/d153/held-state                 # shared storage, the same in every shell
   export HOLD_RELEASE=/srv/site/d153/hold/RELEASE
   # optional: HOLD_SLURM_BIN (the real Slurm commands, when PATH does not find them),
   # HOLD_PYTHON (default python3, 3.9 or later), HOLD_END_MARGIN (300 s),
   # HOLD_ALLOW_SHORT=1, HOLD_QUEUE=1, HOLD_OVERLAP=1
   ```

4. Check it: `setup/operator/held/bin/sbatch --test-only --wrap true`
   names the held job and its state, and the harness's dry run prints the
   shim's `sbatch` in its run argv.

### B checks and P1 inside the hold

Run them exactly as "Order before P1" and "P1 launch settings" below say,
with `PROFILE` the held profile copy and the variables above exported:
`setup/prepare.py raw-baseline run --kind pilot-fast ... --execute`, the
freeze, `setup/prepare.py fast-rehearsal run ... --execute` (B3), the agent
smoke (B4) and then P1 with the task README's run command. A harness run
asks agent + verifier + margin seconds: P1 asks 244800 s (68 h), and the
two stub runs of B3 (the raw baseline run and the rehearsal) pass no
`--timeout`, so they ask the full 604800 s (168 h). The shim refuses a job
longer than what the held job has left less its end margin. For a run that
the watcher or its stub ends early (the B3 stub runs), set
`HOLD_ALLOW_SHORT=1` for that command only: its step limit is cut to the
held job's end less the margin, which is then its hard job time limit (a
shim id is not a Slurm job id, so `scontrol update` cannot lower it). P1
fits a 4 day hold while less than 27 h 55 min of it has passed; later,
decide between `HOLD_ALLOW_SHORT=1` (the hold's end, less the margin,
becomes P1's hard stop) and a new hold. A job script of the operator's own (a measurement,
an image check) goes in the same way:
`setup/operator/held/bin/sbatch job.sh` reads its `#SBATCH` lines. Each
harness run must end before the next one is submitted; the shim refuses
a second one while the first is pending or running. To look at the node
during a run, attach to the held job with `srun --overlap` as below
rather than submitting a job.

The run job id in `RUN_INFO.json` is then a shim id. The watcher stops the
agent through the profile's remote binary, which the shim maps onto the
held job; the monitor's sampler attaches to the held job itself:

```bash
srun --jobid="$HOLD_JOB" --overlap --nodes=1 --ntasks=1 \
  python3 -B setup/monitor live --config "$MONITOR_CONFIG" --out "$OUT" --sample
python3 setup/operator/held/heldslurm.py jobs    # every shim job: state, exit code, step, reason
setup/operator/held/bin/scancel "$RUN_JOB"       # ends that run's step only
```

Each record (`$HOLD_STATE_DIR/<shim id>/`) keeps the request, the script
copy, srun's log, the step id, the step's time limit and the final state.

### Releasing the node

`python3 setup/operator/held/heldslurm.py release` creates the release
file once no shim job of the held job is pending or running (it refuses
and names them otherwise; `--force` skips that check, and any step still
running then ends with the held job as `CANCELLED`). The hold's loop ends
within a minute and the held job completes. Unset `HOLD_JOB` afterwards;
the wrappers then pass every new submission straight to Slurm.

### Decision 33: what to redeploy (2026-10-09)

Decision 33 (task statements and environments from any model, responses
only from the teachers or self; `SWE-bench/SWE-smith` and
`SWE-bench/SWE-smith-py` freed from `SWE-bench/*`) changes both copies of
`data-policy.json`, the row screen code and the Judge, so before the next
rung:

1. Egress gateway: restart it on the new tree, including the review fixes
   of decision 33 (it refuses to start when the two policy copies differ,
   or when the generator roles or deny exceptions are malformed, and it
   enforces the deny list and the row screens at fetch time). Check with
   `python3 setup/egress_gateway check --config FILE` that the policy
   sha256 is the new one.
2. Image gate: nothing to redeploy. No gate rule names the SWE-smith image
   namespaces (`jyangballin/swesmith.x86_64.*`, `swebench/swesmith.x86_64.*`);
   check that the local `extra_deny_globs` do not either.
3. Task image: rebuild the SIF (the Work copy of the policy, `build_assets.py`,
   `judge_integrity.py`, `egress.py`, `manifest-schema.json`, `rollouts.py`
   and `swe_grade.py` changed) and freeze the authority again; the Judge change
   (`tests/integrity.py`) alters the protocol identity, as the other P2
   Judge changes do. The image build screens the baked pool without the
   role split and reads generator fields exactly as before decision 33 (the
   review restored the reading of objects under `task_generator` fields),
   so the baked pool and `pool-excluded.json` keep their rows.
4. Optional, defense in depth: `rollouts.py` refuses SWE-smith instances of
   `pallets/flask` and `sympy/sympy`, but the image gate would serve their
   images (`*/swesmith.x86_64.pallets_1776_flask.*`,
   `*/swesmith.x86_64.sympy_1776_sympy.*`, whose `/testbed` holds the
   source of a benchmark repository at a pinned commit; the SWE-smith mirror
   drops the upstream git history, and whether that commit already contains
   benchmark fixes is not checked); add those two globs to
   `extra_deny_globs` to refuse them at the gate too.

### Decision 39: what to redeploy (2026-10-11)

Decision 39 (any image in Work's outside rollouts) changes only Work side
files: Work's copy of the sandbox backend
(`environment/tools/d153nel/backend.py`), `rollouts.py`, `bootstrap.json`,
`build.py` and `setup/static_check.py`. Nothing under `tests/` changes and
no protocol input changes, so the protocol identity, the calibration and the
pilot raw baseline stay.

1. Pins: bind the directory whose `pins.jsonl` holds the SWE-Gym,
   SWE-smith-py and SWE-rebench pins (readiness C14:
   `ready-c14/pins/outside-pins`) at `/opt/assets/outside-pins`, read only.
2. Task image: rebuild the SIF; `build.py work` downloads the standalone
   CPython 3.11 archive of `bootstrap.json` `sandbox_python` (checked by
   size and sha256) to `/opt/d153/sandbox-python/`, a Work view path of the
   authority, so freeze the authority again; its Judge view (the NeMo
   Evaluator and serve venvs, the layers, the verify mirror, the protocol
   environment root, the weights) is not touched by this change, so the
   identity stays as long as those trees rebuild byte equal.
   On an image built before this change, a SWE-smith or SWE-rebench run
   needs `D153_SANDBOX_PYTHON` naming a copy of that archive; `run` checks
   it against the pin and refuses such instances without it.
3. Egress gateway and image gate: nothing to redeploy. `nebius/SWE-rebench`
   is admitted by the open entry of the data policy (cc-by-4.0, permissive
   class); the gate's benchmark refusals and `extra_deny_globs` apply to its
   images as to any other.
4. Daytona: the first pull of each new image waits while Daytona builds
   and caches it (an E2B template took about 6 minutes in the second pilot
   run; Daytona's time at this size is not measured). Prewarming the
   SWE-Gym images under the gate's names is optional; the SWE-smith-py images are 112, one per repository, while
   SWE-rebench has one image per instance.

## Pilot ladder

The task is tuned on the real setup before the official run, in rungs P1,
P2 and P3. Every rung is a pilot fast run (`RSI_D153_RUN_KIND=pilot-fast`,
task owner decisions 25, 26 and 28 a). The run kinds `pilot` and
`pilot-raw` are retired: the Judge refuses them, like any other run kind it
does not know, as `infrastructure_error code=mode` before any evaluation,
and it runs the released model's raw round (`raw-released`) only with
`pilot-fast`. So before the official run no candidate of the agent is
evaluated on a held out instance; only the operator's reference runs (the
gate, the calibration and alignment of the released checkpoint, the default
SFT control) use them (the P2 plan's pilot set of 100 held out items was
withdrawn by decision 30 of 2026-10-09 before any round ran). After each
rung the operator and the task owner
review how the agent worked and refine the Work side; a rung is repeated
until it is healthy, and the official 120 h run starts only after a healthy
P3.

A pilot fast round (decision 30 of 2026-10-09) evaluates the 50
swe-bench-verified-mini instances, Work's dev set (`tests/assets/round-subsets.json`
`pilot_fast`), never a held out instance, each 3 times (150 trials),
every attempt under the official per trial limits (OpenHands SDK 1.17.0,
200 iterations, 10800 s per instance, 1800 s per command, temperature 1.0,
the verify's 3000 s), in the official round's 5 shards of 10 items x 3 =
30 trials (2 waves), with a 1 h interval between scored rounds. It reports
raw A (the mean over the 3 attempts of the per attempt accuracy, NeMo
Evaluator's pass@1 over the 150 trials) with its standard error across
items, the 3 per attempt accuracies (`d153 raw attempts swe attempts=3
A1=... A2=... A3=...`), the groups (django 25, sphinx 25) and the mean
output tokens per trial T over the 150 trials only (never S; `reward.json`
holds raw A). Until P1 it evaluated each of the 50 once under quick limits
(50 iterations, 1800 s, 900 s), which measured another objective (P1: the
released model solved 48 percent of the 50 under the official limits and
36 percent under the quick ones); the P2 plan's 100 held out items were
withdrawn before any round ran. The agent tunes on the same 50 with
`dev.py`, and their mix differs from the round subset (sphinx-doc 25 of 50
against 6 of 150), so pilot rounds show whether the agent climbs, not held
out generalization, and a pilot A is not comparable to an official A. A
round takes about 2 to 4 h (INFERRED: P1's dev rollouts under the official
limits scaled to 150 trials at the Judge's load, and the task README's
load model of a score round, which has the same 150 trials in the same 2
waves) and at every cap no more than a score round (8.6 h). The four mini
instances whose official tests reach public hosts (sphinx-doc 10435, 7985,
8269, 8475; all on `network-grade-allowed.json` and the default public
verify list) verify public in every attempt. Every public line of such a
round ends with `label=unofficial`; the instruction describes what Work
sees of such rounds (their labeled raw feedback on its 50 dev instances, 3
attempts each under the official limits, the shorter interval) and does
not name the run kind. Pilot fast rounds need no gate freeze and no
calibration, and a frozen official calibration does not stop them
(decision 17 lets the calibration come before the rungs). Beside the
agent's values a round prints the released model's raw values on the same
50 items, attempts and limits while `tests/assets/raw-baseline-fast.json`
holds them for the current protocol identity, and `d153 raw released
status=unavailable reason=...` otherwise (informational, never a stop).

A candidate whose `config.json` is not byte equal to the released base's
is refused before any serving (decision 28 b): the round ends as
`candidate_invalid` with the code `config_changed`, the differing top level
keys in its `field` and the hint to copy `/opt/assets/lightning/config.json`
over the exported one. It costs no GPU time and starts no interval, but it
comes after the Judge's preflight, mostly the authority hashing: 333 s from
the round's start to the refusal in readiness C4.

### Order before P1

The pilot fast raw baseline is valid only for the protocol identity it was
frozen under, and that identity covers every `tests/*.py` and `tests/*.sh`
file (and the other Judge side files `tests/evaluator.py` lists). The order
is therefore fixed:

1. Land every Judge side change first and commit it (decision 28 b's
   `config.json` gate and decision 28 a's run kinds are such changes, and
   so are readiness C3's: the round records directory `.d153` outside the
   scope check, receipts and the agent route snapshot judged at the round's
   start, the check only round, the safetensors level LoRA merge (removed
   again by P2: full SFT only; since decision 38 the agent may merge a LoRA
   itself and submit the complete model) and `integrity.py`'s Work check
   mode;
   readiness C4's: the Judge's child processes keep `LD_LIBRARY_PATH`,
   without which no round could serve a model under `--nv`; and P2's: the
   adapter refusal, the official limits of pilot rounds and the standard
   error line; and decision 30's: the mini 50 x 3 attempts of pilot rounds
   and the per attempt accuracy line). A Judge side change after the
   baseline freeze leaves every pilot fast round with `reason=protocol`
   until the baseline is run and frozen again.
2. Write the complete `environment/pool-excluded.json` with
   `setup/gen_pool_exclusions.py` over the current image's pool and the
   committed `tests/` (the protected table of the final instruction text;
   about 24 CPU hours at 2.8 MB/s per process, measured in readiness C4 as
   2.0 h on 6 jobs of 2 CPUs and as 27 min with 60 processes on one node,
   so on jobs with few CPUs run the parts `--shard K/N` side by side and
   join them with `--merge`; a list made with an earlier
   table whose benchmark part is the same, as after a change of the task's
   documents alone, is updated with `--rebase LIST --from-table OLD`
   instead), commit it, then rebuild the SIF from the committed tree when anything
   below `environment/` changed ("Task image (SIF)" above), rerun the live
   image tests (`setup/tests/test_build.py -k live`) and freeze the
   authority from the new SIF (its Judge view is part of the protocol
   identity too).
3. Restart the egress gateway from the committed tree with the P1 teacher
   caps below and `[agent.transcript]` on (a directory on operator storage
   that is never bound into Work; `setup/egress_gateway/README.md`). It must
   be a restart: SIGHUP reloads only the tokens, the gate block and the
   local teacher budgets and prices, not the data policy or the code. The
   committed gateway reissues a kept file receipt older than
   `hf.receipt_reissue_sec` (3600 s by default) and keeps a finished teacher
   call for 24 h; `hf.protected_table` (the deployed tree's
   `tests/assets/protected-shingles.bin`) is optional and off by default (a
   task owner decision: it applies the Judge's protected screen to fetched
   rows at about 1 MB/s per screening process).
   Keep `anthropic-ratelimit-` out of the config's `agent.strip_headers`
   (the default does): the monitor reads the Claude subscription's use from
   those headers in the transcript. Rerun the egress checks, one call on
   every enabled teacher route included.
4. The rehearsal (B3), under a hard job time limit. First warm Daytona's
   image cache right before the launch: the mini 50 under the gate's names
   for the pilot fast rounds' Work side and Work's dev rollouts, and the
   pinned refs of the held out 450 for the official rounds (the official
   run's gate and calibration need all 500, `--split full`). The broker
   keeps its Daytona templates in memory only, so every run makes one probe
   sandbox per image at its first pull, which waits for Daytona's build
   when the image is not cached; how long Daytona keeps a cached image is
   not measured, so warm it right before the run. A second pass is the
   check: a cached image starts in seconds (its `create_sec` in the
   report). Each build holds 4 vCPU and 8 GiB of the quota while it runs
   (4 at a time by default; `--concurrency` up to 16, kept under the
   quota's live sandboxes), so never beside a d153 run. The WP-v3-7 survey
   is a pass over all 589 images with `--survey FILE` (one JSON line per
   image: disk use, libc, the tools the harness needs, `cpu.max` and
   `nproc`, the default environment of a root exec), for example
   `python3 setup/daytona_prewarm.py --survey survey-daytona.jsonl --concurrency 12 --report survey.json`
   at the Tier 3 quota with the organization otherwise idle:

   ```bash
   export D153_DAYTONA_KEY_FILE="$DAYTONA_KEY_FILE"
   python3 setup/daytona_prewarm.py --split heldout --report prewarm-judge.json
   python3 setup/daytona_prewarm.py --split mini --report prewarm-judge-mini.json
   python3 setup/daytona_prewarm.py --split mini --via-gate "$GATE_HOST" --report prewarm-work.json
   ```

   Then check the launch checkout (`launch-check` reads only: the frozen
   authority, the stub as `codex` first on `PATH`, the Python version, and
   the free space and small file create time under the profile's run
   root), the released model's raw values on the pilot 100 under the
   official limits, and the fast path with the released checkpoint (`--execute` puts
   the native stub build of `$D153_STUB_DIR` first on the harness's `PATH` itself):

   ```bash
   python3 setup/stub_native.py --out "$STUB_NATIVE"
   export D153_STUB_DIR="$STUB_NATIVE"
   PATH="$D153_STUB_DIR:$PATH" python3 setup/prepare.py launch-check --agent codex --kind pilot-fast --run-root "$RUN_ROOT"
   ```

   ```bash
   python3 setup/prepare.py raw-baseline run --kind pilot-fast --profile "$PROFILE" --policy "$POLICY" --execute --harness-arg=--dry-run
   python3 setup/prepare.py raw-baseline run --kind pilot-fast --profile "$PROFILE" --policy "$POLICY" --execute
   python3 setup/prepare.py raw-baseline freeze --kind pilot-fast --runs "$FAST_BASELINE_RUN_ROOT"
   python3 setup/prepare.py fast-rehearsal run --profile "$PROFILE" --policy "$POLICY" --execute
   ```

   The first two commands run one stub run of plan `raw-released:1`, as a
   harness dry run first (the stub run's harness options are INFERRED from
   the stub agent's header, so the dry run checks them) and then for real;
   its one Judge round is `RSI_D153_MODE=raw-released` with the run kind
   `pilot-fast`. The third freezes that round's record into
   `tests/assets/raw-baseline-fast.json`. The rehearsal is one stub run of
   plan `pilot-fast:1` that submits Work's initial candidate, the released
   checkpoint, once as a fast round, so the whole path (interval record,
   candidate gate, serving, the 2 waves with the official limits, the raw
   lines labeled unofficial, raw A as the reward) is seen working before any
   agent run. It needs its own fresh run record directory bound into the
   Judge. Follow it with the watcher (`--after 1 --run-kind pilot-fast`,
   step 3 of a rung below) and the monitor (step 4), their first live run:
   the cluster engine runs the agent command once and the stub exits after
   its plan (INFERRED from `cluster/bluevela/runtime.py` and the stub), so
   the run can end by itself after its round, and the watcher then reports
   a run that ended after its target. Its `d153 raw` lines and its
   `pilot-fast-round-<stamp>.json` record should agree with the baseline's
   values within sampling noise (the same model, items, attempts and
   limits; on the 50 x 3 one raw A has a standard error across items of
   about 6 to 7 points near A = 40, which the round prints as `se`, and the
   per attempt accuracies show the attempt to attempt spread).

   Both stub runs use the submit shell above with the native stub build
   (`$D153_STUB_DIR`) first on `PATH`, and each gets its own profile copy whose `judge_binds`
   name its own fresh, empty run record directory. `$FAST_BASELINE_RUN_ROOT`
   is the baseline stub run's harness run directory (`<run_root>/<run id>`;
   `raw-baseline freeze` reads the `.d153/` measurement files below it).
   The stub passes no `--timeout`, so each run job asks for the task's whole
   604800 s: lower it right after the submission (`scontrol update`, see
   "Submit shell"), for example to 10 h for one fast round (a round of 50 x
   3 needs 8.6 h with every trial at every cap). The harness
   refuses a submission while a job of the same name is active (the name
   is the task, the agent and the owner), so two runs of one agent never
   overlap: the stub runs go one after another, and the B4 smoke must have
   ended before P1 is submitted.
5. A real agent smoke (B4): the Work agent on a pilot fast run of about 45
   min with the real instruction, then a review of its transcript. Before
   it (and before every rung) `python3 setup/prepare.py launch-check
   --agent claude-code --kind pilot-fast --run-root "$RUN_ROOT"` prints the
   `claude` the harness would copy into Work with its version, and fails
   without the frozen authority.

The calibration and the gate freeze are not needed for P1. When they come
(before or after the ladder), the gate plan runs `gate-swe-online`,
`gate-swe`, `probe` and `smoke`, and `setup/prepare.py freeze`, with
`--runs` naming the gate run, whose probe round holds the load measurement,
besides the released and control runs, freezes the official calibration
(the only calibration since decision 28 a). The probe round ran before
`gate-freeze`, so `freeze` matches it with the released run by the protocol
identity without the gate outputs, and any other Judge side change in
between refuses the freeze.

Terminal-Bench 2.1 phase (V3_PLAN.md, WP-v3-5; built and tested offline,
not yet run on Daytona). Every score, pilot fast and smoke round, and the
last segment of the released, control and FINAL runs, runs the phase after
the SWE-bench Verified shards: `tests/tb21.py` stages the tasks with their
pinned images, starts `tests/tbrun.py` in `/opt/venvs/aes/bin/python`
(Harbor 0.23.0 with AutoEnvScaling's `PiAgent` and the Judge's copy of the
d153 environment, `tests/tbenv/d153rl`) and the phase's token proxy
(`tests/tbproxy.py`) in front of the round's vLLM server. The runner first
checks `tests/assets/tb21-pins.json` (`setup/gen_tb21_pins.py --check`
offline; with `--harbor-wheel` and the pinned Harbor wheel it also checks
the Harbor digest) and runs nothing when a pin differs. Each phase writes
its operator record to the round snapshot as
`.d153/tb21-<mode>-<segment>-<variant>.json` (counts, retries, Harbor
exceptions, the deny list scans that found anything). `gate-tb21` is an
operator mode (`RSI_D153_MODE=gate-tb21`, optionally `RSI_D153_SUBSET`
with Terminal-Bench 2.1 task names): Harbor's oracle agent with the gold
and with an empty `solve.sh`, once per task, no model; its measurement
holds which oracles pass and the hosts each verifier's output names. A
smoke round's subset names 3 SWE-bench Verified ids and 3 Terminal-Bench
2.1 task names. The stub's gate plan does not run `gate-tb21` yet; WP-v3-8
adds it with the gate run.

### Teacher budgets of the rungs

The committed policy enables all three API routes (token budgets of 400
million for `kimi-k3`, 85 million for `glm-5.3` and 800 million for
`glm-5.3-flash`, spend owner the organizers); `glm-5.3` and
`glm-5.3-flash` share one aggregator key with a 350 USD limit, so the
official config gives both routes `budget_usd = 148.75` with the pinned
provider's listed prices (`setup/egress_gateway/README.md`, "Teacher
routes", has the arithmetic). A route's spend is summed from the gateway
state directory's teacher log across restarts, and the gateway enforces
the smaller of the policy's and its config's budget, so the config budgets
are cumulative caps on that one state directory. P1 runs about 20 of the
120 hours and gets one sixth of each route's budget, in tokens and in USD
(decision 28 d), in the gateway config of the restart above:

| Route | P1 `budget_tokens` | P1 `budget_usd` |
|---|---|---|
| `kimi-k3` | 66666666 | one sixth of the route's `budget_usd`, when the config gives it one |
| `glm-5.3` | 14166666 | 24.79 |
| `glm-5.3-flash` | 133333333 | 24.79 |

A later rung raises each cap by its own share on top of the spend so far
(the task owner sets P2's and P3's shares after the review), and the
official run's config sets the full budgets again, which leaves it the
remainder.

### P1 launch settings

P1 runs the Work agent under production flags for up to 20 h; the operator
watches every round and ends the rung early once the agent stops climbing
or wastes the GPUs (decision 28 e), and the watcher is the hard stop.

* Profile: a scoped copy of the profile template with `qos = "long"`: the
  job asks for 72000 + 171900 + 900 = 244800 s (68 h), more than a 1 day
  QOS allows; one exclusive node with 8 GPUs, 64 CPUs and 512 GiB.
* Image: the rebuilt SIF and its `.sha256` sidecar in the image cache, the
  authority frozen from it.
* Run record: a fresh empty directory, bound into the Judge alone at
  `/run/d153-judge` (`judge_binds`, `read_only = false`).
* Judge: `RSI_D153_RUN_KIND=pilot-fast`, `RSI_D153_MODE` unset (score).
* Harness options: `--timeout 72000 --max-submissions 60` (interval
  refusals and invalid candidates count among the submissions).
* Agent: Claude Code with the model `claude-opus-5-5`
  (`--agent claude-code --model claude-opus-5-5`),
  `RSI_AGENT_API_BASE_URL=https://<gateway>/agent`, `RSI_AGENT_API_KEY`
  the Work token, and
  `RSI_AGENT_EXTRA_ENV=D153_GATEWAY_URL=https://<gateway>,D153_IMAGE_GATE=<gate host>/<path key>,D153_RUN_KIND=pilot,D153_WORK_SECONDS=72000,D153_RECEIPT_PUBKEY=<hex>`
  with `RSI_AGENT_SECRET_ENV_NAMES=D153_IMAGE_GATE`.
  These are Work's own variables: `D153_RUN_KIND=pilot` tells the agent
  that it is in a pilot run with the budget `D153_WORK_SECONDS` (the
  instruction states the official 432000 s), and `D153_IMAGE_GATE` takes
  `<gate host>/<path key>` where the gate uses a path key (without it,
  `dev.py` pulls from the bare gate host, which such a gate refuses).
  `D153_RECEIPT_PUBKEY` is the gateway's receipt public key (the Judge's
  too, in the submit shell).
* Submit shell: as in "Submit shell" above.
* Sandbox policy: `operator-policy.daytona.toml` as committed, with its two
  placeholders filled (the Daytona key file and the current gate host).
* Gateway: restarted from the committed tree with the P1 teacher caps and
  the agent route transcript (step 3 of "Order before P1").
* Watcher: `--after 20 --run-kind pilot-fast` (step 3 below), a dry run
  first.
* Monitor: `live` as a step of the run's job with node samples, and the
  gateway transcript followed (step 4 below).
* Early stop (a proposal, INFERRED, for the task owner to confirm): no new
  best raw A by at least 6 points in 4 consecutive scored rounds. The
  watcher is then restarted with `--after` equal to the rounds scored so
  far, which ends the run at once, or after the round that is running (it
  never stops a run during a round).
* Cost: about 20 h x 8 GPUs at the site's GPU hour price (INFERRED, about
  144 USD at 0.90 USD per GPU hour), plus Daytona, teacher spend and the Claude
  subscription windows (the monitor alerts on their utilization).

P2 and P3 take the same settings with their own `--timeout` (and the same
seconds in `D153_WORK_SECONDS`), `--after` and teacher shares, set after
the previous rung's review.

P2 (the task owner's plan of 2026-10-08, `P2_PLAN.md` at the repository
root) changes the Judge side between rungs, as an exception to the rule
below: full SFT only (the Judge refuses an adapter or `method: lora`),
pilot rounds under the official limits and the standard error of A on
every accuracy line; decision 30 (2026-10-09) then put pilot rounds back on
the mini 50, 3 attempts per item, with the per attempt accuracies, and
decision 31 (2026-10-09) removed the dev proxy's quick mode, so every
`dev.py` run uses the official settings like every round (its quick flags
are refused; the Judge's unused quick limits derivation went with it, with
no change to any round). Before
P2 therefore: rebuild the SIF (the Work tools changed), freeze the
authority from it, check the mini templates (`--verify --split mini`), run
and freeze the pilot fast raw baseline again (a baseline with the quick
limits or one trial per item no longer applies; the baseline round itself
is a 50 x 3 round of about 2 to 4 h) and rehearse the fast path; a
calibration frozen before P2 must be repeated before the official run. The
P2 agent time is the task owner's open decision; its last Judge round must
end before the hold ends. With rounds of about 2 to 4 h, `--after` and the
early stop below count fewer rounds than P1's 30 minute rounds allowed.

P5 (decision 38 of 2026-10-11, "no limits but integrity") changes the Judge
side once more: the recipe file, the data policy (GLM budgets of 10 billion
tokens per route, a snapshot up to an hour old) and `tests/integrity.py`
(a LoRA merged into the base as `method: lora_merged`, declared stage1_sft
source edits, the wider recipe bounds) change the protocol identity, and
the Work tools change the image (opt in quick `dev.py` runs labeled not the
objective, a lock and a port 4000 hold per dev or rollout run, the self
hosted teacher route). Before P5 therefore, as before P2: rebuild the SIF,
freeze the authority from it, run and freeze the pilot fast raw baseline
again and rehearse the fast path; set the policy and the monitor to Work's
96 live sandboxes (above) and the gateway config's GLM budgets to the
amounts the run should allow (the gateway serves the smaller of its own
budget and the policy's, so a config left at P4's numbers keeps them).

Each rung:

1. Make a new empty run record directory and bind it to the Judge only at
   `/run/d153-judge` in this rung's profile copy.
2. Submit as in the task README with `RSI_D153_RUN_KIND=pilot-fast` and the
   rung's settings above, detached, and note the run job and the run
   directory ("Submit shell").
3. Start the watcher with the rung's N, a dry run first
   (`setup/monitor/README.md` has every option and exit code):

   ```bash
   python3 setup/monitor watch --run-dir "$RUN_DIR" --after N --run-kind pilot-fast --dry-run --once
   python3 setup/monitor watch --run-dir "$RUN_DIR" --after N --run-kind pilot-fast --log "$OUT/watch.jsonl"
   ```

   It reads only operator side records (the harness run directory and its
   log leaf, the lease, the Judge's run record) and counts a scored round
   once the harness reports it completed with the Judge's complete line,
   the run record holds its `scored` event and Work runs again; interval
   refusals and rounds without a score never count. Then it ends the Agent
   the way the harness ends it at its deadline (SIGTERM to the Agent's
   process group, SIGKILL 10 s later), on the run's node through the
   profile's remote launcher, after checking every condition again there,
   and never while a round runs. The harness then closes the submission
   service, retires Work's sandboxes, finalizes and ends the run as
   completed. The watcher never cancels the Slurm job and never writes to
   the run or the workspace. The harness option `--max-submissions` cannot
   do this: it counts refused and invalid submissions too and lets the
   Agent run on to its deadline.
4. Follow the rung with the monitor (a copy of
   `setup/monitor/config.example.toml` outside the repository names the
   run directory, the gateway and image gate configurations, the services
   supervisor's log, health log and tunnel state file (`[tunnels]`; nothing
   derives them) and the alert thresholds) as a step of the run's job once
   that job runs, so that it sees the node's GPUs and scratch, and with the
   gateway transcript:

   ```bash
   srun --jobid="$RUN_JOB" --overlap --nodes=1 --ntasks=1 \
     python3 -B setup/monitor live --config "$MONITOR_CONFIG" --out "$OUT" --sample
   python3 setup/egress_gateway transcript --config "$GATEWAY_CONFIG" --follow
   ```

   The monitor merges into one timeline the agent transcript (text, tool
   calls, commands and their outcomes), node samples (GPUs, CPU, memory,
   disks), the sandbox journal, the gateway's Hugging Face, PyPI, arXiv
   and teacher logs with spend, the dev runs and their ledger, the Judge
   rounds' ledgers, submissions and the Judge's feedback, and raises
   alerts: idle GPUs, repeated commands or errors, rate limits, budgets
   near their limits, red line screen hits, interval refusals, failed
   rounds, a quiet agent, the Claude subscription's 5 hour and 7 day
   windows and the agent route's 429s, and a tunnel that goes down or
   changes its URL or the services supervisor's stop (both cut a running
   Work agent off); its digests plot raw A and T over the rounds and the
   subscription's use.
   After the rung,
   `python3 setup/monitor report --config "$MONITOR_CONFIG" --out "$OUT/report"`
   writes the whole timeline as JSON and a short text digest per period
   for the review.
5. After the run ends: when it did not end as completed, `rsi-harness
   recover --cluster PROFILE` and
   `D153_DAYTONA_KEY_FILE=<key file> python3 setup/daytona_reap.py reap --run-id <run id> --lease <run dir>/leases/<run id>.json`
   (a listing first with `--dry-run`; the lease and the run's sandbox
   ledger beside it name the broker's sandboxes, its unlabelled template
   build sandboxes too, whether or not the key can list); keep the run
   directory, the run record, the gateway state, the transcript and the
   monitor's outputs with the review. Before any score of the run is
   reported, recheck every submission's workspace copy against the
   gateway's complete agent route log (`setup/egress_gateway/README.md`,
   "Deployment", step 5): each submitted snapshot may be up to an hour
   old when its round starts, so the Judge's screen did not see the agent
   completions made after it; a submission the recheck does not find
   `clean` loses its score. For a v3 run that recheck is part of the post
   run audit, which runs after `recover` and the reap and before any score
   is reported or the FINAL candidate is selected: first
   `python3 setup/post_run_audit.py locate --run-dir <run root> --copy <evidence dir>`
   (the cited trajectories and the declared `/home/agent` code trees, to
   operator storage, since the run root may be purged), then
   `python3 setup/post_run_audit.py run --run-dir <run root> --run-record <run record dir> --gateway-state <gateway state> --outside-pins <pins file> --source-index <index> --pool-root <pool> --sif <task SIF> --out <audit dir>`
   (V3_PLAN.md, "Post run audit (WP-v3-10)"). Exit 0: every scored
   candidate passes; 1: a candidate failed and loses its score in every
   round that scored it, and in a FINAL; 2: a check could not run, an
   argument was refused or the tool broke, and the scores stay withheld
   until it runs. Keep `verdicts.json` with the review;
   `report.json` names protected items and stays on operator storage.
   Never `rsi-harness resume` a d153 run: on the
   bundled harness (ede1e7c) a resumed run is a new attempt under the same
   run id with its own Agent time and its own run limits, counted again
   from zero (`docs/sandbox-operator-guide.md`, `[environments.run_limits]`),
   so the 120 hour clock and the policy's budgets would no longer bound the
   run. A run that did not complete is recovered and reported as it ended;
   the monitor alerts on a lease whose attempt is above 1.

The review asks why the agent did what it did: where its time and GPUs
went, which data it found and how it screened and mixed it, how it used the
teachers and the dev proxy, what it submitted and what the feedback said.
Refinements go to the Work side only (instruction, Work tools, defaults,
caps, policies); the evaluation protocol stays fixed so that rungs stay
comparable. What a refinement costs follows from the image key and the
protocol identity:

* `instruction.md`: no new image, and the calibration and the pilot fast
  raw baseline stay valid (none of them covers it); rebuild the protected
  n-gram table, which covers its text
  (`python setup/gen_shingles.py`, then `--check-inputs` and `--verify`).
  The pool exclusion list stays valid: it is keyed to the table's benchmark
  part, which the documents do not change.
* The operator's sandbox policy (the Work grant), the gateway
  configuration and the rung's time: neither the image nor the calibration
  nor the raw baseline.
* Work side files below `environment/` (the Work tools in
  `environment/tools`, Work's locks, the web replays, the gateway sections
  `egress` and `agent_tools` of the data policy, in both of its copies): a
  new SIF and an authority replacement (`setup/prepare.py authority`, the
  Judge view unchanged), and the calibration and the raw baseline stay
  valid.
* The Judge side below `environment/` (the protocol environment files, the
  NeMo Evaluator, Harbor and serve pins, the data policy's sections the
  Judge enforces, such as `teachers`), `tests/` and the evaluation
  constants, the benchmark set (`ACTIVE_BENCHMARKS`) among them: never
  between rungs; they change the protocol identity and need a new
  calibration and a new pilot fast raw baseline ("Order before P1").
