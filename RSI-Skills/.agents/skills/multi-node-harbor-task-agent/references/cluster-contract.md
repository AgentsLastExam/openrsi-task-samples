# Portable RSI-Harness cluster contract

The task declares logical phase requirements. RSI-Harness and the selected
cluster profile derive physical nodes and own every scheduler/container
detail. This separation is the compatibility contract.

## Task-owned fields

Use Harbor schema `1.4` and package name `rsi/<directory-name>`.

| Requirement | Task field |
| --- | --- |
| Work GPUs | `[environment].gpus` |
| Judge GPUs | `[metadata.rsi_harness.verifier].gpus` |
| Per-node CPU slots | `[environment].cpus` |
| Per-node memory MiB | `[environment].memory_mb` |
| Shared workspace planning MiB | `[environment].storage_mb` |
| Image build budget | `[environment].build_timeout_sec` |
| Whole Work/Agent budget | `[agent].timeout_sec` |
| One complete Judge budget | `[verifier].timeout_sec` |
| Phase-visible external assets | `[[metadata.rsi_harness.assets]]` |

Each asset has a logical absolute container `path`, `phase = "work"` or
`"judge"`, `kind = "file"` or `"directory"`, and a positive readiness
predicate (`min_bytes` or `min_entries`). Site source paths and binds belong to
the profile.

Do not request managed sandboxes (`[metadata.rsi_harness.sandbox]`) for now; a
task that needs child containers is a local Docker task.

## Profile-derived arithmetic

Let `P` be the selected profile's `gpus_per_node`, `W` Work GPUs, and `J`
Judge GPUs.

- If `max(W, J) <= P` and the task does not require disjoint phase nodes,
  Harness uses its single-node branch. `W = 0` (CPU Work) is supported there
  on Slurm, Kubernetes, PBS and PJM, subject to the selected queue/profile's
  resource limits; LSF requires Work GPUs.
- Otherwise the task is multi-node, supported on LSF and Slurm only.
  Kubernetes uses one Pod; PBS and PJM support one node per job. Every nonzero
  multi-node phase must consume whole nodes: `W mod P = 0` and `J mod P = 0`.
- Multi-node Work nodes are `W / P`; Judge nodes are `J / P`; the top-level
  allocation contains their sum and freezes disjoint ordered pools.
- CPU and memory declarations are per node in the multi-node branch. Storage is
  shared-workspace planning capacity, not a per-node filesystem quota.
- Run walltime is the Agent timeout plus one Judge timeout plus the profile
  margin. The profile owns the cluster representation.

Never put `P`, node counts, node names, GPU indices, partition, account, QoS, exclusivity,
or placement into task runtime code. A different site profile may resolve the
same task differently while preserving its logical phase totals.

## Task portability denylist

A generated task contains no task-owned `cluster/` directory or cluster
control file. Runtime entry points do not use:

- cluster commands or variables (`sbatch`, `squeue`, `sacct`, `scancel`,
  `scontrol`, `srun`, `SLURM_*`), and LSF commands/variables (`bsub`, `bjobs`, `bkill`, `blaunch`, `LSB_*`);
- host discovery, remote shells, literal cluster hostnames/IPs, or GPU selector
  arithmetic;
- Apptainer/SIF commands or host bind paths;
- partition/account/QoS/exclusive/priority policy; or
- site-owned `/u/...`, `/proj/...`, cache, image, log, authority, or data source
  paths.

The README may show `--cluster "$RSI_CLUSTER_PROFILE"` and explain that a site profile is an
external prerequisite. It must not reproduce profile contents.

## Required Harness evidence

Static acceptance requires:

1. the generic Harbor task validator is clean;
2. the project-local Harness compiler accepts the task;
3. when a target profile is supplied, it resolves an exact resource plan;
   otherwise site planning remains explicitly pending for validation;
4. multi-node requests use whole-node arithmetic while representative
   single-node fixtures still use the legacy branch; and
5. every logical external asset referenced by Work or Judge has a matching
   phase-scoped readiness declaration and profile bind at live preflight.

These checks do not prove live node health, workspace seeding, SIF visibility,
distributed training, checkpoint integrity, submission, Judge, or reward.

## Cluster selection

LSF uses `adapter = "bluevela"`, `scheduler.kind = "lsf"`; Slurm,
Kubernetes, PBS and PJM use their scheduler name for both fields. The profile
owns scheduling policy, binds, paths, GPU density and binaries.
Packaged profiles are examples, not proof of usable site configuration.

The builder only compiles and plans. Cluster validation resolves the actual
profile and runtime prerequisites. Do not hard-code BlueVela's `normal` or
`priority` queue into a generic LSF task, or assume similarly named Slurm
partitions exist. LSF `-x` means exclusive placement; Slurm `-x` excludes hosts.
Harness owns these translations and all scheduler subprocesses.

An authorized fallback keeps exact task resource totals, changes only approved
scheduling fields in a run-private profile, and records the default job's
allocation failure and termination before resubmitting. A successful complete
fallback need not be repeated under the default policy.
