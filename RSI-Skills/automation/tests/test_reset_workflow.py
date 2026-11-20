from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from automation.discussion_task.cli import Runtime, main
from automation.discussion_task.models import DiscussionComment, Phase, TaskState
from automation.discussion_task.proposal import canonical_proposal_hash

from .test_cli import (
    TOKEN,
    FakeGitHubClient,
    FakeResetStateRepository,
    configure_automatic_pass,
    reset_snapshot,
    reset_state,
    write_dispatch,
)


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/discussion-task-reset.yml"
CHECKOUT = "actions/checkout@fbc6f3992d24b796d5a048ff273f7fcc4a7b6c09"
APP_TOKEN = (
    "actions/create-github-app-token@"
    "bcd2ba49218906704ab6c1aa796996da409d3eb1"
)


def load_workflow() -> dict[str, Any]:
    value = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(value, dict)
    return value


def named_steps(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {step["name"]: step for step in job["steps"]}


def run_reset_controller(
    tmp_path: Path,
    client: FakeGitHubClient,
    stale_state: TaskState,
) -> list[str]:
    dispatch = tmp_path / "dispatch.json"
    write_dispatch(dispatch, "DC_reset")
    events: list[str] = []
    client.reset_events = events
    repository = FakeResetStateRepository(
        events,
        remote_state=reset_snapshot(stale_state),
    )
    runtime = Runtime(
        environ={
            "RSI_DISCUSSION_APP_TOKEN": TOKEN,
            "RSI_DISCUSSION_BOT_LOGIN": client.viewer,
            "RSI_STATE_WRITE_TOKEN": "state-token",
        },
        github_client_factory=lambda _: client,
        state_repository_factory=lambda root, token: repository,
    )

    assert main(
        ["reset", "--dispatch", str(dispatch), "--state-root", str(tmp_path)],
        runtime=runtime,
    ) == 0
    return events


def test_reset_workflow_cancels_the_same_discussion_task_concurrency_group() -> None:
    workflow = load_workflow()

    assert workflow["on"] == {
        "repository_dispatch": {"types": ["discussion_task_reset"]}
    }
    assert workflow["concurrency"] == {
        "group": "discussion-task-${{ github.event.client_payload.discussion_node_id }}",
        "cancel-in-progress": "true",
    }
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]) == {"reset"}


