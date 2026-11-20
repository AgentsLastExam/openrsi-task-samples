# Run X control jobs on the existing AWS pool

X and RSI-Skills are private. Their hosted `event`, Skills `intake`, Science
`proposal_handoff` and `publisher` jobs can be blocked by GitHub-hosted compute
billing even while the AWS model worker is healthy. This optional mode also covers
reset and recovery notices. Skills `publisher` and `reset` jobs run here for Index
and X sources alike: an Index publication is a private Skills job too, and on
2026-10-27 hosted billing blocked one after its AWS agent had succeeded. Workflows
in public Index keep their hosted execution.
GitHub still delivers native Discussion events and provides Actions, artifacts,
Secrets and logs. This removes hosted compute from the X business path; it is
not a promise of zero AWS/model/storage cost or exemption from account suspension.
Repository CI is unchanged.

## Execution and trust

Set `RSI_X_CONTROL_RUNNER_ENABLED=true` in X and Skills only after deployment.
Unset/false retains the existing hosted execution. The existing AWS supervisor
loads an optional `--control-jobs-config /absolute/path/control-jobs.json` and
discovers only the fixed five workflows and six control job names. Each run must
come from main, an allowed native event, the expected repository and fixed path,
with the reviewed Git workflow blob verified at the immutable run commit. A later
edit of that workflow on main is still accepted when the parts that run on the
control runner equal the pinned (reviewed) version: the triggers (`on`),
`permissions`, `env`, `defaults` and the allowlisted control jobs, compared as
parsed YAML (`name`, `run-name`, `concurrency` and other jobs are ignored).
Edits there keep the old pin, and the supervisor logs once per blob
`X control: <workflow> <blob> changed parts that run on the control runner …`;
those jobs wait until a maintainer reviews the change and updates the pin. The
pin itself is never rewritten automatically. An exact run/attempt/job
label prevents the runner from accepting a different stage or model job.

Control jobs share the existing pool's three or six reservations; no additional
daemon or model slots are created. A control assignment registers an ephemeral
runner in the job's repository using the host's existing GitHub login. It uses
the existing runner image and runs one job. It receives **no model auth/provider,
recovery, host archive or Docker socket mounts**, and no outer all-capability or
unconfined overrides. GitHub supplies only the job's existing workflow tokens.
Host launcher logs retain the usual private archive. Model jobs retain their
current mounts, isolation and login-first allocation. The queue, exact-job
reconciliation, cancellation cleanup and persisted launch quarantine are shared.

The native event bridge remains necessary: it forwards the verified X artifact
into the private Skills intake using the existing login. There is no Discussion
scan, inbound HTTP endpoint, webhook secret or new App key.

## Operator deployment (existing AWS service)

Do not infer AWS paths from the historical W2 template. Inspect the actual service
argv and checkout first. Existing correct configuration needs no recreation.

1. Close the existing three intake gates while changing the source workflow pin.
   Keep `RSI_X_INTAKE_DISCUSSIONS=*` in both repositories. Drain existing jobs
   before updating the host or stopping the pool.
2. Merge the paired reviewed X/Skills changes. Pull the reviewed Skills version
   on the host. Preserve all auth/provider files, recovery/checkpoints and event
   journals. This change updates `runner/entrypoint.sh`, so rebuild the runner
   image through the supervisor's normal startup build (do not use a stale image).
3. Prepare this nonsecret JSON with the **reviewed file hashes**:

   ```json
   {
     "enabled": true,
     "workflow_blobs": {
       "x_events": "<X .github/workflows/x-science-events.yml blob>",
       "intake": "<Skills .github/workflows/x-science-intake.yml blob>",
       "worker": "<Skills .github/workflows/discussion-task-worker.yml blob>",
       "reset": "<Skills .github/workflows/discussion-task-reset.yml blob>",
       "notice": "<Skills .github/workflows/discussion-recovery-notice.yml blob>"
     }
   }
   ```

   Obtain each hash using `git rev-parse <reviewed-commit>:.github/workflows/<file>`
   in the corresponding checkout. Do not substitute an unreviewed live revision.
   All five keys are required; arbitrary repositories, workflow paths and job
   names cannot be enabled through this file.
4. Keep the existing `--discussion-events-config` argument and ensure its JSON
   uses `enabled: true`, `discussion_numbers: "*"`, the new `x_events` blob as
   `trusted_workflow_blob`, and the coordinated activation `start_at`. Add
   `--control-jobs-config /absolute/path/control-jobs.json` to the **same** service.
   Match the X blob in Skills `RSI_X_EVENTS_TRUSTED_WORKFLOW_BLOB`; remove the
   legacy `RSI_X_EVENTS_TRUSTED_SHA` if present. If an event bridge was never
   configured, configure it using [x-science-events.md](x-science-events.md).
5. Check the service user's existing GitHub login can register ephemeral runners
   in **both X and Skills**. Skills registration already exists; X registration
   is an additional operation, distinct from read/write Discussion access or an
   installed Dispatcher App. Also retain existing Actions/artifact/Contents reads
   and Skills workflow-dispatch access. Report a denied operation before asking
   for a permission change. Do not copy or rotate App Secrets as a guess.
6. Restart the original service. Confirm the new argv, image build, preserved
   journals and healthy General queue. The new queue is opt-in; new runner labels
   will wait forever on a host that has not loaded this configuration.
7. Set `RSI_X_CONTROL_RUNNER_ENABLED=true` in both repositories, synchronize the
   bridge/Skills cutoff, then reopen the three existing gates. Use a fresh native
   Discussion event (old failed run attempts contain the old hosted selector).
   Verify the event and intake jobs used `rsi-x-control` runners; verify a review
   Pass uses the AWS handoff and that X and Index publications use the AWS publisher.

No Index edits, new model credentials, new repository Secrets, new host or
additional service are required. Permission to register a runner in X is not
assumed from App installation access; only request it if the host login lacks it.
GitHub artifacts remain part of the existing event transport and can still have
their own storage/account limits.

## Acceptance and rollback

Record source run/attempt, artifact, intake run, selected runner names and matching
Discussion/task state. #34 already has a task: a repeated current-version event
tests ingress and deduplication, not fresh generation. Do not reset it just to
manufacture a new generation. Test handoff/publication with an authorized new or
updated proposal, and distinguish model review failures from infrastructure errors.
Never describe unit tests or local Linux tests as an actual AWS acceptance.

For rollback close the three intake gates, drain the pool, set both control-runner
variables false, disable the optional host control config and restart. Retain the
event bridge, its file pin, and all recovery ledgers. Already queued jobs retain
their selected labels; handle those explicitly rather than silently deleting
reservations or repeatedly rerunning jobs. Hosted billing must be available for
the hosted fallback to run.
