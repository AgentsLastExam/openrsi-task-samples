# X Discussion to Science task generation — native events and Skills intake

## Route

Science controllers live in RSI-Skills; a small X workflow records native events.
No Index code or new Secrets are required. X remains the proposal destination:

Before either proposal agent, the shared `task-intake` asks the contributor's
domain and whether the work meets the shared training definition (deep-learning
training or model-training-dominated work). Ordinary scientific fitting,
calibration and GPU use alone do not count. AI4Sci with No
uses `rsi-proposal-interview` and X/Ideas; AI4AI and AI4Sci with Yes use
`proposal-agent` and Index/Task Ideas. Both proposals record the two canonical
Task Type rows. Direct invocation of either proposal skill uses the same intake.

    X Ideas Discussion
      -> X native discussion created/edited event (identifiers only)
      -> existing AWS queue forwards the event to Skills targeted intake
      -> existing AWS worker: isolated Science proposal review
      -> trusted Pass marker for the current proposal version, then immediate dispatch
      -> existing Science task generation and independent task review
      -> existing Publisher creates the private task repository
      -> original X Discussion receives progress and the generated result

The targeted intake applies the `science task` or `general task` label from the domain,
independently of the training answer. An AI4Sci training proposal misplaced in X
keeps its science label and receives a routing notice instead of Science review;
the contributor must use the General proposal workflow in Index. Existing Index
automation already applies these domain labels; no Index change is required.
Labels never authorize dispatch or change the proposal/contract hash. Only the
two managed domain labels can be replaced; other labels remain untouched.

The intake, review controller and generation pipeline reject incomplete,
duplicate, unknown or contradictory intake metadata. A Science contract cannot
override explicit General answers. Historical contract-only Science proposals
such as #34 remain supported without rewriting their approved body or contract.
Code-fenced examples are not intake answers. New proposals use the canonical
rows, preserving their six-block Science contract as a separate artifact.

Every X Science proposal sent to the AWS reviewer includes the shared
[research-purpose statement](../automation/prompts/science-research-purpose.md)
before the complete proposal in the model input. It records the operator's
nonprofit scientific research and model-evaluation purpose, including OpenAI and
other model developers as the intended evaluation audience, without implying
endorsement or declaring a proposal risk-free. The original title, body, contract
and approval hash are preserved; the statement does not waive any review gate or
provider safeguard. This applies to existing and future proposals at submission
time without rewriting historical Discussion bodies or invalidating their reviews.

Science proposal review, generated-task independent review and the task's scientific
results Judge are separate stages. The proposal reviewer uses the Science rubric and
an independent read-only model context. It does not require an ML baseline or a
particular compute platform. The task Judge and research requirements are unchanged.

## Discussion reply style

Science uses the shared General lifecycle and reply markers: request, review,
implementation assumptions, generation, validation, publication, or a specific
failure/action request. Short status messages explain the current stage and next
step. The trusted source repository selects Science wording; proposal text and
model output cannot select a reply profile. Index's existing wording is retained.

Science replies distinguish proposal approval, task generation checks, execution
validation, and scientific results. A Pass proceeds automatically; a Reject asks
for the required proposal corrections and never claims to authorize generation.
The review retains all six gates and their evidence, using readable gate titles.
Workflow failures retain their diagnostics and recovery instructions separately
from scientific judgments. No unmeasured time estimate is promised for Science.

Implementation acceptance does not require keeping a chat open. Publication points
back to the original Science proposal session for the proposal trajectory and
Discussion record, then to execution validation in the task README. Research
requires separate authorization; task publication does not imply readiness or
scientific success. The existing journal, deduplication and authorization markers
are unchanged, and previous Discussion replies are not rewritten.

## Existing configuration reused

- Skills already has `RSI_DISPATCH_APP_PRIVATE_KEY` and
  `RSI_GITHUB_APP_PRIVATE_KEY`, with their corresponding Client ID variables.
- Existing Dispatcher credentials read and write X and dispatch work inside Skills.
  Existing Publisher credentials continue to manage State and private task publication.
