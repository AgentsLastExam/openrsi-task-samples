from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/discussion-task-worker.yml"
CLI = ROOT / "automation/discussion_task/cli.py"
SCHEMAS = ROOT / "automation/schemas"
OPENAI_SCHEMAS = SCHEMAS / "openai"
CODEX_CONFIG = ROOT / "automation/codex-home/config.toml"

CHECKOUT = "actions/checkout@fbc6f3992d24b796d5a048ff273f7fcc4a7b6c09"
APP_TOKEN = (
    "actions/create-github-app-token@"
    "bcd2ba49218906704ab6c1aa796996da409d3eb1"
)
CODEX = "./trusted/skills/automation/actions/codex-chatgpt"
SETUP_UV = "astral-sh/setup-uv@1c37ad07a6a961277cf70c0d37d6f313000f5884"
AGENT_PUBLIC_COMMIT = "${{ steps.public-revision.outputs.public_commit }}"
PUBLISHER_PUBLIC_COMMIT = "${{ needs.agent.outputs.public_commit }}"
DISPATCH_BOT = (
    "${{ format('{0}[bot]', steps.prepare-discussion-token.outputs.app-slug) }}"
)

CODEX_JOBS = ("agent",)
STAGE_JOBS = ("agent", "publisher")

GENERATION_ENABLED = (
    "steps.event.outputs.dry_run != 'true' && "
    "(steps.prepare.outputs.mode == 'GENERATE' || "
    "(steps.assumptions.outputs.status == 'READY' && "
    "steps.assumptions.outputs.phase == 'CONFIRMED' && "
    "steps.assumptions.outputs.auto_bound == 'true'))"
)
AUTO_BOUND_GENERATION = (
    "steps.event.outputs.dry_run != 'true' && "
    "steps.assumptions.outputs.status == 'READY' && "
    "steps.assumptions.outputs.phase == 'CONFIRMED' && "
    "steps.assumptions.outputs.auto_bound == 'true'"
)
CONTINUOUS_GENERATION_SETUP = (
    "steps.event.outputs.dry_run != 'true' && "
    "(steps.prepare.outputs.mode == 'ASSUME' || "
    "steps.prepare.outputs.mode == 'REVISE' || "
    "steps.prepare.outputs.mode == 'GENERATE')"
)


def fresh_only(condition: str) -> str:
    return f"steps.recovery.outputs.restored != 'true' && ({condition})"


def load_workflow() -> tuple[dict[str, Any], str]:
    raw = WORKFLOW.read_text(encoding="utf-8")
    loaded = yaml.load(raw, Loader=yaml.BaseLoader)
    assert isinstance(loaded, dict)
    return loaded, raw


def steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    value = job.get("steps")
    assert isinstance(value, list)
    assert all(isinstance(step, dict) for step in value)
    return value


def step_named(job: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [step for step in steps(job) if step.get("name") == name]
    assert len(matches) == 1, name
    return matches[0]


def step_index(job: dict[str, Any], name: str) -> int:
    return steps(job).index(step_named(job, name))


def action_steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        step
        for job in workflow["jobs"].values()
        for step in steps(job)
        if "uses" in step
    ]


def codex_steps(workflow: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [
        (job_name, step)
        for job_name, job in workflow["jobs"].items()
        for step in steps(job)
        if step.get("uses") == CODEX
    ]


def token_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in steps(job) if step.get("uses") == APP_TOKEN]


def test_private_triggers_inputs_concurrency_and_least_privilege() -> None:
    workflow, raw = load_workflow()
    triggers = workflow["on"]
    assert triggers["repository_dispatch"]["types"] == ["discussion_task_command", "discussion_proposal_review"]
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {
        "source_repository",
        "source_discussion_number",
        "source_discussion_node_id",
        "triggering_comment_node_id",
        "dry_run",
    }
    assert inputs["source_discussion_number"]["required"] == "true"
    assert inputs["source_discussion_node_id"]["required"] == "true"
    assert inputs["triggering_comment_node_id"]["required"] == "true"
    assert inputs["dry_run"] == {
        "description": "Skip every persistent or public mutation",
        "required": "true",
        "type": "boolean",
        "default": "true",
    }

    concurrency = workflow["concurrency"]
    assert "github.event.client_payload.discussion_node_id" in concurrency["group"]
    assert "inputs.source_discussion_node_id" in concurrency["group"]
    assert concurrency["cancel-in-progress"] == "${{ github.event.action == 'discussion_proposal_review' }}"
    assert "'review' || 'task'" in concurrency["group"]
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]) == {"agent", "proposal_review", "proposal_handoff", "publisher"}
    assert workflow["jobs"]["agent"]["runs-on"] == [
        "self-hosted",
        "Linux",
        "X64",
        "rsi-task-worker",
        "rsi-task-run-${{ github.run_id }}-${{ github.run_attempt }}",
    ]
    selector = workflow["jobs"]["publisher"]["runs-on"]
    assert "source_repository" not in selector  # Index publications use the AWS controls too
    assert "vars.RSI_X_CONTROL_RUNNER_ENABLED == 'true'" in selector
    assert '\'"ubuntu-24.04"\'' in selector
    assert all(job.get("permissions") == {"contents": "read"} for job in workflow["jobs"].values())
    assert "pull_request_target" not in raw
    assert "workflow_run" not in raw


def test_job_environment_uses_only_server_available_contexts() -> None:
    # GitHub evaluates job env before a runner is assigned. YAML parsing alone
    # accepts runner.temp here, but GitHub rejects the entire workflow.
    allowed = {"github", "inputs", "matrix", "needs", "secrets", "strategy", "vars"}
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        for job_name, job in workflow["jobs"].items():
            for name, value in job.get("env", {}).items():
                for expression in re.findall(r"\$\{\{(.*?)\}\}", value):
                    contexts = set(re.findall(r"(?<![\w.])([A-Za-z_]\w*)\.", expression))
                    assert contexts <= allowed, (path.name, job_name, name, contexts - allowed)


def test_trigger_kind_dispatch_normalizes_only_exact_legacy_payload_to_comment() -> None:
    workflow, _ = load_workflow()
    validate = step_named(workflow["jobs"]["agent"], "Validate dispatch payload")
    script = validate["run"]

    assert 'legacy_required = {' in script
    assert 'required = legacy_required | {"trigger_kind"}' in script
    assert 'if set(payload) == legacy_required:' in script
    assert 'trigger_kind = "comment"' in script
    assert 'elif set(payload) == required:' in script
    assert 'trigger_kind = payload["trigger_kind"]' in script
    assert 'trigger_kind not in {"comment", "proposal_pass"}' in script
    assert '"trigger_kind": trigger_kind' in script


def test_controller_cli_receives_only_explicit_paths() -> None:
    workflow, _ = load_workflow()
    tree = ast.parse(CLI.read_text(encoding="utf-8"))
    path_options = {
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_argument"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
        and any(
            keyword.arg == "metavar"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == "PATH"
            for keyword in node.keywords
        )
    }
    assert {"--state", "--preparation-out", "--binding", "--reservation"} <= path_options
    unsafe: list[tuple[str, str, str]] = []
    variable_roots: set[str] = set()
    inspected_paths = 0

    for job_name, job in workflow["jobs"].items():
        for step in steps(job):
            run = step.get("run", "")
            for line in run.splitlines():
                for match in re.finditer(
                    r"(?:^|[\s(])(--[a-z0-9-]+)\s+([^;\s)]+)", line
                ):
                    if match.group(1) not in path_options:
                        continue
                    inspected_paths += 1
                    value = match.group(2).rstrip("\\")
                    variable = re.match(
                        r'''["']?\$\{?([A-Za-z_][A-Za-z0-9_]*)''', value
                    )
                    if variable is not None:
                        variable_roots.add(variable.group(1))
                    elif not value.startswith(("/", '"/', "'/")):
                        unsafe.append((job_name, step.get("name", ""), line.strip()))

    assert len(path_options) >= 30
    assert inspected_paths >= 60
    assert unsafe == []
    assert variable_roots == {
        "GITHUB_WORKSPACE",
        "RSI_CONTROLLER_ROOT",
        "RSI_GENERATION_RESULT_PATH",
        "RSI_INITIAL_REVIEW_PATH",
        "RSI_PUBLISH_ROOT",
        "RSI_REREVIEW_PATH",
            "RSI_VALIDATION_REPORT_PATH",
            "artifact",
            "binding",
        }
    assert (
        'binding="$GITHUB_WORKSPACE/trusted/state/controller/publication-binding.json"'
        in WORKFLOW.read_text(encoding="utf-8")
    )


def test_agent_posts_non_blocking_progress_for_each_public_phase() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    token = step_named(agent, "Create reply Discussion App token")
    prepare_token = step_named(agent, "Create prepare Discussion App token")
    prepare = step_named(agent, "Authoritative controller prepare")
    initial = step_named(agent, "Post initial task progress")
    generation = step_named(agent, "Post task generation progress")
    validation = step_named(agent, "Post task validation progress")
    final = step_named(agent, "Update task progress after agent")

    assert token["if"] == (
        "always() && steps.event.outcome == 'success' && "
        "steps.event.outputs.dry_run != 'true' && steps.prepare.outcome == 'success'"
    )
    assert initial["id"] == "progress-start"
    assert initial["continue-on-error"] == "true"
    assert initial["if"] == fresh_only(CONTINUOUS_GENERATION_SETUP)
    assert initial["env"]["RSI_DISCUSSION_APP_TOKEN"] == (
        "${{ steps.prepare-discussion-token.outputs.token }}"
    )
    assert "--kind progress" in initial["run"]
    assert '--progress "$phase"' in initial["run"]
    assert "ASSUME|REVISE) phase=assumptions" in initial["run"]
    assert "GENERATE) phase=generation" in initial["run"]
    assert step_index(agent, "Authoritative controller prepare") < step_index(
        agent, "Post initial task progress"
    )
    public_checkout = step_named(agent, "Checkout immutable Public Harness evidence")
    assert steps(agent).index(prepare_token) < steps(agent).index(public_checkout)
    assert steps(agent).index(prepare) < steps(agent).index(public_checkout)
    assert steps(agent).index(initial) < steps(agent).index(public_checkout)
    assert 'mkdir -p "$GITHUB_WORKSPACE/agent-workspace/run"' in prepare["run"]
    assert step_index(agent, "Post initial task progress") < step_index(
        agent, "Run assumption review"
    )
    assert step_index(agent, "Post initial task progress") < step_index(
        agent, "Run initial generation"
    )

    assert generation["continue-on-error"] == "true"
    assert generation["if"] == fresh_only(AUTO_BOUND_GENERATION)
    assert "--progress generation" in generation["run"]
    assert step_index(agent, "Apply assumption result") < step_index(
        agent, "Post task generation progress"
    )
    assert step_index(agent, "Post task generation progress") < step_index(
        agent, "Run initial generation"
    )

    assert validation["continue-on-error"] == "true"
    assert validation["if"] == fresh_only(
        f"{GENERATION_ENABLED} && steps.generation-zero.outputs.status == 'READY'"
    )
    assert "--progress validation" in validation["run"]
    assert step_index(agent, "Parse initial generation result") < step_index(
        agent, "Post task validation progress"
    )
    assert step_index(agent, "Post task validation progress") < step_index(
        agent, "Validate initial generated edit"
    )

    assert final["if"] == (
        "always() && steps.event.outputs.dry_run != 'true' && "
        "(steps.reply-discussion-token.outcome == 'success' || "
        "steps.failure-discussion-token.outcome == 'success')"
    )
    assert final["continue-on-error"] == "true"
    assert final["env"]["RSI_JOB_STATUS"] == "${{ job.status }}"
    for phase in ("failed", "publication"):
        assert f"phase={phase}" in final["run"]
    for terminal in ("blocked", "internal", "stale", "status", "ready"):
        assert f"phase={terminal}" not in final["run"]
    assert "phase=waiting" not in final["run"]
    assert step_index(agent, "Post authoritative status reply") < step_index(
        agent, "Update task progress after agent"
    )
    assert step_index(agent, "Export protected worker outputs") < step_index(
        agent, "Update task progress after agent"
    )
    for step in (initial, generation, validation, final):
        assert (
            '--preparation "$GITHUB_WORKSPACE/agent-workspace/run/preparation.json"'
            in step["run"]
        )


