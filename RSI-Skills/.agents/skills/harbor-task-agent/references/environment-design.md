# Environment design

Environment defines the clean Base image and the persistent Work state. Each Judge starts from the same clean image under the Verifier reference's "Actual isolation model"; task-owned tests are injected only there and never belong here.

## Required output contract

Freeze these values before Verifier design:

```text
WORKDIR: existing absolute POSIX path; /workspace is the default convention
starting source: official URL + exact 40-character SHA
starting assets: exact paths, immutable official revisions where supported, and visibility
candidate-owned paths: absolute paths
Work candidate-production command and complete output artifact
prohibited paths/state: absolute paths or named components
Verifier entry interface: command/module/artifact to evaluate
Work resources: GPUs, CPUs, memory, storage estimate, shm_size
build budget: build_timeout_sec
common/Judge env: [environment.env] plus [verifier.env] overrides
effective phase users: root Work/Agent default; explicit override only when required
Agent network: public, no-network, or exact allowlist
Verifier network: no-network by default, or the narrowest approved evaluation policy
runtime provider route: explicit API base/proxy requirement when non-public
```

## Candidate compute placement

Work normally performs every candidate-producing training, fine-tuning,
search, distillation, or optimization run. Its output must be a complete,
closed candidate artifact inside WORKDIR.
Judge reloads that artifact and performs correctness checks plus the fixed
evaluation. Lightweight deterministic loading or conversion for evaluation is
not candidate production; fitting or updating candidate parameters from
training data is.

A config-only candidate that causes Judge to run the full experiment on every
submission is exceptional. Do not choose it merely because configuration is
easier to validate, the matched baseline checkpoint is absent, seeds are fixed,
or Judge feels more trustworthy than root Work. It requires contributor
confirmation of the irreducible scientific or trust need, full per-submission
runtime and resources, reduced submission/iteration budget, and the resulting
execution-validation cost. Without that confirmation, design Work to
materialize the candidate artifact and Judge to evaluate it.

Use a split-WORKDIR path such as `/workspace` by default, but follow repository or image evidence when the real code directory is `/testbed`, `/repo`, `/app`, or another absolute path. RSI-Harness gives no special meaning to `/workspace`. A WORKDIR other than `/` must already exist in the clean image; RSI-Harness places it in an Engine-owned volume, keeps it across rounds, and mounts it read-only in Judge. The WORKDIR must not overlap `/tests`, `/logs/verifier`, `/logs/agent`, or `/run/rsi-harness/staging`.

