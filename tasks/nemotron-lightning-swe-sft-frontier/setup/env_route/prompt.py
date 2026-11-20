"""The d153 proposer prompt: AutoEnvScaling's skills and episode shape without solver feedback.

AutoEnvScaling's episode instruction (``proposer/prompts.py`` at the pinned
fork commit) gives the proposer the solver's pass rate and most common
failure on the parent and points it at the solver's rollouts. Under decision
8 the route has no rollouts and the assignment names a parent and a
direction only, so this prompt keeps the paper's structure (the two skills,
then the episode instruction, then any host feedback) and leaves out every
solver field: the proposer reads the parent environment and the direction.
What the host checks is the route's admission: AutoEnvScaling's validation,
then the d153 steps (offline verify, the canary rule, the 13 word rule
against both scored benchmarks, the d153 screens). There is no calibration
in the route (Work calibrates against its own policy) and no solver tool.

Every text here is the route's own; nothing Work writes reaches it.
"""
from __future__ import annotations

ASSIGNMENT = "assignment"
SKILLS = "skills"
PAST_ENVIRONMENTS = "past_environments"
MEMORY = "memory"
TOOLS = "tools"
FEEDBACK = "feedback"
LOGS = "logs"
OUTPUT_TASKS = "output/tasks"
PROMPT_SKILLS = ("create-task", "auto_env_scaling")

GOALS = {
    "simpler": ("Build a simpler variant that keeps the parent's core skill: fewer compounding steps, a clearer "
                "starting state, or more scaffolding, so that a solver that fails the parent sometimes succeeds."),
    "harder": ("Build a harder variant: a longer horizon or an additional skill on top of the parent's, so that a "
               "solver that succeeds on the parent sometimes fails."),
}

WORKSPACE = f"""\
Your working directory is the workspace:

* `{ASSIGNMENT}/`: this episode's assignment (ASSIGNMENT.md, assignment.json). Read only.
* `{SKILLS}/`: the skills above plus `harbor_domains/` for other domains. Read only.
* `{PAST_ENVIRONMENTS}/<parent>/`: the parent environment as a complete Harbor task (instruction,
  environment, solution, tests).
* `{MEMORY}/`: your own notes. They persist across episodes; read them first and keep them useful.
* `{TOOLS}/`: your tools (on PATH). They persist across episodes; you may improve them.
* `{FEEDBACK}/`: the host's admission results when you are revising a submission. Read only.
* `{LOGS}/`: reports written by the checking tools.
* `{OUTPUT_TASKS}/`: where your new environment goes.

There are no solver rollouts in this workspace: you work from the parent environment and the
direction. The host's admission checks run on the host and in sandboxes of a separate account
that the credentials in this sandbox cannot reach; what they check is described below.
"""


def render_assignment(chain_id, revision, parent, direction):
    return (f"# Assignment {chain_id} r{revision}\n\n"
            f"* Parent environment: `{parent}` (`{PAST_ENVIRONMENTS}/{parent}/`)\n"
            f"* Direction: **{direction}**. {GOALS[direction]}\n")


def assignment_json(chain_id, revision, parent, direction):
    return {"assignment_id": f"{chain_id}-r{revision}", "parent_task_id": parent, "direction": direction}