@pytest.mark.parametrize(
    "failed_step,result_file",
    [
        ("assumptions", "assumptions-result.json"),
        ("generation-zero", "generation-zero.json"),
        ("initial-review", "initial-review.json"),
        ("generation-one", "generation-one.json"),
        ("rereview", "rereview.json"),
        ("generation-two", "generation-two.json"),
        ("stage-state", None),
        ("prepare", None),
    ],
)
def test_failure_progress_selects_only_the_failed_steps_protected_agent_report(
    tmp_path: Path, failed_step: str, result_file: str | None,
) -> None:
    workflow, _ = load_workflow()
    step = step_named(workflow["jobs"]["agent"], "Update task progress after agent")
    controller = tmp_path / "controller"
    controller.mkdir()
    for name in (
        "assumptions-result.json", "generation-zero.json", "initial-review.json",
        "generation-one.json", "rereview.json", "generation-two.json",
    ):
        (controller / name).write_text('{"public_blocker":"Agent explanation"}')
    env = {
        **os.environ,
        "GITHUB_WORKSPACE": str(tmp_path),
        "RSI_CONTROLLER_ROOT": str(controller),
        "EXPECTED_PREPARATION_SHA256": "a" * 64,
        "RSI_JOB_STATUS": "failure",
        "RSI_GENERATION_RESULT": "",
    }
    for name, expression in step["env"].items():
        match = re.fullmatch(r"\$\{\{ steps\.([\w-]+)\.outcome \}\}", expression)
        if match:
            env[name] = "failure" if match[1] == failed_step else "success"
    completed = subprocess.run(
        ["bash", "-c", 'python3() { printf "%s\\0" "$@"; }\n' + step["run"]],
        env=env, capture_output=True, check=True,
    )
    argv = completed.stdout.decode().rstrip("\0").split("\0")
    assert argv[:3] == ["-m", "automation.discussion_task", "post-failure"]
    assert "--preparation" not in argv
    assert argv[argv.index("--workflow-error") + 1] == str(controller / "workflow-error.json")
    if failed_step == "prepare":
        assert argv[argv.index("--failed-step") + 1] == "Authoritative controller prepare"
    if result_file is None:
        assert "--agent-result" not in argv
    else:
        assert argv[argv.index("--agent-result") + 1] == str(controller / result_file)


def test_ready_assumptions_install_private_contract_and_share_generation_gate() -> None:
    workflow, raw = load_workflow()
    agent = workflow["jobs"]["agent"]
    apply_assumptions = step_named(agent, "Apply assumption result")
    install = step_named(agent, "Install auto-bound generation contract")

    assert (
        "stream.write(f\"status={value['status']}\\n\")"
        in apply_assumptions["run"]
    )
    assert (
        "stream.write(f\"phase={value['phase']}\\n\")"
        in apply_assumptions["run"]
    )
    assert (
        "stream.write(f\"auto_bound={'true' if value['auto_bound'] else 'false'}\\n\")"
        in apply_assumptions["run"]
    )
    assert install["if"] == fresh_only(AUTO_BOUND_GENERATION)
    assert step_index(agent, "Apply assumption result") < step_index(
        agent, "Install auto-bound generation contract"
    )
    assert step_index(agent, "Install auto-bound generation contract") < step_index(
        agent, "Open generation output slot"
    )
    assert '"$GITHUB_WORKSPACE/trusted/state/agent/confirmation.md"' in install["run"]
    assert '"$GITHUB_WORKSPACE/agent-workspace/run/confirmation.md"' in install["run"]
    assert '"$GITHUB_WORKSPACE/trusted/state/agent/handoff.md"' in install["run"]
    assert '"$GITHUB_WORKSPACE/agent-workspace/run/handoff.md"' in install["run"]
    assert "assumptions-result-binding.json" not in install["run"]

    generation_steps = steps(agent)[
        step_index(agent, "Open generation output slot") :
        step_index(agent, "Apply generation result") + 1
    ]
    assert generation_steps
    for step in generation_steps:
        assert GENERATION_ENABLED in step.get("if", ""), step["name"]

    assert not [
        step
        for step in steps(agent)
        if "post-reply" in step.get("run", "")
        and "--kind assumption-review" in step.get("run", "")
    ]
    assert "--kind assumption-review" not in raw


def test_proposal_pass_ready_assumptions_post_accepted_and_generate_without_task_command() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    token = step_named(agent, "Create accepted Discussion App token")
    accepted = step_named(agent, "Post accepted assumptions reply")
    generation = step_named(agent, "Post task generation progress")
    first_agent = step_named(agent, "Run initial generation")

    assert token["uses"] == APP_TOKEN
    assert token["if"] == fresh_only(AUTO_BOUND_GENERATION)
    assert token["continue-on-error"] == "true"
    assert token["with"] == {
        "client-id": "${{ vars.RSI_DISPATCH_APP_CLIENT_ID }}",
        "private-key": "${{ secrets.RSI_DISPATCH_APP_PRIVATE_KEY }}",
        "owner": "OpenRSI-Foundation",
        "repositories": "${{ env.RSI_SOURCE_NAME }}",
        "permission-discussions": "write",
        "permission-members": "read",
    }
    assert accepted["if"] == fresh_only(
        f"{AUTO_BOUND_GENERATION} && "
        "steps.accepted-discussion-token.outcome == 'success'"
    )
    assert accepted["continue-on-error"] == "true"
    assert accepted["env"]["RSI_DISCUSSION_APP_TOKEN"] == (
        "${{ steps.accepted-discussion-token.outputs.token }}"
    )
    assert accepted["env"]["RSI_DISCUSSION_BOT_LOGIN"] == (
        "${{ steps.accepted-discussion-token.outputs.app-slug }}"
    )
    assert "--kind accepted" in accepted["run"]
    assert step_index(agent, "Apply assumption result") < step_index(
        agent, "Create accepted Discussion App token"
    )
    assert step_index(agent, "Create accepted Discussion App token") < step_index(
        agent, "Post accepted assumptions reply"
    )
    assert step_index(agent, "Post accepted assumptions reply") < step_index(
        agent, "Post task generation progress"
    )
    assert step_index(agent, "Post accepted assumptions reply") < step_index(
        agent, "Run initial generation"
    )
    assert generation["if"] == fresh_only(AUTO_BOUND_GENERATION)
    assert "accepted" not in generation["if"]
    assert first_agent["if"] == fresh_only(GENERATION_ENABLED)
    assert "accepted" not in first_agent["if"]
    for condition in (token["if"], accepted["if"], generation["if"], first_agent["if"]):
        assert "/task" not in condition
        assert "github.event.comment" not in condition
    validate_dispatch = step_named(agent, "Validate dispatch payload")["run"]
    assert 'trigger_kind not in {"comment", "proposal_pass"}' in validate_dispatch


def test_accepted_reply_is_optional_during_generation_but_gates_final_publication() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    publisher = workflow["jobs"]["publisher"]
    generation_retry = step_named(
        agent, "Retry accepted assumptions reply after generation"
    )
    publication_retry = step_named(
        publisher, "Retry accepted assumptions reply after publication"
    )

    assert generation_retry["continue-on-error"] == "true"
    assert "steps.completed.outputs.apply_result == 'PASS'" in generation_retry["if"]
    assert "REVIEWED_WITH_FINAL_CORRECTIONS" in generation_retry["if"]
    assert "steps.reply-discussion-token.outcome == 'success'" in generation_retry["if"]
    assert generation_retry["env"]["RSI_DISCUSSION_APP_TOKEN"] == (
        "${{ steps.reply-discussion-token.outputs.token }}"
    )
    assert "--kind accepted" in generation_retry["run"]
    assert step_index(agent, "Apply generation result") < step_index(
        agent, "Retry accepted assumptions reply after generation"
    )

    assert publication_retry.get("continue-on-error", "false") == "false"
    assert "steps.publication.outputs.action == 'REPLY'" in publication_retry["if"]
    assert "steps.final-state-push.outcome == 'success'" in publication_retry["if"]
    assert "steps.publication-reply-discussion-token.outcome == 'success'" in (
        publication_retry["if"]
    )
    assert publication_retry["env"]["RSI_DISCUSSION_APP_TOKEN"] == (
        "${{ steps.publication-reply-discussion-token.outputs.token }}"
    )
    assert "--kind accepted" in publication_retry["run"]
    assert step_index(
        publisher, "Retry accepted assumptions reply after publication"
    ) < step_index(publisher, "Post authoritative publication reply")


def test_publication_reply_is_not_hidden_by_a_generic_terminal_progress_reply() -> None:
    workflow, _ = load_workflow()
    publisher = workflow["jobs"]["publisher"]
    names = {step.get("name") for step in steps(publisher)}
    assert "Post authoritative publication reply" in names
    assert "Create final progress Discussion App token" not in names
    assert "Update task progress after publication" not in names


def test_only_reviewed_actions_are_used_and_public_is_immutable_evidence() -> None:
    workflow, raw = load_workflow()
    actions = action_steps(workflow)
    assert actions
    assert {step["uses"] for step in actions} == {
        CHECKOUT,
        APP_TOKEN,
        CODEX,
        SETUP_UV,
    }
    assert "openai/codex-action" not in raw
    assert "@v" not in raw
    assert "upload-artifact" not in raw
    assert "download-artifact" not in raw

    public_checkouts = {
        job_name: step_named(workflow["jobs"][job_name], "Checkout immutable Public Harness evidence")
        for job_name in STAGE_JOBS
    }
    assert public_checkouts["agent"]["with"]["ref"] == AGENT_PUBLIC_COMMIT
    assert public_checkouts["publisher"]["with"]["ref"] == PUBLISHER_PUBLIC_COMMIT
    for checkout in public_checkouts.values():
        assert checkout["with"]["persist-credentials"] == "false"
        assert checkout["with"]["path"] == "trusted/public"

    assert "trusted/public/RSI-Harness" in raw
    assert "discussion_task_dispatch.py" not in raw
    assert "discussion-task-dispatch.yml" not in raw
    assert "trusted/public/checks/" not in raw


@pytest.mark.parametrize("job_name", STAGE_JOBS)
def test_validation_dependencies_precede_credentials_models_and_all_validators(job_name: str) -> None:
    workflow, _ = load_workflow()
    job = workflow["jobs"][job_name]
    prepare = step_named(job, "Ensure trusted validation dependencies")
    # Restored work and publisher-only reruns also need their own dependencies.
    assert "if" not in prepare
    assert "continue-on-error" not in prepare
    position = steps(job).index(prepare)
    assert step_index(job, "Checkout private Skills") < position
    if job_name == "agent":
        assert step_index(job, "Validate dispatch payload") < position
        assert position < step_index(job, "Authoritative controller prepare")
    validators = []
    for index, step in enumerate(steps(job)):
        if step.get("uses") in (APP_TOKEN, CODEX):
            assert position < index
        if "pipeline.py validate" in step.get("run", ""):
            assert position < index
            assert "python3 trusted/skills/automation/discussion_task/pipeline.py validate" in step["run"]
            validators.append(step)
    assert len(validators) == (3 if job_name == "agent" else 1)


@pytest.mark.parametrize("job_name", STAGE_JOBS)
@pytest.mark.parametrize(
    "scenario,exit_code,expected_calls",
    [
        ("available", 0, ["import", "import"]),
        ("missing", 0, ["import", "update", "install", "import"]),
        ("update-fails", 41, ["import", "update"]),
        ("install-fails", 42, ["import", "update", "install"]),
        ("still-missing", 1, ["import", "update", "install", "import"]),
    ],
)
def test_validation_dependency_bootstrap_handles_missing_yaml_and_install_failures(
    tmp_path: Path, job_name: str, scenario: str, exit_code: int,
    expected_calls: list[str],
) -> None:
    workflow, _ = load_workflow()
    prepare = step_named(workflow["jobs"][job_name], "Ensure trusted validation dependencies")
    calls = tmp_path / "dependency-calls"
    # Execute the actual workflow shell without accessing apt or host packages.
    commands = r'''
    python3() {
      test "$#" = 2 && test "$1" = -c && test "$2" = 'import yaml' || return 90
      printf 'import\n' >> "$CALLS"
      test "$YAML_AVAILABLE" = 1
    }
    sudo() {
      case "$*" in
        'apt-get update')
          printf 'update\n' >> "$CALLS"
          if test "$SCENARIO" = update-fails; then return 41; fi
          ;;
        'apt-get install --no-install-recommends -y python3-yaml')
          printf 'install\n' >> "$CALLS"
          if test "$SCENARIO" = install-fails; then return 42; fi
          if test "$SCENARIO" != still-missing; then YAML_AVAILABLE=1; fi
          ;;
        *) return 91 ;;
      esac
    }
    '''
    result = subprocess.run(
        ["bash", "-c", commands + prepare["run"]],
        env={
            "PATH": os.defpath, "CALLS": str(calls), "SCENARIO": scenario,
            "YAML_AVAILABLE": "1" if scenario == "available" else "0",
        },
        capture_output=True, text=True, check=False, timeout=10,
    )
    assert result.returncode == exit_code, result.stderr
    assert calls.read_text().splitlines() == expected_calls


