# Handoff between the three stages

Generation ends at `STATIC_READY`. Live validation belongs to
`cluster-harbor-task-validator`; formal experiments belong to
`cluster-rsi-task-runner`. These accept an existing complete task, so no
regeneration or proposal is required for later stages.

Pass task/Harness/profile identities and fingerprints, static/compiler/review
logs, immutable inputs, approved resource/repair/publication scope and pending
live facts. Never turn a static pass into a baseline or runtime claim.

Validation follows the single-node seven-step process: Environment acceptance,
runtime diagnostics, Smoke Judge, budget projection/calibration, final full
baseline Judge and readiness. It runs no research Agent; execute Solution only
through the validator's selected baseline route. No separate generic transport
test is required. Save the approved Agent budget, push accepted
task/environment source, then push validation evidence in a separate commit.
“Push env” means source, not a registry upload.

Only requested experiment execution continues to the runner. It reuses matching
accepted evidence and defaults to the task's submission budget and the saved
Agent budget, with explicit user overrides honored. A host process publishes logs
every 30 minutes and finally after all writers stop, using the single-node
publisher and lossless 80 MiB splitter. The cluster wrappers check exact allocation
termination. Local-only requests suppress pushes and the watcher.

Keep Harness and canonical profiles read-only. If a next-stage skill is absent,
report the concrete handoff/package prerequisite; do not silently substitute a
combined Agent-based validation. Existing end-to-end authorization carries
across stages; a stage-only request stops at its own boundary.