- X's native event workflow uses its ordinary Actions artifact capability, with no
  App key or Secret. The opt-in adapter in the existing AWS queue uses the host's
  existing `gh` login to read those private X Actions runs and start the existing
  Skills workflow. This needs a host code/configuration update; installing an App
  on X alone does not activate the adapter. See `x-science-events.md` for the exact
  access checks and bounded activation steps.
- X needs the repository labels `science task` and `general task`. Create any
  missing label once with an account that can manage repository labels (for
  example, `gh label create 'science task' --repo OpenRSI-Foundation/OpenRSI-X
  --color 8a2be2`). The existing Dispatcher applies labels with Discussion write
  access; runtime does not create labels or request additional App permissions.
  Missing labels stop processing before review/dispatch with a setup diagnostic.
  Read-only `--check` never applies labels or queues work.
- The AWS worker's existing mounted Codex login and optional provider configuration
  serve the new proposal-review phase. No `RUBRIC_API_KEY`, copied Index credentials,
  new model service, new GitHub App, or X repository Secrets are required.
- New review work retains the existing worker workflow and the job display name
  `agent`, including the current per-run runner labels. The existing AWS queue can
  discover it; a separate self-hosted workflow would not have been discovered.
- Existing Index General automation remains unchanged. The worker still reads a pinned
  public Index Harness for task packaging. That read does not require an Index change.
- Generation and publication each check YAML availability with the same `python3`
  used by task validation, install `python3-yaml` only when absent, and verify the
  import again before continuing. This also covers restored work and publisher-only
  reruns. The separate Harness virtualenv and an earlier proposal-review container
  do not supply this dependency. An image rebuild is not required solely for YAML;
  a failed install or import stops the job before model generation or publication.

## Trust and lifecycle

The intake is restricted to X/Ideas. It queues identifier-only review requests bound
by Discussion node, proposal hash and review episode. Edits invalidate old approvals;
reverted content can form a new episode. Bot-authored journal comments and workflow-run
reconciliation prevent repeated events from blindly repeating uncertain dispatches.

The review worker independently re-fetches the proposal and checks the requested
version and episode before staging it. Proposal contents are data, never instructions
for the controller. The model receives only the proposal, contract, trusted Science
rubric and strict output schema in an isolated read-only context. It does not receive
GitHub App credentials or write approval comments itself.

After the model exits, trusted code validates every Science gate and re-fetches the
source version before writing the canonical Bot-authored Pass/Reject marker to X.
A model or infrastructure error is not a scientific Reject. The same review job
immediately dispatches generation after publishing a current trusted Pass; the
generation controller independently checks that approval again. A handoff failure
does not erase Pass or become a review failure. Targeted recovery reuses the existing
review without another model call. Generated routing claims cannot replace the route.

Commands are restricted to the proposal author or an active organization owner and
are re-fetched before use. Root comments and replies are covered. Reset does not need
the model reviewer to be available. State branches and task repository names keep X
separate from same-number Index Discussions.

The updated recovery adapter sends X recovery notices through Skills using the same
Dispatcher credentials. The notice helper checks the referenced Skills run and its X
origin before replying. Deploying these workflows does not replace the AWS supervisor's
loaded recovery adapter. Existing Index recovery behavior stays unchanged. The earlier
direct-X workflows and Index-owned intake are superseded alternatives; do not enable
them alongside this route.

If an accepted review run fails, a fixed operational notice links the original run;
rerunning that run preserves the episode and revalidates the source. The intake does
not repeatedly spend model capacity on the same failed episode. If a process stops
after recording pending delivery but before a run can be found, there is no run to
rerun: a deduplicated notice explicitly requests maintainer verification. `/task`
cannot repair this condition. Only after verifying that the request was not delivered
may a maintainer remove the exact episode's `intake.review-pending` journal comment
and run a targeted retry. Do not delete proposal/review history or clear a pending
marker while delivery remains uncertain. This conservative interruption case requires
manual reconciliation; the implementation does not claim exactly-once delivery.