def test_jobs_prepare_pinned_harness_environment_before_compiler_validation() -> None:
    workflow, _ = load_workflow()
    validation_steps = {
        "agent": "Validate initial generated edit",
        "publisher": "Run private static and compiler validation",
    }

    for job_name, validation_name in validation_steps.items():
        job = workflow["jobs"][job_name]
        install = step_named(job, "Install uv from GitHub for pinned RSI-Harness")
        prepare = step_named(job, "Prepare pinned RSI-Harness compiler environment")

        expected_install = {
            "name": "Install uv from GitHub for pinned RSI-Harness",
            "uses": SETUP_UV,
            "with": {"version": "0.6.5", "enable-cache": "false"},
        }
        if job_name == "agent":
            expected_install["if"] = fresh_only(CONTINUOUS_GENERATION_SETUP)
        assert install == expected_install
        expected_root = (
            "${{ github.workspace }}/agent-workspace/public-evidence/RSI-Harness"
            if job_name == "agent"
            else "${{ github.workspace }}/trusted/public/RSI-Harness"
        )
        expected_project = (
            "agent-workspace/public-evidence/RSI-Harness"
            if job_name == "agent"
            else "trusted/public/RSI-Harness"
        )
        if job_name == "agent":
            assert prepare["if"] == fresh_only(CONTINUOUS_GENERATION_SETUP)
        assert prepare["env"] == {
            "UV_PROJECT_ENVIRONMENT": f"{expected_root}/.venv",
            "UV_LINK_MODE": "copy",
        }
        assert "uv sync --frozen --no-dev --python 3.12" in prepare["run"]
        assert f"--project {expected_project}" in prepare["run"]
        assert step_index(job, "Revoke Public read token") < step_index(
            job, "Install uv from GitHub for pinned RSI-Harness"
        )
        assert step_index(job, "Install uv from GitHub for pinned RSI-Harness") < step_index(
            job, "Prepare pinned RSI-Harness compiler environment"
        )
        assert step_index(
            job, "Prepare pinned RSI-Harness compiler environment"
        ) < step_index(job, validation_name)


def test_publisher_packages_a_tracked_read_only_public_harness_snapshot() -> None:
    workflow, _ = load_workflow()
    publisher = workflow["jobs"]["publisher"]
    stage = step_named(
        publisher, "Stage immutable Public Harness source for publication"
    )

    assert stage["env"] == {
        "RSI_PUBLIC_COMMIT": "${{ steps.public-revision.outputs.public_commit }}"
    }
    assert "git -C trusted/public archive" in stage["run"]
    assert '"$RSI_PUBLIC_COMMIT" RSI-Harness' in stage["run"]
    assert "trusted/public-source" in stage["run"]
    assert "chmod -R a-w trusted/public-source" in stage["run"]
    assert step_index(publisher, "Verify resolved Public commit") < step_index(
        publisher, "Stage immutable Public Harness source for publication"
    )
    assert step_index(
        publisher, "Stage immutable Public Harness source for publication"
    ) < step_index(publisher, "Prepare pinned RSI-Harness compiler environment")


def test_agent_gets_immutable_harness_evidence_inside_both_sandboxes() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    stage = step_named(agent, "Stage immutable Public Harness evidence for Agent")
    prepare = step_named(agent, "Prepare pinned RSI-Harness compiler environment")
    isolate = step_named(agent, "Build isolated Agent workspace")
    preflight = step_named(agent, "Verify isolated Agent runtime permissions")

    assert stage["if"] == fresh_only(CONTINUOUS_GENERATION_SETUP)
    assert "trusted/public/RSI-Harness" in stage["run"]
    assert "agent-workspace/public-evidence/RSI-Harness" in stage["run"]
    assert "cp -a" in stage["run"]
    assert "test ! -e" in stage["run"]
    assert step_index(agent, "Revoke Public read token") < step_index(
        agent, "Stage immutable Public Harness evidence for Agent"
    )
    assert step_index(
        agent, "Stage immutable Public Harness evidence for Agent"
    ) < step_index(agent, "Prepare pinned RSI-Harness compiler environment")

    evidence_root = "${{ github.workspace }}/agent-workspace/public-evidence/RSI-Harness"
    assert prepare["if"] == stage["if"]
    assert prepare["env"]["UV_PROJECT_ENVIRONMENT"] == f"{evidence_root}/.venv"
    assert "--project agent-workspace/public-evidence/RSI-Harness" in prepare["run"]
    assert "chmod -R a-w agent-workspace/public-evidence" in isolate["run"]

    script = preflight["run"]
    assert "public-evidence/RSI-Harness/pyproject.toml" in script
    assert "public-evidence/RSI-Harness/.venv/bin/python" in script
    assert "--permission-profile rsi-workspace" in script
    assert "rsi-workspace rsi-read-only" in script
    assert "test ! -w public-evidence/RSI-Harness/pyproject.toml" in script

    for name in ("generate.md", "correct.md", "review.md"):
        prompt = (ROOT / "automation/prompts" / name).read_text(encoding="utf-8")
        assert "public-evidence/RSI-Harness" in prompt


def test_new_tasks_follow_public_main_while_existing_tasks_and_publisher_stay_pinned() -> None:
    workflow, raw = load_workflow()
    agent = workflow["jobs"]["agent"]
    publisher = workflow["jobs"]["publisher"]
    select = step_named(agent, "Select immutable Public commit")
    agent_checkout = step_named(agent, "Checkout immutable Public Harness evidence")
    agent_verify = step_named(agent, "Verify resolved Public commit")
    publisher_check = step_named(publisher, "Validate immutable Public commit")
    publisher_checkout = step_named(publisher, "Checkout immutable Public Harness evidence")
    publisher_verify = step_named(publisher, "Verify resolved Public commit")

    assert "RSI_PUBLIC_REF" not in raw
    assert select["id"] == "public-revision"
    assert select["env"]["RSI_STATE_BRANCH_EXISTED"] == "${{ steps.state-select.outputs.branch_existed }}"
    assert "github_operations public-commit" in select["run"]
    assert "BASH_REMATCH[1]" in select["run"]
    assert "automation.discussion_task.public_revision" in select["run"]
    assert step_index(agent, "Revoke State read token") < step_index(agent, "Select immutable Public commit")
    assert step_index(agent, "Select immutable Public commit") < steps(agent).index(agent_checkout)
    assert steps(agent).index(agent_checkout) < steps(agent).index(agent_verify)
    assert "git -C trusted/public rev-parse HEAD" in agent_verify["run"]
    assert AGENT_PUBLIC_COMMIT in agent_verify["env"].values()

    assert agent["outputs"]["public_commit"] == "${{ steps.final.outputs.public_commit }}"
    assert publisher_check["env"]["RSI_AGENT_PUBLIC_COMMIT"] == "${{ needs.agent.outputs.public_commit }}"
    assert "[0-9a-f]{40}" in publisher_check["run"]
    assert "RSI_AGENT_PUBLIC_COMMIT" in publisher_check["run"]
    assert steps(publisher).index(publisher_check) < steps(publisher).index(publisher_checkout)
    assert steps(publisher).index(publisher_checkout) < steps(publisher).index(publisher_verify)
    assert publisher_checkout["with"]["ref"] == PUBLISHER_PUBLIC_COMMIT
    assert PUBLISHER_PUBLIC_COMMIT in publisher_verify["env"].values()


def test_private_and_public_harness_checkout_uses_ephemeral_dispatcher_token() -> None:
    workflow, raw = load_workflow()
    expected_token = {
        "client-id": "${{ vars.RSI_DISPATCH_APP_CLIENT_ID }}",
        "private-key": "${{ secrets.RSI_DISPATCH_APP_PRIVATE_KEY }}",
        "owner": "OpenRSI-Foundation",
        "repositories": "OpenRSI-Index",
        "permission-contents": "read",
        "skip-token-revoke": "true",
    }

    for job_name in STAGE_JOBS:
        job = workflow["jobs"][job_name]
        create = step_named(job, "Create Public read token")
        checkout = step_named(job, "Checkout immutable Public Harness evidence")
        verify = step_named(job, "Verify resolved Public commit")
        revoke = step_named(job, "Revoke Public read token")

        assert create["uses"] == APP_TOKEN
        assert create["id"] == "public-read-token"
        assert create["with"] == expected_token
        assert checkout["with"]["token"] == "${{ steps.public-read-token.outputs.token }}"
        assert revoke["if"] == "always() && steps.public-read-token.outcome == 'success'"
        assert revoke["env"]["RSI_PUBLIC_READ_TOKEN"] == (
            "${{ steps.public-read-token.outputs.token }}"
        )
        assert "github_operations revoke-token" in revoke["run"]
        assert "--token-env RSI_" in revoke["run"]
        assert "unset RSI_PUBLIC_READ_TOKEN" in revoke["run"]
        assert step_index(job, "Create Public read token") < steps(job).index(checkout)
        assert steps(job).index(checkout) < steps(job).index(verify)
        assert steps(job).index(verify) < step_index(job, "Revoke Public read token")

    agent = workflow["jobs"]["agent"]
    select = step_named(agent, "Select immutable Public commit")
    assert select["env"]["GH_TOKEN"] == "${{ steps.public-read-token.outputs.token }}"
    assert "github_operations public-commit" in select["run"]
    assert "github_operations public-commit" in select["run"]
    assert "git ls-remote" not in select["run"]
    assert step_index(agent, "Revoke State read token") < step_index(
        agent, "Create Public read token"
    )
    assert step_index(agent, "Revoke Public read token") < step_index(
        agent, "Build isolated Agent workspace"
    )
    assert "git ls-remote --exit-code --heads https://github.com/OpenRSI-Foundation/OpenRSI-Index.git" not in raw


def test_publisher_runs_for_every_non_dry_agent_success_and_inspects_durable_state() -> None:
    workflow, _ = load_workflow()
    publisher = workflow["jobs"]["publisher"]
    assert "needs.agent.result == 'success'" in publisher["if"]
    assert "DRY_RUN" in publisher["if"]
    assert "PASS" not in publisher["if"]
    assert "REVIEWED_WITH_FINAL_CORRECTIONS" not in publisher["if"]

    inspect = step_named(publisher, "Inspect durable publication State")
    assert "inspect-publication" in inspect["run"]
    assert inspect["id"] == "publication"
    assert "NONE" in inspect["run"]
    assert "RESUME" in inspect["run"]
    assert "REPLY" in inspect["run"]


def test_ordinary_duplicate_resume_uses_only_durable_publication_outputs() -> None:
    workflow, _ = load_workflow()
    publisher = workflow["jobs"]["publisher"]
    ordinary_duplicate = {
        "status": "NOOP",
        "slug": "",
        "validation_attestation_sha256": "",
        "task_tree_sha256": "",
    }
    durable = {
        "action": "RESUME",
        "slug": "safe-task",
        "validation_attestation_sha256": "a" * 64,
        "task_tree_sha256": "b" * 64,
    }

    assert ordinary_duplicate["status"] != "DRY_RUN"
    assert durable["action"] == "RESUME"
    for name in (
        "Revalidate publication inputs",
        "Run private static and compiler validation",
        "Preassemble private repository read-only",
        "Assemble private repository",
    ):
        step = step_named(publisher, name)
        serialized = repr(step)
        assert "needs.agent.outputs.slug" not in serialized
        assert "needs.agent.outputs.validation_attestation_sha256" not in serialized
        assert "needs.agent.outputs.task_tree_sha256" not in serialized

    validation = step_named(publisher, "Run private static and compiler validation")
    assert validation["env"]["EXPECTED_SLUG"] == "${{ steps.publication.outputs.slug }}"
    for name in (
        "Preassemble private repository read-only",
        "Assemble private repository",
    ):
        env = step_named(publisher, name)["env"]
        assert env["EXPECTED_ATTESTATION_SHA256"] == (
            "${{ steps.publication.outputs.validation_attestation_sha256 }}"
        )
        assert env["EXPECTED_TASK_TREE_SHA256"] == (
            "${{ steps.publication.outputs.task_tree_sha256 }}"
        )

    inspect = step_named(publisher, "Inspect durable publication State")
    assert "--validation-attestation" in inspect["run"]
    reply = step_named(publisher, "Post authoritative publication reply")
    assert "needs.agent.outputs.slug" not in repr(reply)
    assert "needs.agent.outputs.validation_attestation_sha256" not in repr(reply)
    assert "needs.agent.outputs.task_tree_sha256" not in repr(reply)