def test_reset_workflow_uses_existing_apps_with_only_required_permissions() -> None:
    workflow = load_workflow()
    job = workflow["jobs"]["reset"]
    steps = named_steps(job)

    assert "source_repository" not in job["runs-on"]  # Index resets use the AWS controls too
    assert "vars.RSI_X_CONTROL_RUNNER_ENABLED == 'true'" in job["runs-on"]
    assert '\'"ubuntu-24.04"\'' in job["runs-on"]
    assert job["permissions"] == {"contents": "read"}
    assert job["env"] == {"PYTHONPATH": "${{ github.workspace }}/trusted/skills", "RSI_SOURCE_REPOSITORY": "${{ github.event.client_payload.source_repository }}"}
    assert steps["Checkout private Skills"]["uses"] == CHECKOUT
    assert steps["Create State write token"] == {
        "name": "Create State write token",
        "id": "state-token",
        "uses": APP_TOKEN,
        "with": {
            "client-id": "${{ vars.RSI_GITHUB_APP_CLIENT_ID }}",
            "private-key": "${{ secrets.RSI_GITHUB_APP_PRIVATE_KEY }}",
            "owner": "OpenRSI-Foundation",
            "repositories": "RSI-Task-State",
            "permission-contents": "write",
        },
    }
    assert steps["Create Discussion write token"] == {
        "name": "Create Discussion write token",
        "id": "discussion-token",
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
    state_checkout = steps["Checkout private State main"]
    assert state_checkout["uses"] == CHECKOUT
    assert state_checkout["with"] == {
        "repository": "OpenRSI-Foundation/RSI-Task-State",
        "ref": "main",
        "token": "${{ steps.state-token.outputs.token }}",
        "persist-credentials": "false",
        "path": "trusted/state",
    }


def test_reset_workflow_validates_identifier_payload_then_calls_reset_controller() -> None:
    workflow = load_workflow()
    job = workflow["jobs"]["reset"]
    steps = named_steps(job)
    validate = steps["Validate reset payload"]
    execute = steps["Reset Discussion task state"]

    assert "discussion_task_reset" in validate["run"]
    assert "legacy_required = {" in validate["run"]
    assert 'required = legacy_required | {"trigger_kind"}' in validate["run"]
    assert "set(payload) not in (legacy_required, required)" in validate["run"]
    assert 'payload.get("trigger_kind", "comment") != "comment"' in validate["run"]
    assert "OpenRSI-Foundation/OpenRSI-Index" in validate["run"]
    assert execute["env"] == {
        "RSI_DISCUSSION_APP_TOKEN": "${{ steps.discussion-token.outputs.token }}",
        "RSI_DISCUSSION_BOT_LOGIN": "${{ steps.discussion-token.outputs.app-slug }}",
        "RSI_STATE_WRITE_TOKEN": "${{ steps.state-token.outputs.token }}",
    }
    assert "GIT_ASKPASS" in execute["run"]
    assert "RSI_STATE_GIT_PASSWORD" in execute["run"]
    assert "trap" in execute["run"]
    assert "python3 -m automation.discussion_task reset" in execute["run"]
    assert '--dispatch "$RUNNER_TEMP/rsi-reset/dispatch.json"' in execute["run"]
    assert '--state-root "$GITHUB_WORKSPACE/trusted/state"' in execute["run"]


def test_reset_with_stale_state_preserves_the_complete_discussion_history(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = FakeGitHubClient()
    old_pass = configure_automatic_pass(
        client,
        node_id="DC_old_pass",
        updated_at="2026-08-25T00:01:00Z",
    )
    stale_state = reset_state(client, Phase.ASSUMPTIONS)
    client.discussion = replace(
        client.discussion,
        body=client.discussion.body + "\nCurrent approved edit.",
    )
    current_pass = configure_automatic_pass(
        client,
        node_id="DC_current_pass",
        created_at="2026-08-25T00:02:00Z",
        updated_at="2026-08-25T00:03:00Z",
    )
    client.comments = [
        replace(old_pass, viewer_can_delete=True),
        replace(current_pass, viewer_can_delete=True),
        DiscussionComment(
            "DC_progress",
            "working on the current task",
            client.viewer,
            100,
            "2026-08-25T00:04:00Z",
            "2026-08-25T00:04:00Z",
            viewer_can_delete=True,
        ),
        DiscussionComment(
            "DC_reset",
            "/reset",
            "task-author",
            42,
            "2026-08-25T00:05:00Z",
            "2026-08-25T00:05:00Z",
            viewer_can_delete=True,
        ),
    ]

    original_comment_ids = tuple(item.node_id for item in client.comments)
    events = run_reset_controller(tmp_path, client, stale_state)

    assert events == ["state:128", "reply:reset-complete"]
    assert client.deletions == []
    assert tuple(item.node_id for item in client.comments[:4]) == original_comment_ids
    result = json.loads(capsys.readouterr().out)
    assert result["comments_deleted"] == 0
    assert result["reply_posted"] is True


def test_reset_with_current_reject_still_preserves_the_complete_history(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = FakeGitHubClient()
    old_pass = configure_automatic_pass(
        client,
        node_id="DC_old_pass",
        updated_at="2026-08-25T00:01:00Z",
    )
    stale_state = reset_state(client, Phase.ASSUMPTIONS)
    client.discussion = replace(
        client.discussion,
        body=client.discussion.body + "\nRejected edit.",
    )
    current_hash = canonical_proposal_hash(
        client.discussion.title,
        client.discussion.body,
    )
    current_reject = DiscussionComment(
        "DC_current_reject",
        (
            '<!-- rsi-proposal-review:{"schema":2,"decision":"Reject",'
            f'"proposal_sha256":"{current_hash}",'
            '"discussion_node_id":"D_kw128"} -->'
        ),
        client.viewer,
        100,
        "2026-08-25T00:02:00Z",
        "2026-08-25T00:03:00Z",
        viewer_can_delete=True,
    )
    client.approval = None  # type: ignore[assignment]
    client.comments = [
        replace(old_pass, viewer_can_delete=True),
        current_reject,
        DiscussionComment(
            "DC_progress",
            "work from the rejected proposal",
            client.viewer,
            100,
            "2026-08-25T00:04:00Z",
            "2026-08-25T00:04:00Z",
            viewer_can_delete=True,
        ),
        DiscussionComment(
            "DC_reset",
            "/reset",
            "task-author",
            42,
            "2026-08-25T00:05:00Z",
            "2026-08-25T00:05:00Z",
            viewer_can_delete=True,
        ),
    ]

    original_comment_ids = tuple(item.node_id for item in client.comments)
    events = run_reset_controller(tmp_path, client, stale_state)

    assert events == ["state:128", "reply:reset-complete"]
    assert client.deletions == []
    assert tuple(item.node_id for item in client.comments[:4]) == original_comment_ids
    result = json.loads(capsys.readouterr().out)
    assert result["comments_deleted"] == 0
    assert result["reply_posted"] is True