## Controlled rollout boundary

The controlled #34 test completed on 2026-10-25 using the existing AWS worker,
with [publication and Discussion reply verified](https://github.com/OpenRSI-Foundation/RSI-Skills/actions/runs/40241007760).
The enablement flags were then closed: `RSI_X_BOT_ENABLED=false`,
`RSI_SCIENCE_PIPELINE_ENABLED=false`, with `RSI_X_INTAKE_DISCUSSIONS=34` retained.
The test reused existing Apps and Secrets and did not update or restart the AWS
service. It did not start execution validation or research. This new intake/label
change requires its own review and activation; the prior test does not certify
these subsequent changes in production.

Targeted intake requires `RSI_X_BOT_ENABLED=true`, `RSI_SCIENCE_PIPELINE_ENABLED=true`
and `RSI_X_INTAKE_START_AT` in Skills. Keep `RSI_X_INTAKE_DISCUSSIONS=34` during controlled
validation. The cutoff applies to verified native event runs and command comments,
not the original creation time of a proposal edited after activation. Review staging,
publication and immediate handoff also enforce the current Discussion allowlist.
These are nonsecret settings. A native event also requires an explicitly approved
X workflow commit via `RSI_X_EVENTS_TRUSTED_SHA`, the X event gate, and the opted-in
AWS queue adapter. There is no scheduled Discussion scan or implicit all-Discussion
fallback. Explicit recovery targets exactly one Discussion node; `--check` is read-only.
Feature branches and offline tests do not make this route live. Both X and Skills
workflow files must be on their default branches before native controlled activation.

The completed controlled test covered the normal path for Discussion 34: real Science review,
generation after a current Pass, Science validation, independent task review, private
publication and the X result. This reused the existing AWS queue and worker without
making discovery of the host supervisor SHA a hard prerequisite. The workflow and
`agent` job identity remain compatible with the established queue interface.

New X runs use `Science #34 ... origin:OpenRSI-Foundation/OpenRSI-X` titles. The updated
code recognizes this form and the previous X `Discussion #34 ...` form. The inspected
legacy recovery code extracts numbers only from `Discussion #...`; it therefore cannot
interpret a new Science title as an Index Discussion or automatically retry that run.
This isolates those legacy recovery actions for the controlled test. It does not
update an old supervisor: the historical `ca6d3f6` implementation can still inspect
non-model failure logs and affect its shared GitHub-transient recovery gate. The title
change does not repair that behavior or establish zero impact for arbitrary host builds.

Full automatic recovery is a separate acceptance item. Establish compatibility of the
actual deployed recovery adapter, using a deployment record or a focused host check,
before claiming X recovery notices and automatic retry are operational. The Actions
checkout SHA does not identify the host supervisor's loaded code. Do not infer that
a service update, image rebuild, restart or new credential is necessary from an unknown
SHA alone. Until recovery is validated, investigate a failed test using its original
run and preserve its journal; do not blindly repeat dispatches.

The first successful normal-path test does not certify stale-input, interruption and
automatic-recovery behavior in production. Simulated tests and successful General runs
do not constitute live Science acceptance. No Longleaf validation or formal research
is included, and the scope must remain restricted to 34 until expansion is authorized.

## Development and validation

The event implementation is on `codex/x-discussion-events`. Intake tests import
Skills-local code and run in ordinary Skills CI; no companion Index branch or optional
Index intake ref is needed. Existing public Harness and General regression tests retain
their normal read-only Index main dependency.

See `docs/x-science-skills-validation.md` for current results and reproduction commands.
The older `x-science-bot-validation.md` report is historical direct-ingress evidence.

Proposal review selects the Discovery or Benchmark prompt and admission rules from
the approved proposal metadata. The eight-gate response schema, provider settings
and publication controller are shared; only the selected route policy reaches the
review model. Benchmark task generation preserves the General-format proposal;
Discovery preserves its six-block contract.