def test_publication_failure_boundaries_are_durable_and_retry_gated() -> None:
    workflow, _ = load_workflow()
    publisher = workflow["jobs"]["publisher"]

    ordered = (
        "Run authoritative publication preflight",
        "Create owner reservation token",
        "Create or observe bound empty repository",
        "Revoke owner reservation token",
        "Push durable reservation State",
        "Create target repository token",
        "Push content and grant author collaborator",
        "Revoke target repository token",
        "Push final published State",
        "Post authoritative publication reply",
    )
    assert [step_index(publisher, name) for name in ordered] == sorted(
        step_index(publisher, name) for name in ordered
    )

    owner = step_named(publisher, "Create owner reservation token")
    assert "authorized == 'true'" in owner["if"]
    assert "reservation_present != 'true'" in owner["if"]
    apply_checkpoint = step_named(publisher, "Apply repository reservation checkpoint")
    assert "owner-token-revoke.outcome == 'success'" in apply_checkpoint["if"]
    checkpoint = step_named(publisher, "Select durable publication checkpoint")
    assert "reservation_present == 'true'" in checkpoint["if"]
    assert "reservation-state-token-revoke.outcome == 'success'" in checkpoint["if"]
    finalize = step_named(publisher, "Finalize published State")
    assert "target-token-revoke.outcome == 'success'" in finalize["if"]
    reply = step_named(publisher, "Post authoritative publication reply")
    assert "action == 'REPLY'" in reply["if"]
    assert "final-state-token-revoke.outcome == 'success'" in reply["if"]

    invalidation = step_named(publisher, "Create invalidation State token")
    assert invalidation["with"]["repositories"] == "RSI-Task-State"
    assert "permission-administration" not in invalidation["with"]


def test_state_read_tokens_are_scoped_selected_authenticated_and_revoked_before_codex() -> None:
    workflow, raw = load_workflow()
    for job_name in STAGE_JOBS:
        job = workflow["jobs"][job_name]
        read = step_named(job, "Create State read token")
        assert read["uses"] == APP_TOKEN
        assert read["id"] == "state-read-token"
        assert read["with"] == {
            "client-id": "${{ vars.RSI_GITHUB_APP_CLIENT_ID }}",
            "private-key": "${{ secrets.RSI_GITHUB_APP_PRIVATE_KEY }}",
            "owner": "OpenRSI-Foundation",
            "repositories": "RSI-Task-State",
            "permission-contents": "read",
            "skip-token-revoke": "true",
        }
        checkout = step_named(job, "Checkout private State main")
        assert checkout["uses"] == CHECKOUT
        assert checkout["with"]["repository"] == "OpenRSI-Foundation/RSI-Task-State"
        assert checkout["with"]["ref"] == "main"
        assert checkout["with"]["persist-credentials"] == "false"
        assert checkout["with"]["token"] == "${{ steps.state-read-token.outputs.token }}"
        select = step_named(job, "Select exact State branch with ephemeral authentication")
        assert select["env"]["RSI_STATE_READ_TOKEN"] == "${{ steps.state-read-token.outputs.token }}"
        assert "$RSI_STATE_PREFIX/$DISCUSSION_NUMBER" in select["run"]
        assert "GIT_ASKPASS" in select["run"]
        assert "python3 -m automation.discussion_task.git_retry ls-remote" in select["run"]
        assert "ls_remote_status=$?" in select["run"]
        assert 'test "$ls_remote_status" -eq 2' in select["run"]
        assert "python3 -m automation.discussion_task.git_retry fetch --no-tags" in select["run"]
        assert "git checkout -B" in select["run"]
        assert "git config --local --get-all" in select["run"]
        assert "git config --local --add" not in select["run"]
        assert "git config --local --unset" not in select["run"]

        revoke = step_named(job, "Revoke State read token")
        assert revoke["env"]["RSI_STATE_READ_TOKEN"] == "${{ steps.state-read-token.outputs.token }}"
        assert "github_operations revoke-token" in revoke["run"]
        assert "--token-env RSI_" in revoke["run"]
        assert "unset RSI_STATE_READ_TOKEN" in revoke["run"]
        assert step_index(job, "Revoke State read token") > step_index(
            job, "Select exact State branch with ephemeral authentication"
        )
        if job_name == "agent":
            first_codex = min(
                index
                for index, step in enumerate(steps(job))
                if step.get("uses") == CODEX
            )
            assert step_index(job, "Revoke State read token") < first_codex

    assert "persist-credentials: true" not in raw
    assert "http.https://github.com/.extraheader=" not in raw


def test_agent_workspace_is_narrow_and_trusted_material_stays_outside_it() -> None:
    workflow, raw = load_workflow()
    for job_name in CODEX_JOBS:
        job = workflow["jobs"][job_name]
        assert job["env"]["PYTHONPATH"] == "${{ github.workspace }}/trusted/skills"
        isolate = step_named(job, "Build isolated Agent workspace")
        script = isolate["run"]
        workspace_directories = (
            "mkdir -p agent-workspace/.agents/skills agent-workspace/.codex "
            "agent-workspace/.git agent-workspace/.schemas "
            "agent-workspace/run agent-workspace/slots agent-workspace/output"
        )
        assert workspace_directories in script
        assert script.index(workspace_directories) < script.index(
            "sudo chown -R root:root agent-workspace"
        )
        assert "agent-workspace/run" in script
        assert "agent-workspace/slots" in script
        assert "agent-workspace/output" in script
        assert "agent-workspace/.agents/skills/harbor-task-agent" in script
        assert "trusted/skills/.agents/skills/harbor-task-agent" in script
        assert "chown -R root:root" in script
        assert "chown -R rsi-codex" not in script
        assert "test ! -e agent-workspace/slots/" in script
        assert "chmod 0755 agent-workspace/run agent-workspace/slots" in script
        assert "chmod 0555 agent-workspace/.codex agent-workspace/.git" in script
        assert "chmod -R a-w agent-workspace" in script
        assert 'chown -R root:"$(id -gn)" trusted/skills' in script
        assert "chmod -R o-rwx,g-w trusted/skills" in script
        assert "useradd" in script
        assert "rsi-codex" in script
        assert "--no-create-home" in script
        assert 'usermod -a -G "$(id -gn)" rsi-codex' not in script
        assert "go-rwx trusted/state trusted/public" in script
        assert 'RSI_CODEX_HOME_ROOT="${RUNNER_TEMP}/rsi-codex-homes"' in script
        assert 'RSI_CODEX_AUTH_FILE="/run/rsi-codex/auth.json"' in script
        assert 'stat -c %u "$RSI_CODEX_AUTH_FILE"' in script
        assert "groupadd rsi-codex" in script
        assert 'ln -s "$RSI_CODEX_AUTH_FILE" "$home/auth.json"' in script
        assert "trusted/skills/automation/codex-home/config.toml" in script
        assert '"$home/$GITHUB_RUN_ID.json"' not in script
        for ledger in (
            "confirmation.md",
            "evidence.md",
            "assumptions.md",
            "handoff.md",
            "generation-result.json",
            "reviews.json",
        ):
            assert f"trusted/state/agent/{ledger}" in script

    expected_codex_homes = {
        "Run assumption review": "assumptions",
        "Run initial generation": "generation-zero",
        "Run initial independent review": "initial-review",
        "Run correction round one": "generation-one",
        "Run targeted independent re-review": "rereview",
        "Run final correction round two": "generation-two",
    }
    actual_codex_homes = set()
    for _, codex in codex_steps(workflow):
        values = codex["with"]
        assert values["working-directory"] == "${{ github.workspace }}/agent-workspace"
        assert values["prompt-file"].startswith(
            "${{ github.workspace }}/trusted/skills/automation/prompts/"
        )
        assert values["output-schema-file"].startswith(
            "${{ github.workspace }}/agent-workspace/.schemas/"
        )
        expected_home = (
            "${{ runner.temp }}/rsi-codex-homes/"
            + expected_codex_homes[codex["name"]]
        )
        assert values["codex-home"] == expected_home
        actual_codex_homes.add(values["codex-home"])
        assert values["output-file"].startswith(
            "${{ github.workspace }}/agent-workspace/slots/"
        )
        assert "env" not in codex
        assert "DISCUSSION_TOKEN" not in str(values)
        assert "RSI_STATE" not in str(values)
        assert "RSI_PUBLISH" not in str(values)

    assert len(actual_codex_homes) == 6
    assert "${{ github.workspace }}/trusted/skills/automation/codex-home" not in raw

    assert "openai-api-key" not in raw


def test_worker_composes_one_effective_config_for_all_six_phase_homes() -> None:
    workflow, _ = load_workflow()
    isolate = step_named(workflow["jobs"]["agent"], "Build isolated Agent workspace")
    script = isolate["run"]

    assert script.count("python3 -m automation.runner.codex_config") == 1
    assert '--base trusted/skills/automation/codex-home/config.toml' in script
    assert '--provider-config "$RSI_CODEX_PROVIDER_CONFIG"' in script
    assert 'RSI_CODEX_EFFECTIVE_CONFIG="$RSI_CONTROLLER_ROOT/codex-config.toml"' in script
    normalized = re.sub(r"\s+", " ", script.replace("\\\n", ""))
    assert (
        'sudo install -m 0644 -o "$(id -u)" -g "$(id -g)" '
        '"$RSI_CODEX_EFFECTIVE_CONFIG" "$home/config.toml"'
    ) in normalized
    phases = re.search(r"for phase in ([^;]+); do", script)
    assert phases is not None
    assert tuple(phases.group(1).split()) == (
        "assumptions",
        "generation-zero",
        "initial-review",
        "generation-one",
        "rereview",
        "generation-two",
    )


def test_controller_result_binding_is_not_copied_into_agent_workspace() -> None:
    workflow, _ = load_workflow()
    isolate = step_named(
        workflow["jobs"]["agent"], "Build isolated Agent workspace"
    )["run"]
    copied_agent_files = set(
        re.findall(
            r"trusted/state/agent/([A-Za-z0-9.-]+) agent-workspace/run/",
            isolate,
        )
    )

    assert copied_agent_files == {
        "assumptions.md",
        "confirmation.md",
        "evidence.md",
        "generation-result.json",
        "handoff.md",
        "reviews.json",
    }
    assert "assumptions-result-binding.json" not in isolate
    assert "trusted/state/agent/*" not in isolate


def test_private_handoff_crosses_agent_workspaces_without_reaching_publication() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    publisher = workflow["jobs"]["publisher"]
    isolate = step_named(agent, "Build isolated Agent workspace")["run"]
    apply = step_named(agent, "Apply assumption result")["run"]

    assert "trusted/state/agent/handoff.md" in isolate
    assert "agent-workspace/run/handoff.md" in isolate
    assert "if test -f trusted/state/agent/handoff.md; then" in isolate
    assert "--handoff-out" in apply
    assert '"$GITHUB_WORKSPACE/trusted/state/agent/handoff.md"' in apply

    for name in (
        "Preassemble private repository read-only",
        "Assemble private repository",
    ):
        assembly = step_named(publisher, name)["run"]
        assert "assemble-publication" in assembly
        assert "agent/handoff.md" not in assembly
        assert "run/handoff.md" not in assembly


def test_handoff_prompts_preserve_confirmation_precedence() -> None:
    assumptions = (ROOT / "automation/prompts/assumptions.md").read_text(
        encoding="utf-8"
    )
    normalized_assumptions = " ".join(assumptions.split())
    assert "REVISE" in normalized_assumptions
    assert "complete replacement" in normalized_assumptions
    assert "Apply eligible author feedback in Discussion order" in normalized_assumptions
    assert "later feedback overrides conflicting earlier text" in normalized_assumptions
    for detail in ("decisions", "evidence", "interfaces", "implementation plan"):
        assert detail in normalized_assumptions
    for forbidden in ("chain-of-thought", "raw chat", "raw logs"):
        assert forbidden in normalized_assumptions

    for name in ("generate.md", "correct.md", "review.md"):
        prompt = (ROOT / "automation/prompts" / name).read_text(encoding="utf-8")
        normalized_prompt = " ".join(prompt.split()).casefold()
        assert "handoff" in normalized_prompt
        assert "confirmation" in normalized_prompt
        assert "never overrides" in normalized_prompt


