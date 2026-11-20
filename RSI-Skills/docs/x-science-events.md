# Native X Discussion events: controlled rollout

For AWS execution of the event, intake, handoff and publication jobs (instead of
GitHub-hosted compute), see [x-aws-control-jobs.md](x-aws-control-jobs.md). This is
an opt-in runner deployment; the native event and Science routing protocol stay
the same. The original hosted default remains until that deployment is ready.

The entry condition matches Index: creating or editing an open Ideas Discussion
emits an event. Science review publishes its decision and, on Pass, immediately
dispatches task generation. No ten-minute cron or repository-wide Discussion scan
remains. Domain labels, Science review and generation use the existing controllers.

X has no repository or accessible organization Secrets. Its repository-scoped
`GITHUB_TOKEN` cannot dispatch a workflow in private RSI-Skills. To preserve the
no-new-Secrets constraint, X's small `x-science-events.yml` workflow records only
event identifiers in an immutable artifact. An opt-in adapter in the existing AWS
queue forwards that event to Skills using the host's existing `gh` login. There is
no new daemon, HTTP endpoint, webhook secret, model account or GitHub App.

This still uses the worker's existing Actions queue polling interval (normally
15 seconds); it polls completed event jobs, not Discussions. It is event-driven
intake, not a claim that GitHub directly invokes Skills across repository boundaries
or that there is no queueing delay.

## Trust and failure behavior

Both the bridge and Skills verify the native source event, repository, workflow
path, main branch, approved workflow file, run attempt, successful completion, unique
artifact, ZIP digest and identifier-only JSON schema. The ZIP is never extracted
to disk. Skills re-fetches the Discussion and comment, checks the actual number,
Ideas category, open state, current route/contract and current allowed scope.
Only a new authorized `/task` or root `/reset` comment can authorize a command;
Discussion edits do not replay historical commands.

Intake remains serialized with `queue: max`, avoiding GitHub's default replacement
of older pending requests. That queue is bounded to 100 pending runs. Source
delivery is journaled before dispatch; an uncertain response is reconciled rather
than blindly re-posted. Failed, canceled or skipped target runs need explicit
operator recovery; delivery is not equivalent to successful intake. The adapter
is isolated from the General allocator and remains disabled unless configured.

The preferred pin is the Git blob SHA of the reviewed
`.github/workflows/x-science-events.yml` file, configured as
`RSI_X_EVENTS_TRUSTED_WORKFLOW_BLOB` in Skills and `trusted_workflow_blob` on the
host. Clear the legacy Skills `RSI_X_EVENTS_TRUSTED_SHA` when migrating. Exactly
one pin is required; configuring both fails closed. The old whole-commit pin
remains supported for existing hosts but must not be used for broad activation.
Both consumers fetch that fixed file path at the immutable source run commit,
verify its bytes and Git blob hash, and still bind the artifact to that run and
commit. This requires existing X Contents read access in addition to Actions
read. The existing Dispatcher App already declares Contents write; the workflow
requests only Contents read for its X token. No new App permission or Secret is
needed. Unrelated X main commits no longer require repinning. Changing the event
workflow itself requires reviewing it and updating both workflow-file pins.

Artifacts expire after seven days; investigate a missing/expired event using the
original native run and its journal. Do not fabricate a replacement native event.

## Preparation we can perform

1. Review both repository changes and pass their CI. Keep all activation flags off.
2. Put the X event workflow and Skills consumer on their default branches.
3. Read back X and Skills switches before any test. Set explicit scope `34` in X and Skills, and `[34]` on the host adapter. Set a fresh UTC start time; do not replay older runs.
4. In Skills set `RSI_X_EVENTS_TRUSTED_WORKFLOW_BLOB` to the reviewed workflow blob
   and clear `RSI_X_EVENTS_TRUSTED_SHA`. Obtain the blob with
   `git rev-parse HEAD:.github/workflows/x-science-events.yml` in the reviewed X checkout.
   Reuse existing Dispatcher/Publisher Secrets unchanged.
5. Check the current #34 proposal, labels, comments and published task commit. A
   repeat event for its already-published version should not spend another model run
   or generate another repository. Keep those before/after snapshots private.

## Host work: only if the existing AWS service has not loaded this adapter

The local development host has no configured AWS SSH target. An operator with the existing AWS deployment entrypoint must perform the following host-only checks and rollout;
do not reuse historical W2 paths or infer the loaded revision from an Actions SHA.

1. Locate the real `rsi-task-worker.service` unit, its working directory, user,
   launcher arguments, current checkout revision and archive root.
