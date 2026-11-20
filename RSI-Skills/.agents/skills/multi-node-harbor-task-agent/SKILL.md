---
name: multi-node-harbor-task-agent
description: Build and statically review a portable RSI-Harness Harbor task from an approved proposal for a supported cluster backend; hand cluster validation and Agent execution to separate skills.
---

# Multi-Node Harbor Task Builder

Build one absent schema-1.4 task from an approved proposal, using the portable
Work/Judge architecture of `bluevela-multi-node-harbor-task-agent`. This stage
ends at `STATIC_READY`. It does not build images, allocate nodes, validate a
baseline or launch a research Agent. The Discussion rubric admits only lanes of
at most 8 GPUs on one node; a multi-node-lane proposal is approved outside it.

## Workflow

1. Read [repository research](references/repository-research.md). Resolve the
   approved science, immutable source/data/baseline, candidate scope, evaluation,
   finite reward and evidence-backed resources. Inspect the selected local
   Harness compiler and shared Work/Judge planner; keep Harness read-only.
2. Read the [cluster contract](references/cluster-contract.md). Declare logical
   Work/Judge GPU totals, per-node CPU/memory, storage, timeouts and phase-visible
   assets. The external profile selects LSF, Slurm, Kubernetes, PBS or PJM
   and owns all placement, paths and scheduling policy. Kubernetes, PBS and
   PJM currently support one node; multi-node tasks use LSF or Slurm.
3. Read [environment design](references/environment-design.md) and
   [verifier design](references/verifier-design.md). Freeze a clean post-build
   starting state, portable candidate/checkpoint handoff and independent Judge
   authority. Preserve the approved network and baseline semantics.
4. Bind these decisions to the approved proposal, resolving material missing
   information without inventing science. Generate one absent destination using
   the [task template](references/task-template.md). Never overwrite user work.
5. Complete [static validation](references/generation-validation.md) and
   [bounded review](references/independent-review.md). Close known findings and
   preserve the final compiler/resource-plan evidence.
6. Return the [handoff](references/execution-validation.md): task path and
   fingerprint, Harness/profile identities, review, declared resources, approved
   envelope and pending live facts. For build-only requests, stop here.

If validation was already requested, continue with
`cluster-harbor-task-validator` under the existing authority. Only an
explicitly requested experiment continues afterward to `cluster-rsi-task-runner`.
Each downstream skill also accepts an existing task without generation.

## Ownership

Task code uses framework-native launchers and ordinary `rsi-submit`. No task-owned
`cluster/`, scheduler command, host discovery, site path, physical node count or
Apptainer control plane belongs in the task. Site migration changes the external
profile, not scientific code. Never shrink GPU totals to bypass queue pressure.

Generation does not establish `EXECUTION READY`. Validated task/environment
source publication and separate validation-log publication belong to the
validator; periodic/final experiment trajectories belong to the runner.