def test_harbor_task_skill_handoff_preserves_authority_and_evidence_bounds() -> None:
    skill = (ROOT / ".agents/skills/harbor-task-agent/SKILL.md").read_text(
        encoding="utf-8"
    )
    normalized = " ".join(skill.lower().split())

    assert "implementation handoff" in normalized
    assert "chain-of-thought" in normalized
    assert "raw chat" in normalized
    assert "execution logs" in normalized
    assert "after stages 1–6" in normalized
    assert "read the supplied handoff completely" in normalized
    assert "confirmation" in normalized
    assert "latest guidance" in normalized
    assert "overrides conflicts" in normalized
    assert "do not reopen resolved stage 1–6 choices" in normalized
    assert "implementation evidence makes them incompatible" in normalized
    assert "context and claims, but it is not proof" in normalized
    for ledger_category in (
        "immutable source ref",
        "exact official repository paths, commands, and artifacts",
        "environment-to-verifier interface",
        "candidate/prohibited paths and workdir boundary",
        "network/provider/operator contract",
        "baseline, evaluator, reward, and failure behavior",
        "resources and timeouts",
        "important rejected alternatives and rationale",
        "facts pending the validator",
        "concrete stage 7 implementation plan",
    ):
        assert ledger_category in normalized
    for evidence_source in ("confirmation", "task", "official", "harness evidence"):
        assert evidence_source in normalized
    assert "final validator handoff/report" in normalized


def test_agent_runtime_preflight_verifies_effective_identity_and_codex_home() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    isolate = step_named(agent, "Build isolated Agent workspace")
    preflight = step_named(agent, "Verify isolated Agent runtime permissions")
    script = preflight["run"]
    sudoers = ROOT / "automation/sudoers/rsi-codex"

    assert sudoers.is_file()
    assert sudoers.read_text(encoding="utf-8") == (
        'Defaults:runner env_keep += "CODEX_HOME"\n'
    )
    assert "trusted/skills/automation/sudoers/rsi-codex" in isolate["run"]
    assert "/etc/sudoers.d/rsi-codex" in isolate["run"]
    assert "visudo -cf /etc/sudoers.d/rsi-codex" in isolate["run"]
    assert preflight.get("env") is None
    assert step_index(agent, "Build isolated Agent workspace") < step_index(
        agent, "Verify isolated Agent runtime permissions"
    )
    assert step_index(
        agent, "Verify isolated Agent runtime permissions"
    ) < step_index(agent, "Run assumption review")
    assert 'expected="${RUNNER_TEMP}/rsi-codex-homes/assumptions"' in script
    assert "sudo -u rsi-codex -- printenv HOME" in script
    assert "sudo -u rsi-codex -- printenv CODEX_HOME" in script
    assert 'test "$effective_codex_home" = "$expected"' in script
    assert 'sudo -u rsi-codex -- test -w "$expected"' in script
    assert 'sudo -u rsi-codex -- test -r "$expected/auth.json"' in script
    assert 'sudo -u rsi-codex -- test -w "$expected/auth.json"' in script
    assert 'probe="$expected/.permission-probe"' in script
    assert 'sudo -u rsi-codex -- touch "$probe"' in script
    assert 'sudo -u rsi-codex -- rm -f "$probe"' in script
    assert "/usr/local/bin/codex sandbox" in script
    assert "--permission-profile rsi-workspace" in script
    assert "test ! -r /run/rsi-codex/auth.json" in script


def test_agent_checkout_is_locked_away_and_only_exact_schemas_are_staged() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    isolate = step_named(agent, "Build isolated Agent workspace")
    script = isolate["run"]
    preflight = step_named(agent, "Verify isolated Agent runtime permissions")["run"]

    assert 'usermod -a -G "$(id -gn)" rsi-codex' not in script
    assert 'test "$(id -G rsi-codex)" = "$(id -g rsi-codex)"' in script
    assert "agent-workspace/.schemas" in script
    for name in (
        "assumptions.schema.json",
        "generation.schema.json",
        "review.schema.json",
    ):
        assert f"automation/schemas/openai/{name}" in script
        assert f"agent-workspace/.schemas/{name}" in script
    assert "chown -R root:\"$(id -gn)\" trusted/skills" in script
    assert "chmod -R o-rwx,g-w trusted/skills" in script
    assert step_index(agent, "Build isolated Agent workspace") < step_index(
        agent, "Run assumption review"
    )

    assert 'test ! -x "$GITHUB_WORKSPACE/trusted/skills"' in preflight
    assert "/bin/ls \"$GITHUB_WORKSPACE/trusted/skills\"" in preflight
    assert '\ntest -x "$GITHUB_WORKSPACE/trusted/skills"' in preflight
    assert (
        '\ntest -r "$GITHUB_WORKSPACE/trusted/skills/automation/discussion_task/cli.py"'
        in preflight
    )
    for private_path in (
        "automation/discussion_task/cli.py",
        ".github/workflows/discussion-task-worker.yml",
        "automation/codex-home/config.toml",
        "README.md",
        "rubrics/task-proposal.md",
        ".agents/skills/proposal-agent/SKILL.md",
    ):
        assert private_path in preflight
    for staged_path in (
        ".agents/skills/harbor-task-agent/SKILL.md",
        ".schemas/assumptions.schema.json",
        "run",
        "output",
    ):
        assert staged_path in preflight

    for _, call in codex_steps(workflow):
        assert call["with"]["output-schema-file"].startswith(
            "${{ github.workspace }}/agent-workspace/.schemas/"
        )


def test_untrusted_action_outputs_are_protected_before_later_agent_calls() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    protected_pairs = (
        ("Parse initial generation result", "generation-zero.json"),
        ("Parse initial independent review", "initial-review.json"),
        ("Parse correction round one", "generation-one.json"),
        ("Parse targeted independent re-review", "rereview.json"),
        ("Parse final correction round two", "generation-two.json"),
    )
    for step_name, file_name in protected_pairs:
        parser = step_named(agent, step_name)
        assert parser["env"]["RSI_CONTROLLER_ROOT"] == "${{ runner.temp }}/rsi-controller"
        assert f'joinpath("{file_name}")' in parser["run"]
        assert f'$RSI_CONTROLLER_ROOT/{file_name}' in parser["run"]
        assert "install -m 0444" in parser["run"]

    for validation_name, file_name in (
        ("Validate initial generated edit", "validation-zero.json"),
        ("Validate correction round one", "validation-one.json"),
        ("Validate final correction round two", "validation-two.json"),
    ):
        validation = step_named(agent, validation_name)
        assert validation["env"]["RSI_CONTROLLER_ROOT"] == "${{ runner.temp }}/rsi-controller"
        assert f'$RSI_CONTROLLER_ROOT/{file_name}' in validation["run"]
        assert "validation_rc" in validation["run"]

    selection = step_named(agent, "Select generation and review lifecycle")
    assert 'Path(os.environ["RSI_CONTROLLER_ROOT"])' in selection["run"]
    assert 'Path("agent-workspace/run")' not in selection["run"]
    stage = step_named(agent, "Stage full private run and proposed State")
    assert 'controller / "comments.json"' in stage["run"]
    assert 'controller / "validation-attestation.json"' in stage["run"]
    assert 'Path("agent-workspace/run").glob' not in stage["run"]
    assert 'controller / "task-output"' in stage["run"]


def test_generation_parse_steps_preserve_raw_output_and_recover_full_feedback() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]

    for step_name, stem in (
        ("Parse initial generation result", "generation-zero"),
        ("Parse correction round one", "generation-one"),
        ("Parse final correction round two", "generation-two"),
    ):
        script = step_named(agent, step_name)["run"]
        assert "recover_generation_result" in script
        assert f"{stem}-raw.json" in script
        assert "contract_error" in script


