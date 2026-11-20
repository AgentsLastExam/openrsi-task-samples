# RSI Skills

Internal skills and task-generation automation for OpenRSI-Index and OpenRSI-X.
This is the shared source repository for General and Science skills; RSI experiments
run in individual task repositories with their own RSI-Harness checkout. OpenRSI-X
bundles selected complete skill directories unchanged. Science-specific behavior
belongs in these shared skills, with explicit task-type conditions where needed;
synchronize changes from either repository before updating the pinned bundle.

For a new proposal, [install the collection and start with task-intake](#install-and-start-a-proposal).
For other stages, choose a skill below. For the hosted task-building service, see the
[automation guide](automation/README.md). For worker deployment and recovery,
see the [runner guide](runner/README.md).

## Choose a skill

| What you have | Skill | What it produces |
| --- | --- | --- |
| A new task idea | [task-intake](.agents/skills/task-intake/SKILL.md) | The task domain and whether it involves model training, then a hand-off to the matching proposal skill. |
| A source project and a research idea | [proposal-agent](.agents/skills/proposal-agent/SKILL.md) | An evidence-backed, contributor-approved proposal. |
| A scientific question within the shared intake boundary | [rsi-proposal-interview](.agents/skills/rsi-proposal-interview/SKILL.md) | One approved Science proposal: General-format Benchmark table or Discovery six-block contract. |
| An approved General proposal | [harbor-task-agent](.agents/skills/harbor-task-agent/SKILL.md) | A new self-contained Harbor task, with static checks and review. |
| An approved Science proposal with its embedded contract (or an existing separate contract) | [science-task-agent](.agents/skills/science-task-agent/SKILL.md) | A Science task, with static checks and independent review. |
| An existing task to improve, without an approved proposal (legacy) | [harbor-task-refiner](.agents/skills/harbor-task-refiner/SKILL.md) | A refined sibling task; the original remains unchanged. Legacy: not updated for current RSI-Harness features. |
| A complete task to validate on Linux Docker or supported macOS Docker Desktop | [harbor-task-validator](.agents/skills/harbor-task-validator/SKILL.md) | Environment acceptance and a real baseline Judge result under an approved resource budget. |
| A task and RSI-Harness ready for a supported local Docker experiment | [rsi-task-runner](.agents/skills/rsi-task-runner/SKILL.md) | A monitored Agent run, Judge results, and published run logs. |
| A complete task to validate through an LSF, Slurm, Kubernetes, PBS or PJM site profile | [cluster-harbor-task-validator](.agents/skills/cluster-harbor-task-validator/SKILL.md) | Environment, baseline Judge and budget acceptance on the selected cluster. |
| A task and RSI-Harness ready for a supported cluster experiment | [cluster-rsi-task-runner](.agents/skills/cluster-rsi-task-runner/SKILL.md) | A monitored cluster Agent run, Judge results, and published run logs. |
| Completed Harbor or RSI-Harness run artifacts | [trajectory-auditor](.agents/skills/trajectory-auditor/SKILL.md) | A read-only audit of execution health, task specification, and Agent integrity. |

The usual sequence is **intake → proposal → generation → validation → experiment → audit**.
Use the same `task-intake` above both proposal agents, including direct proposal
skill invocations with unanswered intake questions. It asks the domain first
(AI4AI or Science), then whether model training is involved. `Science` is recorded
as the canonical domain ID `AI4Sci`.

| Domain | Model training | Proposal skill | Discussion destination | Label |
| --- | --- | --- | --- | --- |
| AI4AI | Yes or No | `proposal-agent` | OpenRSI-Index / Task Ideas | `general task` |
| Science (`AI4Sci`) | Yes | `proposal-agent` | OpenRSI-Index / Task Ideas | `science task` |
| Science (`AI4Sci`) | No | `rsi-proposal-interview` | OpenRSI-X / Ideas | `science task` |

The domain controls the label independently of the pipeline. The destination bot
applies labels from the proposal's first two metadata rows. Science generation
uses `science-task-agent`; execution validation and research remain separate steps.
Refinement (legacy) is an alternative entry for existing tasks.


Generation does not prove a task can execute. Validation builds or pulls the
environment and tests the baseline Judge; it does not require a full research
Agent run. An experiment uses the runner for the selected backend. Auditing
reads completed evidence without rerunning the task.

For native macOS Docker Desktop, use the local pair only after the bundled
Harness's Mac guide and task-specific CPU-only, non-sandbox, split-WORKDIR
validation establish support. Run the Mac controller without sudo; its trusted
Linux-daemon helper and credential limits remain part of acceptance.

Select the validation/runner pair by execution backend. Linux Docker on an SSH
host uses `harbor-task-validator` and `rsi-task-runner`. An LSF, Slurm,
Kubernetes, PBS or PJM site profile uses `cluster-harbor-task-validator` and `cluster-rsi-task-runner`,
including single-node allocations. GPU count and remote access alone do not
select the cluster workflow. Honor the task's compute and isolation requirements;
installing both pairs does not make every task compatible with every backend.

## Install and start a proposal

Use the current collection together so that both proposal routes are available.
Cloning requires access to this repository and an authenticated Git client:

```bash
git clone https://github.com/OpenRSI-Foundation/RSI-Skills.git
cd RSI-Skills
```

Open this directory as your Agent's workspace. The collection is under
[.agents/skills](.agents/skills/); [.claude/skills](.claude/skills) is a
compatibility symlink to that same collection. Use an Agent that supports the
appropriate workspace skill directory. A clone alone does not install skills
globally or make them available in unrelated workspaces.

The collection includes these three sibling directories, plus the generation
and validation skills referenced by the Science interview:

```text
.agents/skills/
  task-intake/              # Shared two-question entry point
  proposal-agent/           # General proposal interview
  rsi-proposal-interview/   # Science proposal interview
  ...                      # Supporting skills; keep these too
```

For another workspace, copy the **entire `.agents/skills` collection**, including
all references and scripts, into that workspace's skill directory. Keep the
skills as siblings; do not copy just `SKILL.md`, just `task-intake`, or only one
proposal agent. The Science interview also depends on `science-task-agent`,
`harbor-task-agent`, `task-validation` and `harbor-task-validator`. General task
construction/refinement also installs `task-validation` for shared check code.
If skills are already installed,
review and update the existing collection together, preserving local changes;
do not overwrite unrelated skills. For an existing unmodified clone on `main`,
use `git pull --ff-only` to update, then refresh any copies used elsewhere.

The selected local Git worktree holds proposal files and session state; the
proposal helper runs from the installed skill collection.

Before starting, confirm the Agent can find `task-intake`, `proposal-agent` and
`rsi-proposal-interview` in the same collection. If its skill list is stale,
reload the workspace or start a new Agent session. Installation itself does
not start an interview or enable the hosted Discussion bot.

Send this **chat prompt**, not a shell command:

```text
$task-intake Help me turn this idea into a research proposal: <describe your idea>.
```

A source repository URL is optional at this entry point. The Agent asks the
domain (Science or AI4AI), waits for your answer, then asks whether the task
involves model training: deep-learning training or model-training-dominated work.
Ordinary scientific fitting, calibration and GPU use alone do not count.
It continues in the same conversation with
`rsi-proposal-interview` for Science answering No, or `proposal-agent` for
the other three combinations. It reuses answers you have already confirmed.
Invoking either proposal skill directly also checks these two answers first.

The selected skill interviews you and prepares a proposal for your confirmation.
Publication follows that skill's confirmation and submission procedure: Science
answering No goes to **OpenRSI-X / Ideas**; the other combinations go to
**OpenRSI-Index / Task Ideas**. The destination bot reads the recorded domain and
training answers for labeling and routing. This is an Agent interview entry,
not a GitHub Discussion form. Automatic review and task generation additionally
require the destination's service to be enabled; installing skills does not
deploy or enable that service.

## Use other skills

Once the relevant skill is available in the Agent's workspace, invoke it by
name and provide the input path or source project. These are prompts to the
Agent, not shell commands:

```text
$harbor-task-validator /absolute/path/to/task
```

```text
$rsi-task-runner Run /absolute/path/to/task with Codex, a 24-hour Agent time limit, and unlimited submissions.
```

```text
$trajectory-auditor /absolute/path/to/logs/runs/<run-id>
```

For authored Science tasks, both runners initiate the final trajectory audit and
[independent scientific re-verification](.agents/skills/rsi-task-runner/references/scientific-reverification.md)
before reporting the outcome. Re-verification uses Claim, Optimization or Mixed
checks and reports scientific findings separately from the unchanged Judge score.

Each skill owns its detailed procedure and approval boundaries. The validator
confirms the resource and repair budget before live validation. The runner
confirms the Agent time limit, submission policy, authentication, resources,
and log-publication destination before launch; it leaves RSI-Harness read-only.
A time limit is an upper bound, not a promise that the Agent will remain active
for that duration.

Validated, approved task repairs and standalone validation logs are committed
and pushed in separate commits. Validation logs stay under
`<repository>/validation/<YYYYMMDD>-<label>/`, separate from formal run logs.

Run logs normally stay in the task repository's `logs/runs/<run-id>/`. The runner
publishes snapshots to the confirmed upstream every 30 minutes through a host-side
helper, with a final upload after execution and active Judges stop. No Agent hook
is required. An explicit local-only request disables publication. Large trajectories use lossless file parts,
not truncation, compression, or Git LFS; the
[run workflow](.agents/skills/rsi-task-runner/references/run-workflow.md#7-publish-the-run-logs)
covers splitting, restoration, and publication blockers.

## RSI-Harness on clusters: build → validate → run

The portable Work/Judge workflow derived from BlueVela is split into the same
three stages as single-node tasks. Validation and execution support LSF, Slurm,
Kubernetes, PBS and PJM through an external site profile; the task remains
scheduler-neutral. PBS and PJM currently run one node per job.

| Stage | Skill | Result |
| --- | --- | --- |
| Build | [multi-node-harbor-task-agent](.agents/skills/multi-node-harbor-task-agent/SKILL.md) | Generate and statically review a task; `STATIC_READY` |
| Validate | [cluster-harbor-task-validator](.agents/skills/cluster-harbor-task-validator/SKILL.md) | Environment, baseline Judge and budget acceptance; push task/env source and separate validation logs |
| Run | [cluster-rsi-task-runner](.agents/skills/cluster-rsi-task-runner/SKILL.md) | Agent experiment with periodic and final trajectory publication |

```text
$multi-node-harbor-task-agent <approved proposal>
$cluster-harbor-task-validator ./task using /absolute/site.toml
$cluster-rsi-task-runner
```

These skills point to `harbor-task-agent` and `harbor-task-validator` for shared
rules. For task generation, install `harbor-task-agent` alongside the cluster
builder. For validation and execution, install the four-skill bundle below;
generated task repositories do not need the builder skills.

These are skill invocations, not shell commands. Existing tasks start at
validation; accepted tasks start at run. The runner discovers the co-located
task/Harness and reuses the accepted profile and validation evidence. A request
for one stage stops there; an authorized end-to-end request carries its scope
across stages without repeated approval.

For LSF, choose `adapter=bluevela` and `scheduler.kind=lsf`; for Slurm,
Kubernetes, PBS or PJM, use that scheduler name for both fields. The selected
Harness owns packaged profiles and site-specific setup. Reuse an existing
configured profile or complete a copy using the
[profile guide](.agents/skills/cluster-harbor-task-validator/references/site-profile.md)
and the selected Harness's cluster documentation.
There is no `--cluster lsf` alias, and cluster runs do not use local `--gpus`.
On a new or restricted site, start with the bundled read-only site check and the
[restricted-site settings](.agents/skills/cluster-harbor-task-validator/references/cluster-execution.md#restricted-sites-and-bounded-allocations).

Use native Oracle for a Slurm, Kubernetes, PBS or PJM topology supported by the bundled Harness;
check its exact version and `run --agent oracle --cluster <profile> --dry-run`
plan first, then validate a short baseline on the intended site's full topology.
For its limits, LSF/legacy alternatives and authorized upgrades, see
[cluster validation transport](.agents/skills/cluster-harbor-task-validator/references/cluster-execution.md#baseline-validation-transport).
A newer Skill alone does not add runtime support. Baseline validation does not
launch a research Agent; public model-access Science uses its fixed-submit override.

The cluster workflow uses the same budget, publication and lossless log handling
as the local workflow. It also requires exact scheduler termination evidence
before final upload; uploading logs does not establish experiment success.
See the [run workflow](.agents/skills/cluster-rsi-task-runner/references/run-workflow.md).
Harness and canonical site profiles stay read-only outside an authorized intake refresh.

The [bluevela-multi-node-harbor-task-agent](.agents/skills/bluevela-multi-node-harbor-task-agent/SKILL.md)
builder is retained. It ends after construction/static review and hands off to
the shared cluster validator and runner. Both LSF and Slurm use the three
portable skills above; separate Slurm-specific entry points are no longer needed.

Set `RSI_HARNESS_ROOT` to a checkout with the requested adapter for offline
planner tests. No live cluster allocation is needed for the test suite; offline
checks do not establish live baseline or cluster readiness.

## Published execution bundle and existing repositories

New task publications include these four complete directories under
`.agents/skills/`: `harbor-task-validator`, `rsi-task-runner`,
`cluster-harbor-task-validator`, and `cluster-rsi-task-runner`. They remain
separate skills, with their existing validation and run procedures. The bundle
also supplies the local validator's runner log splitter and the cluster
validator's shared validation reference. There is no additional routing skill
or approval step. The local runner reads Science acceptance guidance from the
co-installed `harbor-task-validator`; retain that pair when installing by hand.

Compatibility-refresh and Mac execution guidance live in focused reference
files rather than being repeated inside the workflows. Standalone skill
packages carry byte-identical copies of those shared references; regression
tests enforce parity with `harbor-task-validator/references/` as the source.

Every published task bundles a Public RSI-Harness source: the one bound to its
publication, or a newer one installed by the [task bundle refresh](automation/README.md#task-bundle-refresh). Check that bundled revision supports the selected adapter and
task contract before execution; the four skills do not replace the Harness or
configure a live cluster profile. Private generator/controller sources and
historical Harness logs are excluded from the bundle.

Already published repositories keep their task, validation records, logs,
results and `.rsi/` publication bindings. An ordinary Discussion event or
publication retry does not upgrade their bundle; the task bundle refresh does. For a runtime or task compatibility refresh, follow the existing
validator's [intake upgrade procedure](.agents/skills/harbor-task-validator/references/execution-validation.md#existing-task-compatibility-refresh).
For a skills-only upgrade, copy the complete missing cluster directories from a
pinned source, review existing copies instead of overwriting them, and record
backend routing and provenance. Preserve the task, research contract, history,
logs and original publication bindings; do not regenerate the task or reset its
Discussion lifecycle. Adding Skills alone does not upgrade Harness or establish
execution readiness. Validate affected inputs on the selected backend before
its first experiment, reusing qualifying evidence.

## From a Discussion to an experiment

1. Prepare a proposal through shared intake. General routes publish to
   OpenRSI-Index **Task Ideas**; Science answering No publishes to OpenRSI-X
   **Ideas**, with its matching contract.
2. When the destination bot is enabled and the Discussion is in its configured
   scope, a current review `Pass` automatically starts private task building.
   No initial `/task` command or extra confirmation is needed.
3. If the bot asks a contributor-owned research question, the Discussion author
   or a current organization Owner can reply with `/task <answer or correction>`.
   Agent-owned implementation work never requests contributor guidance.
4. After the private task repository is published, return to the original
   proposal session to upload its trajectory and Discussion record.
5. Follow the generated repository's README to validate the task and run an
   experiment using its bundled skills and read-only RSI-Harness.

The proposal-session trajectory and the experiment trajectory are different
artifacts. The hosted worker does not capture the local proposal session, and
creating a task repository does not execute the task.

For triggers, reset behavior, App permissions, State, and publication rules,
use the [automation guide](automation/README.md). Machine-specific credentials,
runner slots, deployment, and outage recovery belong in the
[runner guide](runner/README.md).

## Repository layout and maintenance

| Location | Purpose |
| --- | --- |
| [.agents/skills/](.agents/skills/) | Portable skill instructions, references, and helpers. |
| [automation/](automation/README.md) | Discussion controller, task publication, and their tests. |
| [.github/workflows/](.github/workflows/) | Hosted checks and Discussion worker/reset entry points. |
| [runner/](runner/README.md) | Self-hosted worker pool and deployment configuration. |
| [rubrics/](rubrics/) | Canonical private proposal-review rubric. |
| [tests/](tests/) | Skill and documentation contract checks. |

Repository automation and validation require Python 3.11+. Automation must pin
this repository by commit SHA. Generated task repositories receive the four
portable validation and runner skills plus the exact bound Public RSI-Harness source,
not the complete private skills or automation checkout.

[rubrics/task-proposal.md](rubrics/task-proposal.md) is the canonical source for
hosted Discussion review. Its
[portable proposal-agent copy](.agents/skills/proposal-agent/references/task-proposal-rubric.md)
and the canonical file must remain byte-identical; update both together.
