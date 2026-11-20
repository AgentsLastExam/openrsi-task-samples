# M1 rig (WP17)

The M1 rig runs on the target platform: a CPU only Slurm job on the cluster
plus E2B sandboxes. Nothing in it runs containers on a laptop. It provides

* the real RSI-Harness sandbox broker (the bundled commit of `pins.json`;
  the rig ran on `6ff60ae`) with its E2B env runtime and
  sandbox server, wired as the cluster Engine wires them (`broker.py`), so
  that clients use only the public sandbox client API (`rsi_sandbox_client`);
* a scripted OpenAI compatible stub of the vLLM 0.26.0 server with the
  `nemotron_v3` reasoning parser and the `qwen3_coder` tool parser
  (`stub_model.py`), checked byte for byte against vLLM's own parser and
  protocol code (`vllm_fidelity.py`, report in `fixtures/vllm-fidelity.json`);
* recorded request sequences of OpenHands SDK 1.17.0 and Terminus 2 as NeMo
  Evaluator `230c8411` runs them, for the WP1 chain test (`fixtures/`);
* scenarios A to C of DESIGN_v3 12.1 (`scenarios.py`), each trial run
  through the production shard path by `trial.py`: the shard environment of
  DESIGN_v3 2.5, `register.install(pins_path)` (I5), `configgen.make_config`
  (I7) and NeMo Evaluator's own CLI in process, so hook H1 builds the d153
  backend `RsiSandboxManager(concurrency, BackendConfig)` (I1) with the WP4
  layers, the WP5 mirror and the WP3 relay; the stub scripts of the
  scenarios are in `scenario_scripts.py` and the T3 comparison with the
  recorded direct run in `t3.py`;
* an Apptainer helper that builds SIFs from digest pinned images and runs
  commands in them without network (`apptainer_sif.py`).

Timings measured against the stub are never model timings, and its `usage`
numbers are estimates.

Version 3 (decision 2 of `V3_PLAN.md`) runs every sandbox on Daytona, and
this rig stays on E2B: its broker uses the harness's E2B env runtime (the
`e2b` extra, which the bundled `ede1e7c` still ships), its policy
(`rig_policy.py`) is E2B's with `max_sandbox_hours`, and its trial checks
know E2B's platform addresses. It is not ported. Its measurements (exec
output per capture, uploads per trial) are E2B era records; the v3 caps
and the byte and operation limits that waited on M2 are measured on
Daytona by the gate rounds of WP-v3-7 (`gate-swe` and `gate-tb21`, which
run the production Judge path on the Daytona grant) instead. The opt in
packaging test syncs both the `daytona` and the `e2b` extras.

## Site values

Copy `site.env.example` to a file outside the repository, fill it in and
point `D153_M1_SITE` at it. `sync.py` copies it next to the rig on the
cluster only. The repository never holds account, partition, host or key
path values.

## Flow

1. Laptop: `python3 setup/m1/sync.py` copies the rig, the harness tree at
   its pinned commit, the Gym recipe layout and the OpenHands pins.
2. Login node: `python3 bootstrap.py` installs uv, the harness venv (`uv sync
   --frozen --extra e2b`), the NeMo Evaluator venv (Harbor 0.3.0 wheel,
   dependencies resolved at the cutoff), the uv 0.7.13 installer and archive
   for the L_task stand in, and the verify mirror stand in.
3. Login node: `python3 rigdata.py prepare` links the layer artifacts and
   the mirror files (site values `D153_M1_LAYERS_SRC`, `D153_M1_MIRROR_SRC`)
   beside the branch's committed `layers.json` and `verify-mirror.lock`,
   after checking every layer artifact by size and sha256. Then
   `python3 submit.py --test-only -- --steps ...`, and without
   `--test-only`. The job (`job.py`) starts the broker, runs the steps with
   the endpoint environment, stops the broker and keeps its cleanup proof
   (`cleanup.json`: the run's sandboxes listed by metadata after close).
4. Steps: `smoke` (public client API checks and the known 6ff60ae limits B1
   and B2), `b3` (its own broker with tiny request slots), `verify` (gold and
   empty, online then offline, through NeMo Evaluator's own verify),
   `record-tb`, `record-oh`, `scenario-a`, `scenario-b`, `scenario-c`, `sif`.
5. Laptop: `fixtures_build.py` turns the recordings into `fixtures/` with
   `SHA256SUMS` and refuses inputs that contain the site strings it is given.

## Full path trials

`trial.py` runs one trial as a shard process would and records, without
changing anything it passes on: every exec of the d153 sandboxes, every
exchange the relay's Judge side posts to the shard proxy, the proxy's
arguments, the backend's records, the ledger log and the stub's upstream
recording. What a trial adds is listed in its report (`rig_differences`):
the stub model, the one task registry listing, and the test only steps of
its kind (the T4 census sampler and audit hook and the T7 lookups in
`a-main`, the agent timeout cap of `a-t6`, the stream probe of `b`, the
fault injection of `c`).

## Stand ins of the recording drivers

* `rig_nel_sandbox.py`: a NeMo Evaluator sandbox manager over the public
  client, used by the recordings (`record-oh`, `record-tb`) and the
  `verify` step. `D153_M1_BACKEND=d153nel.backend:RsiSandboxManager`
  constructs the d153 backend instead, as I1 defines it; `record-oh` then
  stops, because its recording stack needs a public agent sandbox, which
  the d153 backend refuses by design. `D153_M1_HOOKS` is called as I5
  defines it, with the pins file.
* With the rig driver only: L_task as the uv 0.7.13 installer replayed
  from `file://`, a loopback PEP 503 index of the parser closure, and
  `rig_ghraw.py` (the verifier's GitHub raw fetches recorded with swebench's
  own code and replayed through a loopback CONNECT proxy). The full path
  trials and the d153 backend use the WP4 layers and the WP5 mirror
  instead.
