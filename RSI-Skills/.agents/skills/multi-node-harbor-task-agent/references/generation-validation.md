# Generation and offline validation

Generation is collision-safe and performs no stateful task execution. It may
parse, validate, and compile task bytes against the project-local Harness.

## Sequence

1. From the approved proposal, verify the destination root is absent,
   create it once, and record its inventory. Before each initial file write,
   verify that exact path is absent.
2. Generate the complete schema-1.4 package. Record modes and content digests.
3. Run the combined static/compiler validation:

   ```bash
   PYTHONDONTWRITEBYTECODE=1 <harness-python> \
     <skill-dir>/scripts/validate_task.py /absolute/task \
     --harness-root /absolute/RSI-Harness --json
   ```

   When a target profile is supplied, also run the bundled read-only planner:

   ```bash
   PYTHONDONTWRITEBYTECODE=1 <harness-python> \
     <skill-dir>/scripts/preflight_task.py /absolute/task \
     --harness-root /absolute/RSI-Harness --cluster /absolute/site.toml --json
   ```

   If no cluster has been selected, record resource planning as pending for the
   validator; do not assume a GPU density or claim site readiness.

4. Perform the Generator semantic review without editing: scientific contract,
   post-build starting state, logical assets, Work/Judge resources, timeout and
   storage arithmetic, snapshot/checkpoint handoff, reward provenance, failure
   classification, and safe feedback.
5. Obtain one initial independent read-only review.
6. Verify no external inventory/content change, apply one consolidated
   correction, rerun the combined validator once when files changed, and then
   obtain one targeted re-review. No third review.

## Required static outcomes

- schema 1.4 and package name `rsi/<slug>`;
- valid Work and Judge GPU declarations;
- project-local RSI-Harness compiler pass;
- no task-owned `cluster/` or Apptainer definition;
- no cluster/remote-host/site-path logic in task runtime files;
- Dockerfile-based build context and complete pristine starting state;
- phase-scoped readiness declarations for logical external assets;
- executable baseline Solution and terminal Verifier boundaries;
- documented ordinary `--cluster "$RSI_CLUSTER_PROFILE"` command without `--gpus`;
- per-node CPU/memory and Work/Judge timeout semantics documented; and
- finite reward written only after complete Judge success.

Warnings are unresolved work, not optional noise. Fix or explicitly return a
task-defining decision to the contributor.

## Continue after the offline gate

Do not build a SIF, call a scheduler, inspect live assets, run Solution, start
Work, call `rsi-submit`, run Judge, or write reward during generation. The
separate `cluster-harbor-task-validator` owns live validation after
generation/review passes. A generation-only request ends at `STATIC_READY`.
An already authorized end-to-end request continues with the same envelope
without another approval pause.

A static pass never supports wording such as “cluster ready,” “multi-node
works,” or “baseline certified.”