@pytest.mark.parametrize("corrections, final_passes", [(1, True), (2, True), (2, False)])
def test_lifecycle_selects_corrections_after_failed_generation_validation(
    tmp_path: Path, corrections: int, final_passes: bool
) -> None:
    from automation.discussion_task.agent_results import parse_generation_result
    from automation.tests.test_agent_results import (
        finding,
        generation_payload,
        review_payload,
    )

    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    for count, label in enumerate(("zero", "one", "two")[: corrections + 1]):
        payload = generation_payload(correction_count=count)
        passes = count == corrections and final_passes
        if not passes:
            payload["validation_results"][0]["outcome"] = "FAIL"
            payload["validation_results"][0]["details"] = "Static validation failed."
        (tmp_path / f"generation-{label}.json").write_text(json.dumps(payload))
        (tmp_path / f"validation-{label}.json").write_text(json.dumps({"ok": passes}))
        (tmp_path / f"validation-{label}.exit-code").write_text("0" if passes else "1")
    for name, review_pass, needs_changes in (
        ("initial-review", "INITIAL", True),
        ("rereview", "RE-REVIEW", corrections == 2),
    ):
        review = review_payload(
            review_pass=review_pass,
            decision="CHANGES_REQUIRED" if needs_changes else "PASS",
            findings=[finding("MAJOR")] if needs_changes else [],
        )
        (tmp_path / f"{name}.json").write_text(json.dumps(review))
    env = dict(
        os.environ,
        RSI_CONTROLLER_ROOT=str(tmp_path),
        GITHUB_OUTPUT=str(tmp_path / "github-output"),
        PYTHONPATH=str(ROOT),
    )
    selected = subprocess.run(
        ["bash", "-c", step_named(agent, "Select generation and review lifecycle")["run"]],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert selected.returncode == 0, selected.stderr
    selection = json.loads((tmp_path / "selection.json").read_text())
    final = json.loads(Path(selection["generation"]).read_text())
    assert final["correction_count"] == corrections
    assert selection["final_correction"] is (corrections == 2)
    assert final["validation_results"][0]["outcome"] == ("PASS" if final_passes else "FAIL")
    if final_passes:
        assert parse_generation_result(final).correction_count == corrections
    else:
        # Execute the real next step: an unresolved failure cannot be attested.
        env["RSI_PUBLIC_COMMIT"] = "a" * 40
        attested = subprocess.run(
            ["bash", "-c", step_named(agent, "Build trusted validation attestation")["run"]],
            cwd=ROOT, env=env, capture_output=True, text=True,
        )
        assert attested.returncode != 0
        assert "inconsistent READY generation result" in attested.stderr
        assert not (tmp_path / "validation-attestation.json").exists()


def test_each_codex_output_slot_is_just_in_time_then_frozen_outside_agent_authority() -> None:
    workflow, raw = load_workflow()
    agent = workflow["jobs"]["agent"]
    expected = (
        ("Run assumption review", "Open assumption output slot", "Stop assumption Agent processes", "Apply assumption result", "assumptions"),
        ("Run initial generation", "Open generation output slot", "Stop generation Agent processes", "Parse initial generation result", "generation-zero"),
        ("Run initial independent review", "Open initial-review output slot", "Stop initial-review Agent processes", "Parse initial independent review", "initial-review"),
        ("Run correction round one", "Open correction-one output slot", "Stop correction-one Agent processes", "Parse correction round one", "generation-one"),
        ("Run targeted independent re-review", "Open re-review output slot", "Stop re-review Agent processes", "Parse targeted independent re-review", "rereview"),
        ("Run final correction round two", "Open correction-two output slot", "Stop correction-two Agent processes", "Parse final correction round two", "generation-two"),
    )
    for action_name, open_name, cleanup_name, freeze_name, slot in expected:
        action = step_named(agent, action_name)
        assert f"agent-workspace/slots/{slot}/result.json" in action["with"]["output-file"]
        opener = step_named(agent, open_name)
        assert step_index(agent, open_name) + 1 == step_index(agent, action_name)
        assert f"agent-workspace/slots/{slot}" in opener["run"]
        assert "install -d" in opener["run"]
        assert f"agent-workspace/slots/{slot}/result.json" in opener["run"]
        assert "install -m 0600" in opener["run"]
        assert "/dev/null" in opener["run"]
        assert "rsi-codex" in opener["run"]
        assert step_index(agent, cleanup_name) == step_index(agent, action_name) + 1
        freezer = step_named(agent, freeze_name)
        assert step_index(agent, freeze_name) == step_index(agent, cleanup_name) + 1
        assert f"agent-workspace/slots/{slot}" in freezer["run"]
        assert "RSI_CONTROLLER_ROOT" in freezer["run"]
        assert "automation.discussion_task.capture_agent_result" in freezer["run"]
        assert "--expected-agent-uid" in freezer["run"]
        assert "--runner-uid" in freezer["run"]
        assert "--runner-gid" in freezer["run"]
        assert "install -m 0444" in freezer["run"]
    assert raw.count("automation.discussion_task.capture_agent_result") == 6
    assert "sudo cp -- agent-workspace/slots" not in raw
    assert "sudo chown \"$(id -u):$(id -g)\" \"$RSI_CONTROLLER_ROOT/" not in raw
    isolate = step_named(agent, "Build isolated Agent workspace")
    assert 'chown -R root:"$(id -gn)" trusted/skills' in isolate["run"]
    assert "chmod -R o-rwx,g-w trusted/skills" in isolate["run"]
    assert "chmod 0770 agent-workspace/run" not in raw
    assert "chown -R rsi-codex" not in raw


def test_discussion_access_uses_just_in_time_dispatcher_app_tokens() -> None:
    workflow, raw = load_workflow()
    agent = workflow["jobs"]["agent"]
    publisher = workflow["jobs"]["publisher"]
    assert "secrets.DISCUSSION_TOKEN" not in raw
    assert "DISCUSSION_TOKEN" not in raw
    assert "RSI_DISPATCH_BOT_LOGIN" not in raw
    bot_logins = [
        step["env"]["RSI_DISCUSSION_BOT_LOGIN"]
        for job in (agent, publisher)
        for step in steps(job)
        if "RSI_DISCUSSION_BOT_LOGIN" in step.get("env", {})
    ]
    assert len(bot_logins) == 16
    assert all("[bot]" not in login for login in bot_logins)

    expected = {
        "uses": APP_TOKEN,
        "with": {
            "client-id": "${{ vars.RSI_DISPATCH_APP_CLIENT_ID }}",
            "private-key": "${{ secrets.RSI_DISPATCH_APP_PRIVATE_KEY }}",
            "owner": "OpenRSI-Foundation",
            "repositories": "${{ env.RSI_SOURCE_NAME }}",
            "permission-discussions": "write",
            "permission-members": "read",
        },
    }
    for job, name in (
        (agent, "Create prepare Discussion App token"),
        (agent, "Create accepted Discussion App token"),
        (agent, "Create validation progress Discussion App token"),
        (agent, "Create reply Discussion App token"),
        (agent, "Create failure reply Discussion App token"),
        (publisher, "Create preflight Discussion App token"),
        (publisher, "Create publication reply Discussion App token"),
        (publisher, "Create publisher failure Discussion App token"),
    ):
        token = step_named(job, name)
        assert token["uses"] == expected["uses"]
        assert token["with"] == expected["with"]

    prepare = step_named(agent, "Authoritative controller prepare")
    assert prepare["env"]["RSI_DISCUSSION_APP_TOKEN"] == (
        "${{ steps.prepare-discussion-token.outputs.token }}"
    )
    assert prepare["env"]["RSI_DISCUSSION_BOT_LOGIN"] == (
        "${{ steps.prepare-discussion-token.outputs.app-slug }}"
    )
    generation_progress = step_named(agent, "Post task generation progress")
    assert generation_progress["env"]["RSI_DISCUSSION_APP_TOKEN"] == (
        "${{ steps.accepted-discussion-token.outputs.token }}"
    )
    assert generation_progress["env"]["RSI_DISCUSSION_BOT_LOGIN"] == (
        "${{ steps.accepted-discussion-token.outputs.app-slug }}"
    )
    validation_token = step_named(agent, "Create validation progress Discussion App token")
    validation_progress = step_named(agent, "Post task validation progress")
    assert validation_token["if"] == validation_progress["if"]
    assert validation_token["continue-on-error"] == "true"
    assert validation_progress["env"]["RSI_DISCUSSION_APP_TOKEN"] == (
        "${{ steps.validation-progress-discussion-token.outputs.token }}"
    )
    assert validation_progress["env"]["RSI_DISCUSSION_BOT_LOGIN"] == (
        "${{ steps.validation-progress-discussion-token.outputs.app-slug }}"
    )
    # No long-running agent may sit between token creation and the send.
    for progress in (generation_progress, validation_progress):
        reference = progress["env"]["RSI_DISCUSSION_APP_TOKEN"]
        token_id = reference.split("steps.", 1)[1].split(".outputs", 1)[0]
        issued = next(step for step in steps(agent) if step.get("id") == token_id)
        between = steps(agent)[steps(agent).index(issued) + 1:steps(agent).index(progress)]
        assert not any(step.get("uses") == CODEX for step in between)
    accepted = step_named(agent, "Post accepted assumptions reply")
    assert accepted["env"]["RSI_DISCUSSION_APP_TOKEN"] == (
        "${{ steps.accepted-discussion-token.outputs.token }}"
    )
    assert accepted["env"]["RSI_DISCUSSION_BOT_LOGIN"] == (
        "${{ steps.accepted-discussion-token.outputs.app-slug }}"
    )
    for name in (
        "Retry accepted assumptions reply after generation",
        "Post authoritative stale Proposal reply",
        "Post authoritative BLOCKED reply",
        "Post authoritative status reply",
    ):
        env = step_named(agent, name)["env"]
        assert env["RSI_DISCUSSION_APP_TOKEN"] == (
            "${{ steps.reply-discussion-token.outputs.token }}"
        )
        assert env["RSI_DISCUSSION_BOT_LOGIN"] == (
            "${{ steps.reply-discussion-token.outputs.app-slug }}"
        )

    for name in (
        "Run authoritative publication preflight",
        "Revalidate authority before repository reservation",
        "Revalidate authority before content push",
    ):
        preflight_env = step_named(publisher, name)["env"]
        assert preflight_env["RSI_DISCUSSION_APP_TOKEN"] == (
            "${{ steps.preflight-discussion-token.outputs.token }}"
        )
        assert preflight_env["RSI_DISCUSSION_BOT_LOGIN"] == (
            "${{ steps.preflight-discussion-token.outputs.app-slug }}"
        )
    for name in (
        "Retry accepted assumptions reply after publication",
        "Post authoritative publication reply",
    ):
        publication_reply_env = step_named(publisher, name)["env"]
        assert publication_reply_env["RSI_DISCUSSION_APP_TOKEN"] == (
            "${{ steps.publication-reply-discussion-token.outputs.token }}"
        )
        assert publication_reply_env["RSI_DISCUSSION_BOT_LOGIN"] == (
            "${{ steps.publication-reply-discussion-token.outputs.app-slug }}"
        )

    assert step_index(agent, "Create prepare Discussion App token") + 1 == step_index(
        agent, "Authoritative controller prepare"
    )
    assert step_index(agent, "Create reply Discussion App token") + 1 == step_index(
        agent, "Retry accepted assumptions reply after generation"
    )
    assert step_index(publisher, "Create preflight Discussion App token") + 1 == step_index(
        publisher, "Run authoritative publication preflight"
    )
    assert step_index(
        publisher, "Create publication reply Discussion App token"
    ) + 1 == step_index(
        publisher, "Retry accepted assumptions reply after publication"
    )


def test_dry_run_assumption_canary_contract() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    prepare = step_named(agent, "Authoritative controller prepare")
    assert "--materialize-local-inputs" in prepare["run"]
    context = step_named(agent, "Capture verified Agent context")
    assert "dry_run" not in context["if"]
    assumptions = step_named(agent, "Run assumption review")
    assert "dry_run" not in assumptions["if"]
    apply = step_named(agent, "Apply assumption result")
    assert "--dry-run" in apply["run"]
    assert "RSI_DRY_RUN" in apply["env"]


def test_duplicate_noop_prepare_does_not_touch_absent_agent_inputs() -> None:
    workflow, _ = load_workflow()
    prepare = step_named(
        workflow["jobs"]["agent"], "Authoritative controller prepare"
    )

    assert not re.search(r"(?:^|[;&|\s])chmod(?:[;&|\s]|$)", prepare["run"])


def test_successful_self_hosted_dry_run_is_archived_as_the_final_agent_step() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    archive = step_named(agent, "Archive successful local dry run")

    assert archive["if"] == (
        "runner.environment == 'self-hosted' && "
        "steps.event.outputs.dry_run == 'true' && "
        "steps.stage-state.outcome == 'success'"
    )
    assert archive["env"] == {
        "RSI_CONTROLLER_ROOT": "${{ runner.temp }}/rsi-controller"
    }
    assert "trusted/skills/automation/runner/archive_dry_run.py" in archive["run"]
    assert '--source "$RSI_CONTROLLER_ROOT/proposed-state"' in archive["run"]
    assert "--archive-root /rsi-run-output" in archive["run"]
    assert '--run-id "$GITHUB_RUN_ID"' in archive["run"]
    assert '--attempt "$GITHUB_RUN_ATTEMPT"' in archive["run"]
    assert 'stat -c %u /rsi-run-output' in archive["run"]
    assert 'stat -c %g /rsi-run-output' in archive["run"]
    assert step_index(agent, "Stage full private run and proposed State") < step_index(
        agent, "Archive successful local dry run"
    )
    assert step_index(agent, "Export protected worker outputs") < step_index(
        agent, "Archive successful local dry run"
    )
    assert steps(agent)[-1] is archive


def test_assumption_research_can_materialize_immutable_official_evidence() -> None:
    prompt = (ROOT / "automation/prompts/assumptions.md").read_text(
        encoding="utf-8"
    )
    normalized = " ".join(prompt.split())
    assert "built-in live web search" in normalized
    assert "may use shell network clients" in normalized
    assert "retrieve complete immutable official artifacts" in normalized
    assert "local shell network is intentionally unavailable" not in normalized


def test_independent_review_uses_live_web_and_routes_internal_findings_to_repair() -> None:
    prompt = (ROOT / "automation/prompts/review.md").read_text(encoding="utf-8")
    normalized = " ".join(prompt.split())
    assert "built-in live web search" in normalized
    assert "remote-first" in normalized
    assert "A fixable `BLOCKER` or `MAJOR` is `CHANGES_REQUIRED`" in normalized
    assert "controller sends every `CHANGES_REQUIRED` finding" in normalized


def test_agent_prompts_define_the_cross_field_result_contract_missing_from_openai_schemas() -> None:
    assumptions = " ".join(
        (ROOT / "automation/prompts/assumptions.md").read_text(encoding="utf-8").split()
    )
    generate = " ".join(
        (ROOT / "automation/prompts/generate.md").read_text(encoding="utf-8").split()
    )
    correct = " ".join(
        (ROOT / "automation/prompts/correct.md").read_text(encoding="utf-8").split()
    )
    review = " ".join(
        (ROOT / "automation/prompts/review.md").read_text(encoding="utf-8").split()
    )

    assert "`BLOCKED` is valid only for `CONTRIBUTOR_INPUT`" in assumptions
    assert "report `FAILED` as an operational invocation failure" in assumptions

    assert "`blockers` exactly equal to `[public_blocker]`" in assumptions
    assert "empty `confirmation_markdown`" in assumptions

    for prompt in (generate, correct):
        assert "`READY` uses `NONE` for all three blocker classification fields" in prompt
        assert "empty `blocker_basis` and `public_blocker`" in prompt
        assert "`BLOCKED` is valid only for `CONTRIBUTOR_INPUT`" in prompt
        assert "as `INTERNAL`" in prompt
        assert "single-line summary" in prompt
        assert "single-line string without CR or LF" in prompt
        assert "same order" in prompt
        assert "exactly once" in prompt

    assert "`BLOCKED` with `INTERNAL`" in correct
    assert "mandatory correction input" in correct

    assert "`PASS` and `CHANGES_REQUIRED` use `NONE`" in review
    assert "empty `blocker_basis` and `public_blocker`" in review


def test_assumption_review_matches_the_private_stage_six_contract() -> None:
    prompt = (ROOT / "automation/prompts/assumptions.md").read_text(
        encoding="utf-8"
    )
    normalized = " ".join(prompt.split())
    schema = yaml.safe_load(
        (OPENAI_SCHEMAS / "assumptions.schema.json").read_text(encoding="utf-8")
    )

    assert "approved Proposal is the scientific contract" in normalized
    assert "Resolve ordinary repository, packaging, Environment, Verifier" in normalized
    assert "skill's Stage 6 contributor-decision criteria" in normalized
    assert "bound implementation contract" in normalized
    assert "Stop after Stage 6" in normalized
    assert "automatically continues to Stage 7" in normalized
    assert "requires no contributor confirmation" in normalized
    assert "Mark execution-dependent facts pending" in normalized
    assert schema["properties"]["blockers"]["maxItems"] == 1


@pytest.mark.parametrize(
    ("provider_config", "model", "effort"),
    [
        (None, "gpt-6-astra", "xhigh"),
        ("", "gpt-6-astra", "xhigh"),
        ("/run/rsi-codex/provider.toml", "gpt-6-astra", "xhigh"),
    ],
)
def test_runner_backend_selects_the_model_for_all_codex_phases(
    tmp_path: Path, provider_config: str | None, model: str, effort: str,
) -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    selection = step_named(agent, "Select Codex model for runner backend")
    output = tmp_path / "github-output"
    environment = {"PATH": os.defpath, "GITHUB_OUTPUT": str(output)}
    if provider_config is not None:
        environment["RSI_CODEX_PROVIDER_CONFIG"] = provider_config

    result = subprocess.run(
        ["bash", "-c", selection["run"]],
        env=environment, capture_output=True, text=True, check=False,
    )

    assert result.returncode == 0, result.stderr
    assert dict(line.split("=", 1) for line in output.read_text().splitlines()) == {
        "model": model, "effort": effort,
    }
    for job_name, call in codex_steps(workflow):
        if job_name == "proposal_review":
            assert call["with"]["model"] == model
            assert call["with"]["effort"] == "high"
            continue
        assert steps(agent).index(selection) < steps(agent).index(call)
        assert call["with"]["model"] == "${{ steps.codex-backend.outputs.model }}"
        assert call["with"]["effort"] == "${{ steps.codex-backend.outputs.effort }}"


def test_codex_calls_are_exactly_bounded_and_use_the_pinned_contract() -> None:
    workflow, raw = load_workflow()
    agent = workflow["jobs"]["agent"]
    sandbox_setup = step_named(agent, "Install Codex Linux sandbox")
    assert step_index(agent, "Install Codex Linux sandbox") < step_index(
        agent, "Build isolated Agent workspace"
    )
    assert "apt-get update" in sandbox_setup["run"]
    assert "apt-get install" in sandbox_setup["run"]
    assert "bubblewrap" in sandbox_setup["run"]
    assert "/usr/bin/bwrap" in sandbox_setup["run"]
    # Proposal review is a separate, mutually exclusive queue job, tested in
    # test_science_proposal_review; generation retains its six-phase ceiling.
    calls = [(job, step) for job, step in codex_steps(workflow) if job == "agent"]
    assert len(calls) == 6
    assert [step["name"] for _, step in calls] == [
        "Run assumption review",
        "Run initial generation",
        "Run initial independent review",
        "Run correction round one",
        "Run targeted independent re-review",
        "Run final correction round two",
    ]
    assert [job for job, _ in calls] == ["agent"] * 6

    expected_profiles = {
        "Run assumption review": "rsi-workspace",
        "Run initial generation": "rsi-workspace",
        "Run initial independent review": "rsi-read-only",
        "Run correction round one": "rsi-workspace",
        "Run targeted independent re-review": "rsi-read-only",
        "Run final correction round two": "rsi-workspace",
    }
    expected_prompts = {
        "Run assumption review": "assumptions.md",
        "Run initial generation": "generate.md",
        "Run initial independent review": "review.md",
        "Run correction round one": "correct.md",
        "Run targeted independent re-review": "review.md",
        "Run final correction round two": "correct.md",
    }
    expected_schemas = {
        "Run assumption review": "assumptions.schema.json",
        "Run initial generation": "generation.schema.json",
        "Run initial independent review": "review.schema.json",
        "Run correction round one": "generation.schema.json",
        "Run targeted independent re-review": "review.schema.json",
        "Run final correction round two": "generation.schema.json",
    }
    for _, call in calls:
        values = call["with"]
        assert "openai-api-key" not in values
        assert values["model"] == "${{ steps.codex-backend.outputs.model }}"
        assert values["effort"] == "${{ steps.codex-backend.outputs.effort }}"
        assert values["codex-args"] == '[]'
        assert values["safety-strategy"] == "unprivileged-user"
        assert values["codex-user"] == "rsi-codex"
        assert values["allow-users"] == "${{ steps.agent-context.outputs.author_login }}"
        assert values["allow-bot-users"] == DISPATCH_BOT
        assert values["permission-profile"] == expected_profiles[call["name"]]
        assert values["prompt-file"].endswith(expected_prompts[call["name"]])
        assert values["output-schema-file"].endswith(expected_schemas[call["name"]])
        assert "sandbox" not in values

    assert "use_legacy_landlock" not in raw

    agent_calls = [step for job, step in calls if job == "agent"]
    assert agent_calls[0]["if"] == fresh_only(
        "steps.prepare.outputs.mode == 'ASSUME' || "
        "steps.prepare.outputs.mode == 'REVISE'"
    )
    assert agent_calls[1]["if"] == fresh_only(GENERATION_ENABLED)
    assert "third review" not in raw.lower()
    assert "review_three" not in raw
    assert "third_review" not in raw
    assert "safety-strategy: drop-sudo" not in raw
    assert "safety-strategy: unsafe" not in raw
    assert "safety-strategy: read-only" not in raw


def test_codex_profiles_enable_network_without_exposing_mounted_auth() -> None:
    config = tomllib.loads(CODEX_CONFIG.read_text(encoding="utf-8"))

    assert config["web_search"] == "live"
    profiles = config["permissions"]
    assert set(profiles) == {"rsi-workspace", "rsi-read-only"}
    assert profiles["rsi-workspace"]["extends"] == ":workspace"
    assert profiles["rsi-read-only"]["extends"] == ":read-only"
    for profile in profiles.values():
        assert profile["network"]["enabled"] is True
        assert profile["filesystem"]["/run/rsi-codex"] == "deny"


def test_codex_output_schemas_use_the_responses_strict_subset() -> None:
    assert OPENAI_SCHEMAS.is_dir()
    for name in (
        "assumptions.schema.json",
        "generation.schema.json",
        "review.schema.json",
    ):
        schema = yaml.safe_load((OPENAI_SCHEMAS / name).read_text(encoding="utf-8"))
        pending = [schema]
        while pending:
            node = pending.pop()
            if isinstance(node, dict):
                assert "const" not in node
                assert "uniqueItems" not in node
                assert "$comment" not in node
                assert "pattern" not in node
                if "enum" in node:
                    assert "type" in node
                pending.extend(node.values())
            elif isinstance(node, list):
                pending.extend(node)

    for _, call in codex_steps(load_workflow()[0]):
        assert "/agent-workspace/.schemas/" in call["with"]["output-schema-file"]


def test_every_codex_pass_has_uid_wide_cleanup_before_controller_or_write_token() -> None:
    workflow, raw = load_workflow()
    job = workflow["jobs"]["agent"]
    pairs = (
        ("Run assumption review", "Stop assumption Agent processes"),
        ("Run initial generation", "Stop generation Agent processes"),
        ("Run initial independent review", "Stop initial-review Agent processes"),
        ("Run correction round one", "Stop correction-one Agent processes"),
        ("Run targeted independent re-review", "Stop re-review Agent processes"),
        ("Run final correction round two", "Stop correction-two Agent processes"),
    )
    for action_name, cleanup_name in pairs:
        cleanup = step_named(job, cleanup_name)
        assert "always()" in cleanup["if"]
        assert cleanup["env"]["RSI_CODEX_USER"] == "rsi-codex"
        assert "id -u" in cleanup["run"]
        assert "pgrep -u" in cleanup["run"]
        assert "kill -TERM" in cleanup["run"]
        assert "kill -KILL" in cleanup["run"]
        assert "Agent processes remained" in cleanup["run"]
        assert step_index(job, cleanup_name) == step_index(job, action_name) + 1

    write_tokens = [
        index
        for index, step in enumerate(steps(job))
        if step.get("uses") == APP_TOKEN
        and step.get("with", {}).get("permission-contents") == "write"
    ]
    assert len(write_tokens) == 1
    assert write_tokens[0] > step_index(job, "Stop correction-two Agent processes")

    assert "pkill -f" not in raw
    assert "RSI_AGENT_NONCE" not in raw


def test_real_controller_validation_and_protected_hash_wiring() -> None:
    workflow, raw = load_workflow()
    agent = workflow["jobs"]["agent"]
    for name in (
        "Validate initial generated edit",
        "Validate correction round one",
        "Validate final correction round two",
    ):
        validation = step_named(agent, name)
        assert "pipeline.py validate" in validation["run"]
        assert "--harness-root" in validation["run"]
        assert "agent-workspace/public-evidence/RSI-Harness" in validation["run"]
        assert "--json" in validation["run"]
        assert "docker" not in validation["run"].lower()

    assert "Persist exact private Agent run corpus" not in {
        step.get("name") for step in steps(agent)
    }
    attest = step_named(agent, "Build trusted validation attestation")
    assert attest["id"] == "attestation"
    assert "task_tree_hash" in attest["run"]
    assert "validate_generated_tree_hash" in attest["run"]
    assert "derive_final_status" in attest["run"]
    assert "effective_review_decision" in attest["run"]
    assert "final_status" in attest["run"]
    assert "private_run_corpus_sha256" not in attest["run"]
    assert "validation-attestation.json" in attest["run"]
    assert "attestation_sha256" in attest["run"]
    assert "task_tree_sha256" in attest["run"]
    assert "PASS" in attest["run"]
    assert "validation_report_sha256" in attest["run"]
    assert "validation_exit_code" in attest["run"]
    assert '"not-requested": "NOT_RUN"' in attest["run"]
    selection = step_named(agent, "Select generation and review lifecycle")
    assert "validation-zero.json" in selection["run"]
    assert "validation-one.json" in selection["run"]
    assert "validation-two.json" in selection["run"]
    assert "initial = None" not in selection["run"]
    assert "rereview = None" not in selection["run"]
    assert "effective_review_decision(first)" in selection["run"]
    assert "effective_review_decision(second)" in selection["run"]
    assert "effective_review_decision(result)" in step_named(
        agent, "Parse initial independent review"
    )["run"]
    assert "effective_review_decision(result)" in step_named(
        agent, "Parse targeted independent re-review"
    )["run"]
    apply = step_named(agent, "Apply generation result")
    assert apply["env"]["EXPECTED_ATTESTATION_SHA256"] == (
        "${{ steps.attestation.outputs.attestation_sha256 }}"
    )
    assert apply["env"]["EXPECTED_TASK_TREE_SHA256"] == (
        "${{ steps.attestation.outputs.task_tree_sha256 }}"
    )
    assert "--expected-validation-attestation-sha256" in apply["run"]
    assert "--validation-report" in apply["run"]
    assert "--expected-task-tree-sha256" not in apply["run"]

    outputs = agent["outputs"]
    assert set(outputs) == {
        "source_repository", "source_name", "state_prefix",
        "branch",
        "status",
        "slug",
        "validation_attestation_sha256",
        "task_tree_sha256",
        "public_commit",
        "publication_binding_sha256",
    }
    assert outputs["validation_attestation_sha256"] == (
        "${{ steps.final.outputs.validation_attestation_sha256 }}"
    )
    assert outputs["task_tree_sha256"] == "${{ steps.final.outputs.task_tree_sha256 }}"
    assert outputs["public_commit"] == "${{ steps.final.outputs.public_commit }}"
    assert "synthesize" not in raw.lower()
    assert "fabricat" not in raw.lower()


def test_state_write_tokens_are_late_ephemeral_normal_and_revoked() -> None:
    workflow, raw = load_workflow()
    for job_name in ("agent", "publisher"):
        job = workflow["jobs"][job_name]
        writes = [
            step
            for step in token_steps(job)
            if step.get("with", {}).get("permission-contents") == "write"
            and step.get("with", {}).get("repositories") == "RSI-Task-State"
        ]
        assert len(writes) == (1 if job_name == "agent" else 3)
        for write in writes:
            assert write["with"]["skip-token-revoke"] == "true"
            assert "permission-administration" not in write["with"]
        if job_name == "agent":
            persists = [step_named(job, "Reconcile and push private State")]
            revokes = [step_named(job, "Revoke State write token")]
        else:
            persists = [
                step_named(job, "Push authority invalidation State"),
                step_named(job, "Push durable reservation State"),
                step_named(job, "Push final published State"),
            ]
            revokes = [
                step_named(job, "Revoke invalidation State token"),
                step_named(job, "Revoke reservation State token"),
                step_named(job, "Revoke final State token"),
            ]
        for persist in persists:
            assert "StateRepository" in persist["run"]
            assert "checkout_or_create" in persist["run"]
            assert "commit_and_push" in persist["run"]
            assert "--force" not in persist["run"]
            assert "git push --delete" not in persist["run"]
        for revoke in revokes:
            assert "always()" in revoke["if"]
            assert "github_operations revoke-token" in revoke["run"]
            assert "--token-env RSI_" in revoke["run"]
            assert "unset RSI_STATE_WRITE_TOKEN" in revoke["run"]

    assert "git push --force" not in raw
    assert "git push -f" not in raw


def test_prepare_only_state_changes_stage_and_push_after_every_agent_cleanup() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    prepare = step_named(agent, "Authoritative controller prepare")
    assert "state_changed" in prepare["run"]
    assert "stream.write(f\"changed=" in step_named(agent, "Apply assumption result")["run"]
    stage = step_named(agent, "Stage full private run and proposed State")
    assert "steps.prepare.outputs.state_changed == 'true'" in stage["if"]
    assert "make_tree_owner_writable(destination)" in stage["run"]
    token = step_named(agent, "Create State write token")
    assert "steps.completed.outputs.prepare_state_changed == 'true'" in token["if"]
    assert "dry_run" in token["if"]
    assert step_index(agent, "Create State write token") > step_index(
        agent, "Stop correction-two Agent processes"
    )


def test_publisher_is_separate_fresh_and_uses_durable_two_phase_tokens() -> None:
    workflow, raw = load_workflow()
    publisher = workflow["jobs"]["publisher"]
    assert publisher["env"]["PYTHONPATH"] == "${{ github.workspace }}/trusted/skills"
    assert publisher["needs"] == ["agent"]
    assert "PASS" not in publisher["if"]
    assert "REVIEWED_WITH_FINAL_CORRECTIONS" not in publisher["if"]
    assert "DRY_RUN" in publisher["if"]
    assert not [step for step in steps(publisher) if step.get("uses") == CODEX]

    for name in (
        "Checkout private Skills",
        "Checkout private State main",
        "Checkout immutable Public Harness evidence",
    ):
        assert step_named(publisher, name)["uses"] == CHECKOUT
    revalidate = step_named(publisher, "Revalidate publication inputs")
    inspect = step_named(publisher, "Inspect durable publication State")
    assert "private_run_corpus_sha256" not in inspect["run"]
    assert "validate_generated_tree_hash" in revalidate["run"]
    assert "private_run_corpus_sha256" not in revalidate["run"]
    assert 'Path("trusted/state/state.json")' in revalidate["run"]
    assert "parse_durable_generation_result" in revalidate["run"]
    assert "parse_generation_result" not in revalidate["run"].replace(
        "parse_durable_generation_result", ""
    )
    validate = step_named(publisher, "Run private static and compiler validation")
    assert "pipeline.py validate" in validate["run"]
    assert "--harness-root" in validate["run"]
    preflight = step_named(publisher, "Run authoritative publication preflight")
    assert "publication-preflight" in preflight["run"]
    assert "RSI_DISCUSSION_APP_TOKEN" in preflight["env"]
    assert "RSI_DISCUSSION_BOT_LOGIN" in preflight["env"]
    assert "expected-public-commit" in preflight["run"]
    read_only_assembly = step_named(publisher, "Preassemble private repository read-only")
    assert "assemble-publication" in read_only_assembly["run"]
    assert "--dry-run" in read_only_assembly["run"]
    assert (
        '--public-project-root "$GITHUB_WORKSPACE/trusted/public-source"'
        in read_only_assembly["run"]
    )
    assemble = step_named(publisher, "Assemble private repository")
    assert "trusted/state/controller/selected-initial-review.json" in assemble["run"]
    assert "trusted/state/controller/selected-validation-report.json" in assemble["run"]
    assert "private-run" not in assemble["run"]
    assert '--public-project-root "$GITHUB_WORKSPACE/trusted/public-source"' in assemble[
        "run"
    ]

    admin = step_named(publisher, "Create owner reservation token")
    assert admin["uses"] == APP_TOKEN
    assert admin["with"]["owner"] == "OpenRSI-Foundation"
    assert admin["with"]["permission-administration"] == "write"
    assert admin["with"]["permission-contents"] == "read"
    assert admin["with"]["skip-token-revoke"] == "true"
    assert "repositories" not in admin["with"]
    assert step_index(publisher, "Create owner reservation token") > step_index(
        publisher, "Run authoritative publication preflight"
    )
    reserve = step_named(publisher, "Create or observe bound empty repository")
    assert "reserve-publication" in reserve["run"]
    assert step_index(publisher, "Revoke owner reservation token") < step_index(
        publisher, "Push durable reservation State"
    )
    target = step_named(publisher, "Create target repository token")
    assert target["with"]["repositories"] == "${{ steps.publication.outputs.repository_name }}"
    publish = step_named(publisher, "Push content and grant author collaborator")
    assert publish["env"]["RSI_PUBLISH_TOKEN"] == "${{ steps.target-token.outputs.token }}"
    assert "complete-publication" in publish["run"]
    assert '{"permission": "push"}' in (
        ROOT / "automation/discussion_task/publish.py"
    ).read_text()
    assert step_index(publisher, "Push content and grant author collaborator") > step_index(
        publisher, "Push durable reservation State"
    )
    assert step_index(publisher, "Push final published State") > step_index(
        publisher, "Push content and grant author collaborator"
    )
    assert "post-reply" in step_named(publisher, "Post authoritative publication reply")["run"]

    assert re.search(r"(?m)^\s+administration: write$", raw) is None
    assert "permission-administration: write" in raw


def test_publisher_revalidates_live_authority_adjacent_to_each_remote_mutation() -> None:
    workflow, _ = load_workflow()
    publisher = workflow["jobs"]["publisher"]
    reservation_guard = step_named(
        publisher, "Revalidate authority before repository reservation"
    )
    content_guard = step_named(publisher, "Revalidate authority before content push")
    reserve = step_named(publisher, "Create or observe bound empty repository")
    complete = step_named(publisher, "Push content and grant author collaborator")

    assert step_index(
        publisher, "Revalidate authority before repository reservation"
    ) + 1 == step_index(publisher, "Create or observe bound empty repository")
    assert step_index(publisher, "Revalidate authority before content push") + 1 == (
        step_index(publisher, "Push content and grant author collaborator")
    )
    assert step_index(publisher, "Create owner reservation token") < step_index(
        publisher, "Revalidate authority before repository reservation"
    )
    assert step_index(publisher, "Create target repository token") < step_index(
        publisher, "Revalidate authority before content push"
    )
    for guard in (reservation_guard, content_guard):
        assert guard.get("continue-on-error") is not True
        assert "publication-preflight" in guard["run"]
        assert "--expected-binding-sha256" in guard["run"]
        assert "--expected-public-commit" in guard["run"]
        assert "--expected-validation-attestation-sha256" in guard["run"]
        assert "--expected-task-tree-sha256" in guard["run"]
        assert "AUTHORIZED" in guard["run"]
        assert "authorized" in guard["run"]
        assert "value.get('binding_sha256') != os.environ['EXPECTED_BINDING_SHA256']" in (
            guard["run"]
        )
        assert guard["env"]["RSI_DISCUSSION_APP_TOKEN"] == (
            "${{ steps.preflight-discussion-token.outputs.token }}"
        )
    assert "steps.reservation-authority.outcome == 'success'" in reserve["if"]
    assert "steps.content-authority.outcome == 'success'" in complete["if"]
    assert "only required target GitHub API transaction" in reserve["run"]
    assert "only required target GitHub API transaction" in complete["run"]


def test_blocked_and_dry_run_paths_cannot_publish_or_mutate() -> None:
    workflow, raw = load_workflow()
    agent = workflow["jobs"]["agent"]
    blocked_reply = step_named(agent, "Post authoritative BLOCKED reply")
    assert "BLOCKED" in blocked_reply["if"]
    assert "dry_run" in blocked_reply["if"]
    assert "post-reply" in blocked_reply["run"]
    assert 'kind=blocked' not in blocked_reply["run"]
    assert 'kind="$ASSUMPTION_REPLY_KIND"' in blocked_reply["run"]
    assert '--kind "$kind"' in blocked_reply["run"]

    for job_name, job in workflow["jobs"].items():
        for step in steps(job):
            if step.get("uses") == APP_TOKEN and step.get("with", {}).get(
                "permission-contents"
            ) == "write":
                if job_name == "proposal_handoff":
                    # Only a successful native Science review may enter the
                    # serialized handoff job; no dry-run model result exists.
                    assert job["needs"] == "proposal_review"
                    review_job = workflow["jobs"]["proposal_review"]
                    assert "github.event_name == 'repository_dispatch'" in review_job["if"]
                    assert "github.event.action == 'discussion_proposal_review'" in review_job["if"]
                    assert step["name"] == "Create fresh Science task dispatch token"
                    assert step["with"]["repositories"] == "RSI-Skills"
                    assert "outputs.published == 'true'" in job["if"]
                    assert "outputs.decision == 'Pass'" in job["if"]
                else:
                    assert "dry_run" in step.get("if", "") or job_name == "publisher"
        for mutation_name in (
            "Reconcile and push private State",
            "Post authoritative BLOCKED reply",
            "Post authoritative publication reply",
            "Publish private repository and grant author push",
        ):
            matching = [step for step in steps(job) if step.get("name") == mutation_name]
            for mutation in matching:
                assert "dry_run" in mutation.get("if", "") or job_name != "agent"


def test_assumption_controller_exports_and_posts_only_its_validated_reply_kind() -> None:
    workflow, _ = load_workflow()
    agent = workflow["jobs"]["agent"]
    apply = step_named(agent, "Apply assumption result")
    blocked = step_named(agent, "Post authoritative BLOCKED reply")

    assert '"reply_kind"' in apply["run"]
    assert "set(value) != common_keys" in apply["run"]
    assert (
        'set(value) != common_keys | {"reply_artifact_sha256", "reply_kind"}'
        in apply["run"]
    )
    assert 'value.get("command") != "apply-assumptions"' in apply["run"]
    assert 'reply_kind != "blocked"' in apply["run"]
    assert 'stream.write(f"reply_kind={reply_kind}\\n")' in apply["run"]
    assert blocked["env"]["ASSUMPTION_REPLY_KIND"] == (
        "${{ steps.completed.outputs.assumptions_reply_kind }}"
    )
    assert 'kind="$ASSUMPTION_REPLY_KIND"' in blocked["run"]
    assert "blocked) ;;" in blocked["run"]
    assert "blocked|internal-blocked) ;;" not in blocked["run"]
    assert 'kind=blocked' not in blocked["run"]

    event = step_named(workflow["jobs"]["agent"], "Validate dispatch payload")
    assert "dry_run" in event["run"]
    assert "repository_dispatch" in event["run"]
    assert "workflow_dispatch" in event["run"]
    assert "github.event.client_payload" not in event["run"]
    assert "${{" not in event["run"]


def test_agent_contract_uses_only_the_writable_output_root_for_task_packages() -> None:
    workflow, raw = load_workflow()
    agent = workflow["jobs"]["agent"]
    isolate = step_named(agent, "Build isolated Agent workspace")["run"]
    bind = step_named(agent, "Bind exact confirmation")["run"]
    assumptions = (ROOT / "automation/prompts/assumptions.md").read_text()
    generation = (ROOT / "automation/prompts/generate.md").read_text()

    assert "chown rsi-codex" in isolate and "agent-workspace/output" in isolate
    assert "agent-workspace/run/confirmation.md" in bind
    assert "do not begin Stage 7 or write any task/package file" in " ".join(
        assumptions.split()
    )
    assert "`output/<slug>`" in generation
    assert "Never write a task under `run/`" in " ".join(generation.split())

    for job in workflow["jobs"].values():
        for step in steps(job):
            assert "${{" not in step.get("run", ""), step.get("name")

    forbidden = (
        "docker build",
        "docker run",
        "rsi-submit",
        "solution/solve.sh",
        "tests/test.sh",
        "baseline run",
        "nvidia-smi",
    )
    for value in forbidden:
        assert value not in raw.lower()


def test_job_outputs_never_expose_private_content() -> None:
    workflow, _ = load_workflow()
    allowed = {
        "source_repository", "source_name", "state_prefix",
        "published", "decision",  # fixed validated scalar review status only
        "branch",
        "status",
        "slug",
        "preparation_sha256",
        "reply_artifact_sha256",
        "validation_sha256",
        "validation_attestation_sha256",
        "task_tree_sha256",
        "public_commit",
        "publication_binding_sha256",
    }
    for job in workflow["jobs"].values():
        assert set(job.get("outputs", {})).issubset(allowed)
    forbidden = re.compile(
        r"proposal|feedback|comment|author|token|body|prompt|result_json|review_json"
    )
    for job in workflow["jobs"].values():
        for output in job.get("outputs", {}):
            assert forbidden.search(output) is None