Use a WORKDIR directory. `/` is allowed only with `clean_image = false` (see the Verifier reference's "Actual isolation model"); README then also records the snapshot time and Docker storage cost.

## Phase identity and authority

RSI-Harness's standard Work/Agent identity is root. Preserve that default unless
the approved workflow or source environment requires another identity; do not
add `[agent].user` merely as generic anti-cheat hardening. Set a phase user only
as a deliberate runtime choice. When overridden, the image must contain the
selected identity, its HOME and every parent of WORKDIR must exist, and it must
be able to write the candidate surface and run Solution.

Keep reference manifests, fixed configs, baseline selectors, scorer
constants, and validation policy where the Verifier reference's "Actual
isolation model" trusts them.

## Source state

A common build pattern is:

1. clone the official repository during image build;
2. checkout and verify the exact 40-character SHA;
3. initialize submodules/LFS at pinned revisions when required;
4. remove remote history that could reveal later answers;
5. optionally initialize a fresh local Git repository at the approved starting state so scope checks and Agent diffs remain useful.

Do not rely on a default branch, shallow `HEAD`, mutable release URL, or unverified archive. Do not copy the contributor's current working tree unless that local state is an explicitly confirmed starting artifact.

### Post-build starting-state closure

The clean starting state is the complete WORKDIR filesystem after every build
step that can mutate it, not merely the checked-out source revision. Finish
editable installs, package builds, generated configuration, import probes, and
other WORKDIR-writing initialization before closing the baseline. If a later
build step can write there, close the baseline again afterward.

When Verifier uses Git to detect candidate changes, do not assume a fresh
commit represents ignored or untracked files. After the final WORKDIR mutation,
enumerate tracked changes, staged changes, ordinary untracked files, and ignored
untracked files using the same semantics as the Verifier. Remove or relocate
incidental products such as `*.egg-info`, `__pycache__`, caches, build output,
and logs; alternatively, deliberately represent accepted post-build paths in
the baseline. A path/type inventory or content manifest is optional when the
task's threat model needs it, not a universal checksum requirement.

Keep the accepted starting-state representation separate from the candidate
allowlist. The former says what exists before research; the latter says what
the Agent may change. The unmodified post-build workspace must pass every
pre-scoring scope and integrity gate.

Everything under `environment/` enters the Work build context and may be visible to the Agent in image layers. Never place the task-owned `tests/` tree, hidden cases/seeds, expected outputs, answer patches, optimal checkpoints, hidden baseline comparators, `solution/`, or credentials there.

## Dependencies and assets

- Use a real, available base image. A stable tag is sufficient; do not require an image digest.
- Pin external Python packages exactly. Requirements files, local paths, and VCS URLs with immutable revisions are valid exceptions to inline `==` syntax. Verify each source is actually installable for the selected interpreter and platform; use an immutable official VCS revision when the required registry release does not exist rather than inventing a version.
- Pin external source repositories and submodules by immutable revision.
- Pin public datasets/checkpoints by immutable official revision where supported. Record material license and provenance without requiring file-checksum inventories.
- Prefer distribution package names without version pins unless the selected
  image and repository evidence support a compatible pin. Run apt update in
  the install layer, use `--no-install-recommends`, and remove
  `/var/lib/apt/lists/*` in that layer.
- Bake all Verifier tooling into the image outside WORKDIR. `tests/test.sh` must not install it later.
- Prefer task-bounded parallelism; review uses of host-derived `nproc` against
  the declared CPU and memory limits.

Create large immutable asset trees with their intended ownership and modes.
Avoid a later recursive `chown -R` or `chmod -R` over `/opt`, `/data`, model
caches, or comparable large roots: it can duplicate large layers and silently
change the Agent-visible authority boundary. Prefer ownership at copy/download
time or a read-only fail-closed permission scan that does not rewrite contents.

If a public asset is too large for `tests/`, it may be baked into Environment only when it is intentionally visible to Work and contains no hidden evaluation information. Task-owned `tests/` injection is limited to 100,000 entries and 1 GiB of regular-file bytes.

## Optional candidate self-check

When the deliverable is a nontrivial artifact such as a checkpoint, dataset,
manifest, or multi-file configuration, and meaningful validation can be done
without hidden evaluation inputs, prefer a lightweight read-only command such
as `/usr/local/bin/validate-candidate --json`. Bake it and its public
dependencies into Environment so Work can run it before `rsi-submit`.

This command is optional and advisory. Do not add a dummy self-check to a
simple source-only task, and do not move hidden tests, answers, Judge decisions,
network access, GPU work, dependency installation, or expensive evaluation
into it. It must inspect only candidate-owned artifacts and public fixed
configuration, must not mutate the workspace, and must never write a Harbor
reward.

Judge must independently rerun the authoritative checks from its task-owned
`/tests` implementation and must not trust a prior self-check result or import
candidate-visible validation code as its authority. Document the public
self-check's actual limited scope truthfully. It may cover only a useful subset
and does not need to share Judge fixtures, diagnostics, schema, or
implementation. This Agent-invoked self-check is separate from stateful
post-handoff execution validation.

Author a real `environment/Dockerfile` by default so the task directory contains its build recipe. A Dockerfile is optional only when the contributor explicitly supplies or approves the exact `[environment].docker_image` or Compose `image`. For that exception, confirm the image is accessible and review its effective WORKDIR, source/assets, dependencies, user, license, provenance, and empty Docker `Config.Volumes`. RSI-Harness rejects an image that declares any volume because its contents fall outside WORKDIR volume ownership. Checking image metadata is an image-preflight execution check, not something the static validator can prove. Never invent an image reference or add an empty Dockerfile merely to make compilation pass.

## RSI-Harness shape

Use Harbor schema 1.4, Linux, one continuous task, one `main` service, and one shared Environment. For child containers, see [sandbox-design.md](sandbox-design.md). Do not author:

- sidecars or multiple services;
- task-authored volumes, host binds, or Docker `VOLUME`;
- privileged mode, capabilities, arbitrary devices, host networking, IPC/PID sharing, or extra hosts;
- multi-step tasks or reward strategies;
- MCP servers, Harbor skill directories, healthchecks, TPU, artifacts, or collect hooks;
- a separate Verifier environment/image;
- deprecated `allow_internet`.

Use `environment/docker-compose.yaml` only when a supported field such as `shm_size` must be explicit. Do not use the `.yml` spelling; RSI-Harness does not discover it. Its root contains only `services`, with exactly one service named `main`; build context is exactly `.`. Never use Compose volumes. Keep `[environment].workdir` and Compose `working_dir` identical if both exist.

Declare an explicit non-negative Work GPU count in `[environment].gpus` and,
when Judge needs GPUs, `[metadata.rsi_harness.verifier].gpus` (default `0`).
Zero means that phase uses CPU only; both zero is a supported CPU-only task. For CPU-only Work,
omit `gpu_types` and Compose GPU reservations. When GPU Work requires one GPU
model, declare that single value in `[environment].gpu_types`; otherwise let
the caller's pool select devices. GPU phases may receive disjoint GPUs or
time-share the caller's pool through release-all mode.

Size formal Judge evaluation independently from Work training: derive its
evaluation batch and memory under the declared Judge CPU or GPU resources,
including per-device memory when using GPUs, and do not blindly inherit a
training batch. An evaluation-only batch is an
implementation choice only when it leaves the confirmed metric unchanged.

`cpus` and `memory_mb` are enforced Docker limits. `storage_mb` is recorded for planning but is not currently an enforced disk quota. State that limitation in the task README and budget host storage for image layers, Work data, checkpoints, and, with `clean_image = false`, Judge snapshots.

Default Docker shared memory is only 1 GiB. Add supported Compose `shm_size` when NCCL, multiprocessing DataLoaders, or the repository workload needs more.

CPU, memory, storage, shared memory, build timeout, Compose user, and common service environment describe the shared `main` service used by both Work and Judge. Work and Judge GPU counts, phase users, network policies, and timeouts are separate. Put shared variables in `[environment.env]`; put only Judge-specific overrides in `[verifier.env]`. `[agent].env` and `[verifier.environment]` are not supported interfaces.

## Judge reload

Judge reloads the candidate under the Verifier reference's "Actual isolation model". Confirm before Verifier design that candidate loading and evaluation do not attempt to compile extensions, populate caches, update checkpoints, create databases, or write scratch there. Redirect unavoidable disposable library/runtime scratch outside the WORKDIR; never use it as a feedback, result, cross-round state, or hidden-data channel. If evaluation genuinely needs to mutate the candidate tree, copy it to Judge scratch or redesign the interface.

## Network boundary

Never use deprecated `allow_internet`.

- `public`: only when the confirmed research requires general web/external access and its data/leakage boundary is documented.
- `allowlist`: use the narrowest supported hostname/IP patterns needed for
  research and the configured Agent provider/proxy. Exact hosts are preferred;
  RSI-Harness also supports leading-wildcard host patterns when a service's
  required subdomains cannot be enumerated.
- `no-network`: default for offline research; an Agent without a registered default endpoint needs `RSI_AGENT_API_BASE_URL` or an HTTP/HTTPS proxy so model-provider access can be resolved and pinned.

Verifier defaults to `no-network`. When the approved fixed evaluation itself
requires an external service, use `allowlist` with the exact evaluation hosts
and declare required runtime-secret templates under `[verifier.env]`. Use
`public` only when the approved boundary genuinely requires general egress and
cannot be represented by exact hosts. An explicit approved Verifier policy is
part of the task contract, not a packaging blocker.

Build-time downloads do not imply Agent- or Verifier-runtime network
permission. Bake dependencies, tools, and redistributable public assets into
the image with immutable provenance. When the approved fixed evaluation names
an immutable gated asset whose terms prohibit publication and explicitly
authorizes Judge retrieval, follow the Verifier reference's narrow runtime
retrieval contract instead of putting credentials or protected bytes in the
image.

Do not place provider credentials in `task.toml`, Compose, Dockerfile, README, or assets. RSI-Harness supplies them at run time.

## Environment review before handoff

Confirm:

- image creation produces the exact approved starting state;
- all WORKDIR-mutating build operations precede starting-state closure, and the
  pristine post-build state passes the Verifier's scope/integrity gate,
  including its treatment of ignored and untracked files;
- the effective WORKDIR exists and contains only public starting artifacts;
- the Agent can run the public proxy/development commands without changing task definition;
- any optional candidate self-check is read-only, public-only, documented by an exact absolute command, and independently rechecked by Judge;
- candidate-owned paths, and every dependency the candidate adds, are inside WORKDIR;
- candidate-producing compute runs in Work by default, with any Judge-side
  exception explicitly confirmed together with its cost and iteration impact;
- the candidate is fully materialized on disk before submission and Judge reloads it without Work process state;
- Judge reload and evaluation work with the WORKDIR mounted read-only;
- Verifier dependencies are present before runtime;
- exact dependencies are available for the selected interpreter and platform;
- formal Judge evaluation fits its declared topology and evaluation batch;
- a contributor-supplied prebuilt image, when used, is real, accessible, and declares no Docker volumes;
- common resources/env and Judge-only overrides match the confirmed execution plan;
- the standard root phase behavior or any deliberate user override matches the
  task; an overridden identity can access HOME, WORKDIR, Solution, public
  assets, and every launcher it runs;
- evaluator authority lives under `/tests` or in the image outside WORKDIR;
- network and provider routing are operationally possible;
- no hidden or solution material enters the build context or image history.

Then freeze the interface and proceed to Verifier design.