2. With that service user's existing `gh` session, read
   `repos/OpenRSI-Foundation/OpenRSI-X/actions/workflows/x-science-events.yml`
   and `repos/OpenRSI-Foundation/RSI-Skills/actions/workflows/x-science-intake.yml`.
   Reading private X Actions/artifacts and the fixed workflow file, plus reading
   Skills Actions and dispatching its workflow, require the corresponding
   existing login access. An App installation permission does not prove that host
   login has the same access. If denied, report the exact failed operation; do not
   rotate or copy credentials as a speculative fix.
3. Drain the shared worker queue, then update the host checkout to the reviewed
   Skills revision. Preserve existing auth files, provider configuration, runner
   archives and recovery state. There is no adapter-specific runner image change. The existing supervisor
   nevertheless runs its normal Docker build at startup. Do not copy the historical
   W2 service template over the actual AWS configuration.
4. Create a nonsecret private host JSON file, substituting the approved workflow blob
   and test start time:

   ```json
   {"enabled":true,"trusted_workflow_blob":"APPROVED_WORKFLOW_BLOB","start_at":"TEST_START_UTC","discussion_numbers":[34]}
   ```

5. Add `--discussion-events-config /absolute/path/to/that.json` to the existing pool
   launcher invocation, retaining all its other arguments. Restart the existing
   service through its actual deployment mechanism; do not start a second pool.
6. Confirm the live process has the new argument and code, then use fresh event
   ledger activity to verify it is operating. There is no dedicated loaded-success
   log. Check the existing General queue remains healthy. Keep the X/Skills gates closed until the bounded test is ready.

## Single-Discussion acceptance and cleanup

Enable the X event flag and the two existing Skills gates only after all three
allowlists read back as `34`. Trigger a genuine #34 edit, preserving its approved
title/body/contract. Verify the native X run, verified event artifact, matching
Skills intake run, science label, correct route and already-published deduplication.
Record which process forwarded the event: a local one-off bridge replay proves
the code path but is not evidence that the AWS service is consuming events.

Use `workflow_dispatch` on `x-science-intake.yml` with `discussion_node_id` and
`check_only=true` for a read-only targeted check. For an authorized recovery use
`check_only=false`; it reuses a current trusted Pass and existing delivery journal.
Never leave the target empty. Alternatively replay the verified source run ID and
attempt; Skills independently repeats provenance checks.

Close `RSI_X_EVENTS_ENABLED`, `RSI_X_BOT_ENABLED` and
`RSI_SCIENCE_PIPELINE_ENABLED` after the test and retain scope `34`. Do not enable
other Discussions, execute the generated task, start Longleaf validation or begin
research. Unit tests cover new proposal/Pass dispatch; the existing #34 publication
can validate event ingress and deduplication without altering its scientific content.

## Opening all Ideas after controlled acceptance

This is an explicit three-place scope change, not an empty allowlist:

| Location | Controlled | All Ideas |
| --- | --- | --- |
| X `RSI_X_INTAKE_DISCUSSIONS` | `34` | `*` |
| Skills `RSI_X_INTAKE_DISCUSSIONS` | `34` | `*` |
| Host `discussion_numbers` | `[34]` | `"*"` |

Empty/malformed scopes are rejected. Keep all three activation gates closed
while changing scope or pins. The host loads its configuration only at startup;
use the existing service maintenance procedure after jobs drain. Coordinate one
fresh UTC cutoff in host `start_at` and Skills `RSI_X_INTAKE_START_AT`, then enable
the gates only after acceptance. New and edited open Ideas are candidates; Science
within the shared intake boundary proceeds; deep-learning training, model-training-dominated Science and AI4AI receive the correct
domain label and routing guidance without entering Science review. Existing
contract-only Science proposals remain supported. No historical Discussion scan
is performed. Scope expansion does not replay previously ignored events.

Run discovery paginates the unfiltered event workflow history and enforces the
activation cutoff locally, avoiding GitHub's 1000-result filtered-search cap.
Old pages stop a sweep; later sweeps revisit runs that were initially incomplete.
Target reconciliation, write-ahead journals and no-blind-retry behavior remain.
A successful source run without a valid artifact is ignored. An uncertain or
failed target needs operator investigation, not deletion of journal entries.

For rollback, close all three GitHub gates first. Remove the optional host
argument or set `{"enabled":false}` and restart after active jobs drain. Preserve
both the recovery directory and `discussion-events/ledger.json`. Turning off the
new ingress is not a reason to replace the shared worker or its credentials.

A published #34 checks ingress and deduplication, not a fresh model generation.
The automated tests additionally exercise arbitrary new numbers, full-scope
routing, review/Pass dispatch, bad provenance and restart behavior. A real AWS
forwarding acceptance must still be recorded separately from any local adapter
or GitHub-only check. Do not open all Ideas during the #34 rollout.
