# Discussion automation reference

This is the operational reference for the private Discussion task worker.
For skill selection and contributor usage, start with the [RSI Skills
homepage](../README.md). Repository automation and validation require Python
3.11+.

- [Lifecycle and operator handoff](#lifecycle-and-operator-handoff)
- [Triggers, answers, and reset](#triggers-answers-and-reset)
- [GitHub App configuration](#github-app-configuration)
- [Runner boundary](#runner-boundary)
- [State, recovery, and dry runs](#state-recovery-and-dry-runs)
- [Publication and security](#publication-and-security)
- [Task bundle refresh](#task-bundle-refresh)

Runner-specific setup, credentials, service rollout, and recovery operations
are documented in the [runner deployment guide](../runner/README.md), including
its [GitHub outage recovery notes](../runner/README.md#github-outage-recovery).

## Lifecycle and operator handoff

The [private Discussion task worker](../.github/workflows/discussion-task-worker.yml)
converts an accepted public `Task Ideas` Discussion into a private Harbor task.
The normal operator flow is:

1. Start with `task-intake`, which routes to `proposal-agent` to create a
   task-generation-ready proposal, or `rsi-proposal-interview` for Science.
2. Submit or edit the complete proposal in a Public `Task Ideas` Discussion.
3. Wait for the proposal review to report `Pass` or `Reject`. A current `Pass`
   starts private task building automatically.
4. If the bot reports a genuine blocker, reply with
   `/task <answer or correction>`; no initial command or confirmation is needed.
5. When publication finishes, return to the original Public `proposal-agent`
   session and ask it to upload the required proposal-session trajectory and
   Discussion record to the linked private task repository.
6. On a backend with the compute resources declared by the task (GPUs only when
   required), follow the private repository's README to validate the task and
   run the matching bundled runner: the local pair for Linux Docker (including
   SSH hosts) or the version-gated CPU-only native macOS Docker Desktop path;
   the cluster pair for an LSF/Slurm site profile, including
   single-node allocations. Both use the bundled `RSI-Harness` and publish the
   separate experiment trajectory under the resolved publication policy.

Proposal-session upload is local agent behavior: the hosted worker stores no
proposal trajectory. The skill first checks `gh` and GitHub authentication,
then locates the OpenRSI-Index checkout even when the client starts elsewhere.
No hooks or early session binding are required. At upload time, the agent
locates the original native session log and the helper pushes it together
with the Discussion record to the generated private task repository.
This handoff requires no new secret or variable. The trajectory records the
original proposal work and Discussion; it is distinct from the later experiment
trajectory produced while executing the task.

### Scientific and implementation decision ownership

Stages 1–6 resolve an implementation contract privately and bind a ready result
to the exact current Pass marker or later answer command automatically. They do
not post an assumption review or wait for a second confirmation. READY posts one
fixed informational `ACCEPTED` reply and continues to generation without
depending on that reply succeeding.

A contributor question is allowed only when the accepted Proposal, ordered
feedback, and official immutable evidence still leave at least two materially
different choices in the research question, baseline, evaluation or reward,
action space, data boundary, network boundary, or compute contract, and silent
selection has meaningful scientific or evaluation risk. A repository
implementation default does not override that contributor-owned risk.
Repository research, packaging, Environment, Verifier, runtime, and workflow
decisions remain Agent owned and must be resolved before generation reports
ready; they are never returned as contributor questions.

## Triggers, answers, and reset

### Dispatch and authorization

The worker accepts the `discussion_task_command` `repository_dispatch` event.
For the standard automatic path, its identifier-only payload carries
`trigger_kind: proposal_pass` as soon as the current App-authored schema-2
`Pass` marker is published. `proposal_pass` is a payload trigger kind, not a
separate repository-dispatch event type. Comment dispatches use the same event
type with `trigger_kind: comment`; legacy identifier-only payloads without
`trigger_kind` are interpreted as comment triggers.

Science dispatch is disabled by default. With the explicit Science feature flag
in both repositories, an approved Science contract selects `science-task-agent`.
The same identifier-only dispatch and fresh authorization checks apply; payloads
cannot choose the pipeline. General tasks retain `harbor-task-agent`.

The worker also accepts a manual `workflow_dispatch` with the source Discussion
number, Discussion node ID, triggering comment node ID, and `dry_run` (default
`true`). Every run fetches the Discussion and full comment history again: the
dispatch payload is not an authorization claim.

The Discussion author and current `OpenRSI-Foundation` organization Owners can
answer a requested contributor question with `/task <answer or correction>`.
Ordinary organization members cannot amend the lifecycle, and Agent-owned
implementation work never requests contributor guidance. If a contributor-owned
choice is genuinely required, the bot posts one self-contained safe question;
an authorized answer revises the private contract and automatically continues
through generation without a confirmation command. A plain `/task` remains a
status request after the lifecycle has started rather than a retry command.
If no State exists because an earlier run failed, `/task <guidance>` can start
the assumptions pass and carries that guidance into it. Editing an already
published proposal returns its existing repository link without replacing the
published scientific contract.

### Reset and legacy recovery

The [reset workflow](../.github/workflows/discussion-task-reset.yml) accepts the
corresponding identifier-only `discussion_task_reset` event. An authorized exact,
top-level `/reset` removes only an unpublished attempt's private State branch.
It preserves every Discussion comment, including `/reset`, then posts an explicit
reset-complete reply. After that reply, send one plain `/task` to start a fresh
assumptions pass from the accepted Proposal. A published task cannot be reset;
the bot leaves the State, Discussion history, and private task repository intact.

Legacy `/task` start and `/task confirm` commands remain parseable only so an
older State branch can recover. In particular, `/task confirm` lets a State with
a completed but unbound assumptions review continue without `/reset`; a new plain
`/task` can recover the same legacy State. New task lineages never enter that
waiting shape, and the workflow does not request or document confirm as a normal
step. The serialized State schema and compatibility-named confirmation fields
remain at version 1.

## GitHub App configuration

The repository must define these Actions settings by name. Never put their
values in documentation or logs.

Secrets:

- `RSI_GITHUB_APP_PRIVATE_KEY`
- `RSI_DISPATCH_APP_PRIVATE_KEY`

Variables:

- `RSI_GITHUB_APP_CLIENT_ID`
- `RSI_DISPATCH_APP_CLIENT_ID`

### Dispatcher and Public trust boundary

The Dispatcher App must be installed on `OpenRSI-Index` and `RSI-Skills`
with Discussions read/write, Contents read/write, and organization Members
read permissions. The workflow mints repository-scoped installation tokens
immediately before each live Discussion phase and derives the bot login from
the App slug; it does not store a personal Discussion token. A new Discussion
resolves Public `main` to an exact lowercase 40-hex-character commit, while an
existing Discussion reuses the commit already bound in its private State. Both
jobs check out and verify that exact commit and require the agent, State,
attestation, publication binding, and provenance commits to agree. Protect
Public `main` as the reviewed trust boundary: changes merged there affect only
newly created task lineages. For additional recovery permissions and coordinated
rollout requirements, see the [runner deployment guide](../runner/README.md#coordinated-deployment).

### Publisher and repository access

The Publisher App named by `RSI_GITHUB_APP_CLIENT_ID` must have Contents
read/write, Administration write, and organization Members read permissions
and be installed on
`OpenRSI-Foundation` with **All repositories** access, not a selected-repository
subset. Its installation must be able to read/write `RSI-Task-State`,
create/administer organization repositories, write new repository contents,
add collaborators, and give the `all-crowdsourcing-write` team access to each
new task repository. The [task bundle refresh](#task-bundle-refresh) also
needs Pull requests read/write.

Publication creates a new private repository per Discussion, persists its exact
identity in `RSI-Task-State`, then mints a repository-scoped token to push the
task. An installation limited to selected repositories cannot reliably mint
that post-reservation token for a newly created target; changing the installation
scope or explicitly adding the reserved repository lets the next run resume
without regenerating the task.

### Pinned Actions

The workflow pins every third-party Action by full commit:

- `actions/checkout@fbc6f3992d24b796d5a048ff273f7fcc4a7b6c09`
- `actions/create-github-app-token@bcd2ba49218906704ab6c1aa796996da409d3eb1`
- `astral-sh/setup-uv@1c37ad07a6a961277cf70c0d37d6f313000f5884`

## Runner boundary

Task-generation Codex authentication is not stored in a repository secret. The self-hosted
pool assigns login slots 1–3 first and API overflow slots 4–6 only when those
are occupied. Each slot mounts its own local `auth.json`; the reserved backend
stays fixed for the job, without automatic failure failover. Each phase receives
a separate temporary `CODEX_HOME` and runs as an unprivileged user. Session
history stays in that phase's temporary home so capacity retries can resume
the exact session; each phase still starts a separate session. Codex calls
on both login slots 1–3 and API overflow slots 4–6 use `gpt-6-astra` / `xhigh`
for the six task-generation phases, regardless of the reserved authentication
backend. Science proposal admission instead uses the Responses API configuration
described below and does not consume the mounted Codex credentials. Generation and correction
calls use workspace access; independent reviews are read-only.

See the [runner deployment guide](../runner/README.md) for provider setup and
coordinated workflow/service rollout. The worker and publisher do not execute
the generated task; full contributor-side execution is a separate, explicit
local step after publication.

## State, recovery, and dry runs

### Authoritative State and concurrency

Authoritative controller data lives in the private `RSI-Task-State` repository.
Its `main` branch contains schema and documentation; Discussion 128, for
example, uses `discussion/128`. Task runs are serialized by immutable
Discussion node ID with `cancel-in-progress: false`, while different
Discussions remain independent. Reset uses the same concurrency key with
`cancel-in-progress: true`, so it cancels an active task run before deleting
that Discussion's State. Ordinary State pushes use expected-head checks, a
single bounded reconciliation retry for an already-exact target, and never
force-push or delete the branch; only the authorized reset path deletes that
exact branch. Each State document also binds the exact Public repository and
commit. Publication reopens the exact branch and fails closed on a different
concurrent result.

### Generation outcomes and recovery

Stages 1–6 may write only private evidence, assumptions, blockers, and the
versioned implementation-contract ledger; they must not write a task package.
A ready contract is bound internally to the exact triggering command, then
generation, static validation, RSI-Harness compilation, fresh read-only review,
and at most two generator-owned corrections derive exactly one terminal
task-agent status:

- `PASS`
- `REVIEWED_WITH_FINAL_CORRECTIONS`
- `BLOCKED`

Both successful statuses are publication-eligible. `BLOCKED` is not published
and keeps the existing marker or command authority. Agent-owned implementation
findings remain inside generation and correction; they do not create a
Discussion retry step. An external workflow/runtime failure does not request
contributor input.

Temporary GitHub failures enter automatic recovery for up to 24 hours,
releasing the W2 slot during long waits. Completed W2 work is checkpointed
locally before State push and revalidated before reuse; successful jobs are
not rerun just to retry a failed publisher or notification. See the
[GitHub recovery and deployment notes](../runner/README.md#github-outage-recovery).
`Selected model is at capacity` is retried inside the current worker with
30s, 60s, 120s, then 5-minute waits, for a retry window of up to 30 minutes.
Retries resume the same Codex session, model, and phase with existing task
files; they do not consume scientific correction rounds or ask for contributor
input. Unlike GitHub recovery, these short waits keep the worker slot occupied.
If capacity remains unavailable, the failure reply explains the capacity error
and automatic retries. Other runtime failures stop as system failures.
Failure replies identify the failed stage and include the controller diagnostic
and complete available Agent report, even when prepare failed before creating
State. They also distinguish retrying preparation from rerunning publication.

### Manual dry runs

For a manual dry run, the controller still performs the authoritative fetch,
approval/author/category checks, State read, reconciliation, and local input
preparation. In `ASSUME` or `REVISE` mode it may run the Stage 1–6 assumption
canary and validate its structured result and leakage boundary. `dry_run=true`
must produce no task directory and skips private contract binding, Stage 7–9
generation/review, State push, Discussion reply, repository creation, content
push, and collaborator invitation.

## Publication and security

### Fresh authority and resumable publication

The publisher runs separately from Codex on every non-dry successful agent job;
fresh State selects `NONE`, `RESUME`, or `REPLY`, so an ordinary duplicate
Discussion event resumes an interrupted publication without rerunning Codex.
Before any repository administration token, `RESUME` refetches the exact live
Discussion, viewer, category, Proposal, latest review marker, original author,
and unedited command that binds the latest private contract version. That
authority is normally the current App-authored Pass marker or the latest
authorized contributor answer; a legacy State may still be bound to an older
`/task` or `/task confirm` command.

Before repository reservation, later semantic feedback revises and continues
in the same dispatch, while a fresh `/task` recovers an edited or deleted bound
start. Once the exact repository reservation is durable, that publication
attempt is frozen: later feedback is status-only, but the original bound command,
Proposal, marker, actor authorization, and protected hashes are still revalidated
and any mismatch fails closed. An Owner's bound command is rechecked against
current organization membership immediately before publication. Actionable
invalidations use only a State-scoped token.

Publication is a durable two-phase protocol: create or observe the deterministically
bound empty private repository, revoke the owner-wide token, push an expected-head
State reservation, obtain a token scoped to that exact repository, push the
assembled content, grant the verified author `push`, give the
`all-crowdsourcing-write` team `push`, revoke that token, then
push final `PUBLISHED` State before posting the authoritative reply. A retry
continues from a matching reservation or matching provenance and rejects any
mismatch. Other inherited organization and team access is left unchanged; when
the App cannot see the team (missing organization Members read), the team grant
is reported in the CLI result and on stderr instead of failing the publication.

The initial content push has a five-minute timeout per attempt; short API and
ref lookups retain their 30-second timeout. If a push reports failure, the
publisher checks that remote `main` is exactly the staged commit before
continuing through provenance verification and author access. A missing,
different, or unreadable remote ref remains a failure. Permanent Git/API errors
emit `RSI_PUBLICATION_FAILURE` with the operation and numeric exit/HTTP status,
without logging credentials, task content, or response bodies. Transient errors
retain the existing automatic recovery signal. To recover an existing failed
publisher, rerun only the failed jobs of its original workflow; the durable
reservation and provenance allow publication to resume without task generation.

The owner-wide token exists only for create/observe; subsequent content and
collaborator work uses the exact target repository, while State writes use only
`RSI-Task-State`. Every token is explicitly revoked at its checkpoint boundary.

### Published contents and private-data boundary

Newly assembled task publications contain the complete task, four portable
execution skills (`harbor-task-validator`, `rsi-task-runner`,
`cluster-harbor-task-validator`, and `cluster-rsi-task-runner`), and the
exact bound Public `RSI-Harness` source. Each skill includes its references and
helpers. Select the pair by Docker versus LSF/Slurm execution, not node count.
Cluster baseline validation uses native Oracle for supported single-node and
multi-node Slurm bundles; verify the exact bundled Harness and topology with
the validator's capability and dry-run checks. LSF and older bundles without
native Oracle support use the documented operator-side transport, or an
authorized refresh where supported. Historical Harness run logs
and local environments are excluded. The repository contains no generator/refiner
skill, private prompt, schema, controller State, or private transcript.

New execution bundles use publication schema 3 for the `cluster-` skill names.
Recovery still verifies schema 1 (local pair) and schema 2 (legacy `multi-node-`
cluster names) against their original exact path/hash bindings; replay never
renames an existing published or staged bundle.

Existing published repositories keep their original contents and publication
bindings; event replay and publication recovery are not skill upgrades. An
explicitly requested upgrade can add the missing cluster skills and routing
documentation in a new commit, after verifying the existing bundled Public
Harness supports the selected adapter. Preserve task bytes, history, logs,
original provenance and publication bindings; do not regenerate the task or
reset its Discussion. Follow the
[additive upgrade procedure](../README.md#published-execution-bundle-and-existing-repositories).

Before attestation the worker binds an exact classified snapshot of model-visible
run artifacts, including private preparation/controller context. Exact Proposal,
feedback, and comment bytes are retained only as verified public-derived overlap
exemptions; publication revalidates against that same snapshot plus current
durable State.

During Agent execution the private Skills checkout is locked against the
unprivileged Agent account. The Agent can read only the staged generator skill,
the exact output schemas and run inputs it needs, public Harness evidence, and
its output directory, plus the fixed runtime configuration copied into its
per-phase Codex home. That model-readable configuration is covered by the same
verified static private corpus as prompts, schemas, and generator sources.
Dynamic private-text matching uses bounded auxiliary memory and confirms every
possible match against the digest-bound source bytes, so the memory bound does
not weaken exact publication checks. The prescribed Harbor canary and fenced
task boilerplate remain publishable; the surrounding private template guidance
does not.

Repository creation does not execute the generated task. Contributor-side
environment, baseline, evaluator and real-Agent execution (with GPUs when
required) remain explicitly requested steps after publication, using the
bundled validation/runner pair and Public `RSI-Harness` on the selected backend.
Cluster profile configuration and live readiness are execution prerequisites,
not consequences of receiving the four-skill bundle.

## Science draft integration

Science uses `rsi-proposal-interview` and `science-task-agent`, with a public
model-access Judge. The controller binds the approved proposal bytes before
extracting exactly one fenced science contract into read-only run inputs.
`pipeline.json` identifies the selected skill and proposal SHA-256. All stages,
including recovery/publication validation, select the Science validator.
Both repositories require `RSI_SCIENCE_PIPELINE_ENABLED=true` before Science
dispatch or worker execution. This draft does not set deployment variables.
The public source remains Index Task Ideas; external OpenRSI-X Discussions may
be used as local fixtures with original URL and hashes, never implicitly reposted.
Generation does not authorize image builds, execution validation or research.

## Task bundle refresh

`Refresh task bundles` (`.github/workflows/task-bundle-refresh.yml`, manual
only) brings published task repositories to the current bundle through
`automation/bundle_refresh.py`. It replaces `RSI-Harness/` with the selected
OpenRSI-Index export, installs the four validator/runner Skills from this
checkout (renaming `multi-node-*` installs to `cluster-*`) and points
`.claude/skills` at `.agents/skills`. Run logs under `RSI-Harness/logs/runs/`,
the task, `validation/`, `logs/`, `.rsi/` and the README are not touched.
Repositories named `x-*`, and those of the Discussions listed in the
workflow's `SKIP_DISCUSSIONS`, are skipped.

A file whose content that path never had in the OpenRSI-Index, RSI-Skills or
RSI-Harness histories, committed by someone other than the generator, an
operator sync or the workflow, is a local patch. It is merged onto the new
version from the upstream version it was made on (what the last refresh
recorded in its commit message, else the newest upstream version in the
repository's history). A clean merge (a Python file must still compile) is
kept. A conflict, a contributor's deletion of a bundle file, or a contributor's
own file in a real `.claude/skills` directory installs the new version and
leaves the pull request open for the author.

Each changed repository gets one pull request that mentions the Discussion
author (from `RSI-Task-State`), says in its first line whether anything is
needed, states that existing
validation and results stay valid with no rerun, and lists local changes with
their authors. With `merge`, the workflow squash-merges every pull request
without a conflict. A refresh branch with commits by others is left alone, and
older refresh pull requests are closed as superseded. `dry_run` (the default)
clones and computes everything, writes the report to the run summary and pushes
nothing. A run stops starting repositories after 50 minutes; run it again for
the rest.



## Science proposal admission policy

New Science reviews use `science-proposal-review/4`: common task requirements and
eight gates, all required for Pass. Version 4 preserves those gates and distinguishes
Discovery scientific rubrics from Benchmark verified metrics and fixed evaluation
protocols.
It distinguishes admission blockers from implementation followups and deduplicates
required corrections without weakening scientific checks. The canonical policy,
response schema and structural validator live in the bundled
`rsi-proposal-interview` Skill; `rubrics/science-proposal.md` and the hosted schema
must remain byte-identical to those exports. This changes proposal admission,
not the scientific Judge, models, six-block contract or execution permission.

The reviewer records policy version, evidence, minimal corrections and non-blocking
followups. Invalid output or a model-service error is not a scientific Reject.
Contributor identity and relevant public expertise are checked before admission.

Deploy the Skill policy, prompt, schema and controller from the same revision.
Existing Pass/Reject markers and published tasks retain their original meaning;
do not scan old Discussions or revoke approval on deployment. New or edited,
unreviewed proposal content uses the deployed policy. Finish an in-flight review
on its original pinned worker revision; do not feed legacy six-gate output into
this validator. A failed job follows existing maintainer recovery, not an automatic
scientific rejection. Pass still hands off to generation, never formal research.

Science proposal admission uses Responses API with `gpt-6.1-sol` / `xhigh`, the
same search and structured-output request pattern as General. Automatic model
fallback is currently paused: transient failures use the existing retry policy
with the primary model only. Provider failures
never become a scientific Reject. Configure
`RUBRIC_API_KEY` as a repository secret and `RUBRIC_BASE_URL` as a variable or
secret (the exact service API prefix, normally ending in `/v1`). Credentials and
private service addresses must not be committed. The review call does not read Codex
login credentials or use Codex `goals`; task generation still uses Codex. The
existing AWS task-worker pool still provisions its normal worker/auth slot.

The request includes the complete proposal, contract and prepared evidence;
images are API image inputs. Explicit repository refs and evidence paths use
General's parser and are fetched at an immutable commit. Unavailable evidence and
file coverage are reported; this is not a full repository audit.
The controller validates the response before publishing and rechecks the
Discussion version. Transient API errors follow General's bounded retry policy;
explicit refusals, invalid credentials and permanent quota errors are not
retried. Private response records remain in the controller directory, not the
public Discussion.

### Route-owned task prompts

The controller keeps its invocation stages and result schemas. General uses
`assumptions.md`, `generate.md`, `correct.md` and `review.md`; approved Science
inputs select the corresponding `discovery-*` or `benchmark-*` prompt files.
Selection uses the trusted pipeline record and approved proposal hash, not model
output. Each route owns its construction, task template and package-review
references. The `task-validation` package supplies shared read-only check code;
Science does not invoke the General validator. Judge and reward behavior are
unchanged.