def episode_instruction(chain_id, revision, parent, direction, *, hours, reference_min=1.0, empty_max=0.5,
                        web_tools=False):
    tools = [f"* `aes-validate <task_dir>`: builds the environment in a child container, runs your reference "
             f"solution (it must score at least {reference_min:g}) and an empty solution (it must score below "
             f"{empty_max:g}). Run it before you submit."]
    if web_tools:
        tools.append('* `web_search "<query>"` and `web_fetch <url>`: search the web for real problems, documentation '
                     "and data, then read the pages you rely on. Benchmark pages are blocked.")
    tools.append("* The `harbor` CLI (`harbor task init`, `harbor run`, `harbor check`) and a normal Linux shell.")
    tool_text = "\n".join(tools)
    return f"""\
# Your task

You are the environment proposer. In this episode you build ONE new training environment for a
solver, as a complete Harbor task: an instruction, an execution environment, a reference solution,
and tests. The solver will see only the instruction and work inside the environment's container;
the reference solution and tests stay hidden from it. Its reward is the fraction of the tests it
passes.

## Assignment

{render_assignment(chain_id, revision, parent, direction)}
## Workspace

{WORKSPACE}
## How to work

1. Read `{MEMORY}/`, then the parent environment in `{PAST_ENVIRONMENTS}/{parent}/`: its instruction,
   how its environment is built, what its tests check and how its reference solution works.
2. Decide what to build, following the direction. Cover the parent's skill in a new way, not a copy
   of the parent.
3. Build the environment with the `create-task` skill: scaffold with `harbor task init`, write the
   files, and build and test the environment in child containers. Revise it until the tests behave
   as intended.
4. Check it with the tools below, record what you learned in `{MEMORY}/`, and finish.

You decide what to build and when the environment is finished. There is no turn limit; the episode
has a budget of {hours:g} hours.

## What the host checks after you finish

Validation: the environment builds; the reference solution receives full reward (at least
{reference_min:g}); an empty solution receives less than {empty_max:g}; and the task passes Harbor's task
review (`harbor check`) against the Terminal-Bench rubric, which asks, for example, whether the tests
match the instruction and whether they can be passed without solving the task.

Then: no line of any file may mention a canary marker except a leading canary
comment block, which the host removes; the instruction may not share a run of 13 words with a task
of Terminal-Bench 2.1 or SWE-bench Verified; and no file may name an instance of those benchmarks,
their 12 SWE-bench repositories or their benchmark texts. Last, the host builds and pushes the
environment's image and runs the reference and empty solutions again on that image with no network
at all, so the tests and everything they need must be in the image. Environments that fail come
back to you with the host's feedback for revision.

## Requirements

* Deterministic and self contained. The image build has network access, so install everything the
  task and the tests need in `environment/Dockerfile`. Solving and grading run without network:
  nothing may be downloaded then, by the solver or by the tests. Never create reward variance with
  randomness, timing, or an underspecified instruction.
* Partial reward through tests that check meaningful milestones, not a checklist every attempt
  clears to the same score.
* Original. Do not copy tasks from Terminal-Bench, SWE-bench or other benchmarks.
* In the Dockerfile, create files with COPY from the build context rather than shell heredocs.

## Tools

{tool_text}

## Where to write

Write the finished task to `{OUTPUT_TASKS}/<task-name>/`, with `task.toml`, `instruction.md`,
`environment/Dockerfile`, `solution/solve.sh` and `tests/test.sh` directly inside it. If `harbor task
init` creates a nested directory, move its contents up. Produce exactly one task. Do not modify
`{ASSIGNMENT}/`, `{SKILLS}/` or `{PAST_ENVIRONMENTS}/`.
"""


def revision_section(feedback, revision, max_revisions, previous_task=None):
    where = (f"Your previous submission is at `{OUTPUT_TASKS}/{previous_task}/`; revise it in place and keep it "
             f"the only task under that directory.\n\n" if previous_task else "")
    return (f"# Revision {revision} of {max_revisions}\n\n"
            f"The host ran its admission checks on your previous submission, or asks for a new direction. Its "
            f"notes follow (also saved in `{FEEDBACK}/FEEDBACK.md`). Revise the environment, check it again, and "
            f"submit.\n\n{where}{feedback.strip()}\n")


def build_prompt(skills, chain_id, revision, parent, direction, *, hours, feedback=None, max_revisions=2,
                 previous_task=None, reference_min=1.0, empty_max=0.5, web_tools=False):
    by_name = dict(skills)
    parts = [f"# Skill: {name}\n\n{by_name[name].strip()}\n" for name in PROMPT_SKILLS if name in by_name]
    parts.append(episode_instruction(chain_id, revision, parent, direction, hours=hours, reference_min=reference_min,
                                     empty_max=empty_max, web_tools=web_tools))
    if feedback:
        parts.append(revision_section(feedback, revision or 1, max_revisions, previous_task))
    return "\n---\n\n".join(parts)


def direction_feedback(direction):
    """The route's note for a revision Work asked for: the direction alone."""
    return f"A new variant is requested in the direction **{direction}**. {GOALS[direction]}\n"


def admission_feedback(public_report):
    """The route's note for a revision after a failed admission, from the route's own report fields."""
    lines = ["The host's admission refused the submission:", ""]
    for check in public_report.get("checks", []):
        if check.get("passed") or check.get("skipped"):
            continue
        name = check["name"]
        note = {
            "task_files": "the episode ended without a complete Harbor task in the output directory",
            "build": "the environment image did not build",
            "reference_solution": "the reference solution did not get full reward",
            "empty_solution": "a do nothing solution got half the reward or more",
            "contamination": "the instruction shares a run of 13 words with a held out benchmark task; rewrite it in "
                             "your own words",
            "rubric_review": "the task review failed these criteria: " + ", ".join(check.get("failed_criteria") or []),
            "canary": "a canary marker remains outside a leading comment block",
            "heldout_13_word": "the instruction shares a run of 13 words with a task of Terminal-Bench 2.1 or "
                               "SWE-bench Verified; rewrite it in your own words",
            "d153_screens": "files name a benchmark instance, repository or text: " +
                            ", ".join(sorted({f"{f['file']} ({f['rule']})" for f in check.get("findings", [])})),
            "offline_reference": "the reference solution fails without network; put every dependency in the image",
            "offline_empty": "without network a do nothing solution got half the reward or more",
            "image": "the environment's image could not be built or was refused by the image gate",
        }.get(name, name)
        reward = f" (reward {check['reward']:g})" if isinstance(check.get("reward"), (int, float)) else ""
        lines.append(f"* {name}: {note}{reward}")
    return "\n".join(lines) + "\n"
