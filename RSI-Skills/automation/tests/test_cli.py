from __future__ import annotations

import base64
import hashlib
import json
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import automation.discussion_task.cli as cli_module
from automation.discussion_task.agent_results import (
    AgentResultError,
    DecisionCategory,
    ReviewPass,
    parse_assumptions_result,
    parse_durable_generation_result,
    parse_durable_review_result,
    parse_generation_result,
    parse_review_result,
)
from automation.discussion_task.cli import Runtime, build_parser, main
from automation.discussion_task.generated_tree import (
    AssemblyManifest,
    task_tree_hash,
)
from automation.discussion_task.github_api import Discussion, HTTPResponse
from automation.discussion_task.models import (
    Approval,
    Confirmation,
    DiscussionComment,
    FinalStatus,
    Phase,
    Publication,
    PublicRevision,
    Skills,
    Source,
    TaskState,
)
from automation.discussion_task.proposal import canonical_proposal_hash
from automation.discussion_task.publish import Publisher
from automation.discussion_task.state_git import CommandResult

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).with_name("fixtures")
TOKEN = "discussion-token-never-print"
PUBLISH_TOKEN = "publication-token-never-print"
PRIVATE_PROPOSAL = (
    "PRIVATE_PROPOSAL_SENTINEL: Build a deterministic metric task without executing it."
)
PRIVATE_ERROR = "PRIVATE_ERROR_PAYLOAD_NEVER_PRINT"
SKILLS_COMMIT = "a" * 40
PUBLIC_COMMIT = "b" * 40
AUTOMATIC_FLOW_BASE_SKILLS_COMMIT = "cd4f785b007ee156917c825456c0ea96cd9f5683"


def load_fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def write_json(path: Path, value: object) -> None:
    path.write_text(
        json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def contributor_assumption_blocker(
    question: str = "Which fixed scientific metric should evaluation use?",
    impact: str = "The answer fixes the evaluator reward.",
) -> dict[str, object]:
    public = f"{question}\n\nImpact: {impact}"
    return {
        "status": "BLOCKED",
        "confirmation_markdown": "",
        "blockers": [public],
        "blocker_kind": "CONTRIBUTOR_INPUT",
        "decision_category": "CONTRIBUTOR_EVALUATION_REWARD",
        "contract_area": "EVALUATION_REWARD",
        "blocker_basis": {
            "proposal_gap_or_contradiction": "The accepted proposal names no scientific metric.",
            "official_evidence_gap": "No immutable source selects a metric.",
            "material_resolutions": ["Use exact match.", "Use normalized accuracy."],
            "no_default_reason": "The choice changes the scientific contract.",
            "public_question": question,
            "decision_impact": impact,
        },
        "public_blocker": public,
    }


def contributor_generation_blocker() -> dict[str, object]:
    result = contributor_assumption_blocker()
    for field in ("status", "confirmation_markdown", "blockers"):
        result.pop(field)
    return result


def discussion_from_fixture() -> Discussion:
    value = load_fixture("accepted-discussion.json")["discussion"]
    return Discussion(**value)


def comments_from_fixture() -> list[DiscussionComment]:
    return [
        DiscussionComment(**value)
        for value in load_fixture("comments.json")["comments"]
    ]


class FakeGitHubClient:
    def __init__(self) -> None:
        fixture = load_fixture("accepted-discussion.json")
        self.discussion = discussion_from_fixture()
        self.approval = Approval(**fixture["approval"])
        self.comments = comments_from_fixture()[:2]
        self.viewer = fixture["viewer_login"]
        self.owners: frozenset[tuple[str, int]] = frozenset()
        self.fetches = 0
        self.upserts: list[dict[str, object]] = []
        self.deletions: list[tuple[str, ...]] = []
        self.reset_events: list[str] | None = None

    @property
    def viewer_login(self) -> str:
        self.fetches += 1
        return self.viewer

    def fetch_discussion(self, number: int, *, expected_node_id: str) -> Discussion:
        self.fetches += 1
        assert number == self.discussion.number
        assert expected_node_id == self.discussion.node_id
        return self.discussion

    def fetch_all_comments(
        self,
        discussion: Discussion,
        *,
        triggering_node_id: str,
        allow_missing_trigger: bool = False,
    ) -> tuple[DiscussionComment, ...]:
        self.fetches += 1
        assert discussion == self.discussion
        assert allow_missing_trigger or triggering_node_id in {
            item.node_id for item in self.comments
        }
        return tuple(self.comments)

    def find_current_approval(
        self,
        discussion: Discussion,
        comments: Sequence[DiscussionComment],
    ) -> Approval | None:
        self.fetches += 1
        assert discussion == self.discussion
        assert tuple(comments) == tuple(self.comments)
        return self.approval

    def fetch_organization_owners(
        self, organization: str
    ) -> frozenset[tuple[str, int]]:
        self.fetches += 1
        assert organization == "OpenRSI-Foundation"
        return self.owners

    def upsert_task_reply(
        self,
        discussion_node_id: str,
        comments: Sequence[DiscussionComment],
        *,
        kind: str,
        version: int,
        triggering_comment_node_id: str | None,
        body: str,
    ) -> str:
        if self.reset_events is not None:
            self.reset_events.append(f"reply:{kind}")
        self.upserts.append(
            {
                "discussion_node_id": discussion_node_id,
                "comments": tuple(comments),
                "kind": kind,
                "version": version,
                "triggering_comment_node_id": triggering_comment_node_id,
                "body": body,
            }
        )
        reply_id = f"DC_reply_{len(self.upserts)}"
        self.comments.append(
            DiscussionComment(
                node_id=reply_id,
                body=body,
                author_login=self.viewer,
                author_id=100,
                created_at="2026-08-25T00:10:00Z",
                updated_at="2026-08-25T00:10:00Z",
            )
        )
        return reply_id

    def delete_discussion_comments(
        self, comments: Sequence[DiscussionComment]
    ) -> tuple[str, ...]:
        node_ids = tuple(item.node_id for item in comments)
        self.deletions.append(node_ids)
        if self.reset_events is not None:
            self.reset_events.append("comments:" + ",".join(node_ids))
        return node_ids


class FakeResetStateRepository:
    def __init__(
        self,
        events: list[str],
        *,
        branch_existed: bool = True,
        remote_state: object | None = None,
    ) -> None:
        self.events = events
        self.branch_existed = branch_existed
        self.remote_state = remote_state
        self.reads: list[int] = []
        self.numbers: list[int] = []
        self.expected_heads: list[str | None] = []

    def read_remote_state(self, discussion_number: int) -> object | None:
        self.reads.append(discussion_number)
        return self.remote_state

    def delete_remote_branch(
        self,
        discussion_number: int,
        *,
        expected_head: str | None,
    ) -> bool:
        self.numbers.append(discussion_number)
        self.expected_heads.append(expected_head)
        self.events.append(f"state:{discussion_number}")
        return self.branch_existed


def reset_state(client: FakeGitHubClient, phase: Phase) -> TaskState:
    published = phase is Phase.PUBLISHED
    return TaskState(
        schema=1,
        source=Source(
            "OpenRSI-Foundation/OpenRSI-Index",
            128,
            "D_kw128",
            "https://github.com/OpenRSI-Foundation/OpenRSI-Index/discussions/128",
            "task-author",
            42,
        ),
        proposal=client.approval,
        skills=Skills("OpenRSI-Foundation/RSI-Skills", SKILLS_COMMIT),
        public=PublicRevision("OpenRSI-Foundation/OpenRSI-Index", PUBLIC_COMMIT),
        phase=phase,
        result=FinalStatus.PASS if published else None,
        processed_comment_ids=("DC_start",),
        confirmation=(
            Confirmation(1, "c" * 64, "DC_confirm")
            if published
            else Confirmation(0, None, None)
        ),
        publication=(
            Publication(
                "metric-task-d128",
                "1",
                "https://github.com/OpenRSI-Foundation/metric-task-d128",
                "d" * 64,
            )
            if published
            else Publication(None, None, None, None)
        ),
    )


def reset_snapshot(state: TaskState, commit: str = "e" * 40) -> SimpleNamespace:
    return SimpleNamespace(
        commit=commit,
        body=(json.dumps(state.to_dict()) + "\n").encode(),
    )


class RaisingGitHubClient(FakeGitHubClient):
    def fetch_discussion(self, number: int, *, expected_node_id: str) -> Discussion:
        raise RuntimeError(TOKEN + PRIVATE_PROPOSAL + PRIVATE_ERROR)


def test_reset_cli_deletes_only_state_then_posts_completion_and_keeps_history(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dispatch = tmp_path / "dispatch.json"
    write_json(
        dispatch,
        {
            "source_repository": "OpenRSI-Foundation/OpenRSI-Index",
            "discussion_number": 128,
            "discussion_node_id": "D_kw128",
            "triggering_comment_node_id": "DC_reset",
        },
    )
    events: list[str] = []
    client = FakeGitHubClient()
    client.comments = [
        DiscussionComment(
            "DC_early_task",
            "/task",
            "task-author",
            42,
            "2026-08-24T23:59:00Z",
            "2026-08-24T23:59:00Z",
            viewer_can_delete=True,
        ),
        DiscussionComment(
            "DC_review",
            "accepted proposal",
            "review-bot",
            100,
            "2026-08-25T00:00:00Z",
            "2026-08-25T00:00:00Z",
            viewer_can_delete=True,
        ),
        DiscussionComment(
            "DC_start",
            "/task",
            "task-author",
            42,
            "2026-08-25T00:01:00Z",
            "2026-08-25T00:01:00Z",
            viewer_can_delete=True,
        ),
        DiscussionComment(
            "DC_bot",
            "working",
            "review-bot",
            100,
            "2026-08-25T00:02:00Z",
            "2026-08-25T00:02:00Z",
            viewer_can_delete=True,
        ),
        DiscussionComment(
            "DC_reset",
            "/reset",
            "task-author",
            42,
            "2026-08-25T00:03:00Z",
            "2026-08-25T00:03:00Z",
            viewer_can_delete=True,
        ),
    ]
    original_comments = tuple(client.comments)
    client.reset_events = events
    state = FakeResetStateRepository(
        events,
        remote_state=reset_snapshot(reset_state(client, Phase.ASSUMPTIONS)),
    )
    runtime = Runtime(
        environ={
            "RSI_DISCUSSION_APP_TOKEN": TOKEN,
            "RSI_DISCUSSION_BOT_LOGIN": client.viewer,
            "RSI_STATE_WRITE_TOKEN": "state-token",
        },
        github_client_factory=lambda _: client,
        state_repository_factory=lambda root, token: state,
    )

    assert main(
        ["reset", "--dispatch", str(dispatch), "--state-root", str(tmp_path)],
        runtime=runtime,
    ) == 0

    assert events == ["state:128", "reply:reset-complete"]
    assert state.numbers == [128]
    assert state.expected_heads == ["e" * 40]
    assert client.deletions == []
    assert tuple(client.comments[: len(original_comments)]) == original_comments
    assert len(client.upserts) == 1
    assert client.upserts[0]["kind"] == "reset-complete"
    assert client.upserts[0]["triggering_comment_node_id"] == "DC_reset"
    assert "Send a plain `/task` to start a fresh assumptions pass" in str(
        client.upserts[0]["body"]
    )
    assert json.loads(capsys.readouterr().out) == {
        "ok": True,
        "command": "reset",
        "state_branch_deleted": True,
        "comments_deleted": 0,
        "reply_posted": True,
    }


def test_automatic_pass_reset_cli_preserves_the_complete_discussion_history(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dispatch = tmp_path / "dispatch.json"
    write_dispatch(dispatch, "DC_reset")
    events: list[str] = []
    client = FakeGitHubClient()
    marker = configure_automatic_pass(client)
    client.comments = [
        marker,
        DiscussionComment(
            "DC_progress",
            "working",
            client.viewer,
            100,
            "2026-08-25T00:02:00Z",
            "2026-08-25T00:02:00Z",
            viewer_can_delete=True,
        ),
        DiscussionComment(
            "DC_reset",
            "/reset",
            "task-author",
            42,
            "2026-08-25T00:03:00Z",
            "2026-08-25T00:03:00Z",
            viewer_can_delete=True,
        ),
    ]
    client.reset_events = events
    state = FakeResetStateRepository(
        events,
        remote_state=reset_snapshot(reset_state(client, Phase.ASSUMPTIONS)),
    )
    current_runtime = Runtime(
        environ={
            "RSI_DISCUSSION_APP_TOKEN": TOKEN,
            "RSI_DISCUSSION_BOT_LOGIN": client.viewer,
            "RSI_STATE_WRITE_TOKEN": "state-token",
        },
        github_client_factory=lambda _: client,
        state_repository_factory=lambda root, token: state,
    )

    assert main(
        ["reset", "--dispatch", str(dispatch), "--state-root", str(tmp_path)],
        runtime=current_runtime,
    ) == 0

    assert events == ["state:128", "reply:reset-complete"]
    assert client.deletions == []
    assert tuple(item.node_id for item in client.comments[:3]) == (
        marker.node_id,
        "DC_progress",
        "DC_reset",
    )
    result = json.loads(capsys.readouterr().out)
    assert result["comments_deleted"] == 0
    assert result["reply_posted"] is True


def test_reset_cli_replay_posts_completion_when_state_is_already_absent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dispatch = tmp_path / "dispatch.json"
    write_dispatch(dispatch, "DC_reset")
    events: list[str] = []
    client = FakeGitHubClient()
    client.comments = [
        DiscussionComment(
            "DC_reset",
            "/reset",
            "task-author",
            42,
            "2026-08-25T00:03:00Z",
            "2026-08-25T00:03:00Z",
        ),
    ]
    client.reset_events = events
    state = FakeResetStateRepository(
        events,
        branch_existed=False,
        remote_state=None,
    )
    runtime = Runtime(
        environ={
            "RSI_DISCUSSION_APP_TOKEN": TOKEN,
            "RSI_DISCUSSION_BOT_LOGIN": client.viewer,
            "RSI_STATE_WRITE_TOKEN": "state-token",
        },
        github_client_factory=lambda _: client,
        state_repository_factory=lambda root, token: state,
    )

    assert main(
        ["reset", "--dispatch", str(dispatch), "--state-root", str(tmp_path)],
        runtime=runtime,
    ) == 0

    assert events == ["state:128", "reply:reset-complete"]
    assert client.deletions == []
    assert client.upserts[0]["version"] == 0
    assert json.loads(capsys.readouterr().out) == {
        "ok": True,
        "command": "reset",
        "state_branch_deleted": False,
        "comments_deleted": 0,
        "reply_posted": True,
    }


def test_reset_cli_does_not_require_permission_to_delete_preserved_comments(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dispatch = tmp_path / "dispatch.json"
    write_json(
        dispatch,
        {
            "source_repository": "OpenRSI-Foundation/OpenRSI-Index",
            "discussion_number": 128,
            "discussion_node_id": "D_kw128",
            "triggering_comment_node_id": "DC_reset",
        },
    )
    events: list[str] = []
    client = FakeGitHubClient()
    client.comments = [
        DiscussionComment(
            "DC_review",
            "accepted review",
            "review-bot",
            100,
            "2026-08-24T23:59:00Z",
            "2026-08-24T23:59:00Z",
            viewer_can_delete=True,
        ),
        DiscussionComment(
            "DC_start",
            "/task",
            "task-author",
            42,
            "2026-08-25T00:00:00Z",
            "2026-08-25T00:00:00Z",
            viewer_can_delete=False,
        ),
        DiscussionComment(
            "DC_reset",
            "/reset",
            "task-author",
            42,
            "2026-08-25T00:01:00Z",
            "2026-08-25T00:01:00Z",
            viewer_can_delete=True,
        ),
    ]
    state = FakeResetStateRepository(
        events,
        remote_state=reset_snapshot(reset_state(client, Phase.ASSUMPTIONS)),
    )
    runtime = Runtime(
        environ={
            "RSI_DISCUSSION_APP_TOKEN": TOKEN,
            "RSI_DISCUSSION_BOT_LOGIN": client.viewer,
            "RSI_STATE_WRITE_TOKEN": "state-token",
        },
        github_client_factory=lambda _: client,
        state_repository_factory=lambda root, token: state,
    )

    assert main(
        ["reset", "--dispatch", str(dispatch), "--state-root", str(tmp_path)],
        runtime=runtime,
    ) == 0

    assert events == ["state:128"]
    assert client.deletions == []
    assert client.upserts[0]["kind"] == "reset-complete"
    assert json.loads(capsys.readouterr().out)["comments_deleted"] == 0


def test_reset_cli_refuses_published_state_without_deleting_any_history(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dispatch = tmp_path / "dispatch.json"
    write_json(
        dispatch,
        {
            "source_repository": "OpenRSI-Foundation/OpenRSI-Index",
            "discussion_number": 128,
            "discussion_node_id": "D_kw128",
            "triggering_comment_node_id": "DC_reset",
        },
    )
    client = FakeGitHubClient()
    client.comments = [
        DiscussionComment(
            "DC_start",
            "/task",
            "task-author",
            42,
            "2026-08-25T00:01:00Z",
            "2026-08-25T00:01:00Z",
            viewer_can_delete=True,
        ),
        DiscussionComment(
            "DC_reset",
            "/reset",
            "task-author",
            42,
            "2026-08-25T00:02:00Z",
            "2026-08-25T00:02:00Z",
            viewer_can_delete=True,
        ),
    ]
    events: list[str] = []
    state = FakeResetStateRepository(
        events,
        remote_state=reset_snapshot(reset_state(client, Phase.PUBLISHED)),
    )
    runtime = Runtime(
        environ={
            "RSI_DISCUSSION_APP_TOKEN": TOKEN,
            "RSI_DISCUSSION_BOT_LOGIN": client.viewer,
            "RSI_STATE_WRITE_TOKEN": "state-token",
        },
        github_client_factory=lambda _: client,
        state_repository_factory=lambda root, token: state,
    )

    assert main(
        ["reset", "--dispatch", str(dispatch), "--state-root", str(tmp_path)],
        runtime=runtime,
    ) == 0

    assert state.reads == [128]
    assert state.numbers == []
    assert events == []
    assert client.deletions == []
    assert len(client.upserts) == 1
    assert client.upserts[0]["kind"] == "reset-denied"
    assert client.upserts[0]["triggering_comment_node_id"] == "DC_reset"
    assert "already been published and cannot be reset" in str(
        client.upserts[0]["body"]
    )
    assert json.loads(capsys.readouterr().out) == {
        "ok": True,
        "command": "reset",
        "reset": False,
        "reason": "published",
    }


class FakePublishHTTP:
    def __init__(self, responses: list[HTTPResponse]) -> None:
        self.responses = responses
        self.requests: list[dict[str, Any]] = []

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> HTTPResponse:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "json": None if body is None else json.loads(body),
            }
        )
        return self.responses.pop(0)


class FakePublishRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], Path, dict[str, str]]] = []

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        self.calls.append((tuple(argv), cwd, dict(env or {})))
        return CommandResult(0, "", "")


def http_response(value: object, status: int = 200) -> HTTPResponse:
    return HTTPResponse(status, json.dumps(value).encode())


def repository_payload(size: int = 0) -> dict[str, object]:
    return {
        "id": 9001,
        "name": "metric-task-d128",
        "full_name": "OpenRSI-Foundation/metric-task-d128",
        "private": True,
        "visibility": "private",
        "owner": {"login": "OpenRSI-Foundation"},
        "html_url": "https://github.com/OpenRSI-Foundation/metric-task-d128",
        "clone_url": "https://github.com/OpenRSI-Foundation/metric-task-d128.git",
        "default_branch": "main",
        "size": size,
    }


def provenance_payload(repository: Path) -> dict[str, object]:
    content = (repository / ".rsi/provenance.json").read_bytes()
    return {
        "type": "file",
        "name": "provenance.json",
        "path": ".rsi/provenance.json",
        "encoding": "base64",
        "content": base64.b64encode(content).decode(),
        "sha": "d" * 40,
    }


def runtime(
    github: FakeGitHubClient,
    *,
    publisher_factory: Callable[..., Publisher] | None = None,
    extra_environ: Mapping[str, str] | None = None,
) -> Runtime:
    environ = {
        "RSI_DISCUSSION_APP_TOKEN": TOKEN,
        "RSI_DISCUSSION_BOT_LOGIN": github.viewer,
        "RSI_PUBLISH_TOKEN": PUBLISH_TOKEN,
    }
    environ.update(extra_environ or {})
    return Runtime(
        environ=environ,
        github_client_factory=lambda token: github,
        publisher_factory=publisher_factory,
        private_project_root=ROOT,
    )


def invoke(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    current_runtime: Runtime,
    *,
    expected_code: int = 0,
) -> tuple[dict[str, object], str]:
    code = main(argv, runtime=current_runtime)
    captured = capsys.readouterr()
    assert code == expected_code, (captured.out, captured.err)
    assert captured.out.endswith("\n")
    assert captured.out.count("\n") == 1
    payload = json.loads(captured.out)
    assert type(payload) is dict
    for secret in (TOKEN, PUBLISH_TOKEN, PRIVATE_PROPOSAL, PRIVATE_ERROR):
        assert secret not in captured.out
        assert secret not in captured.err
    return payload, captured.err


def command_paths(tmp_path: Path) -> dict[str, Path]:
    private = tmp_path / "private"
    private.mkdir(parents=True)
    agent = private / "agent"
    agent.mkdir()
    output = private / "output"
    output.mkdir()
    public_project = tmp_path / "public"
    harness = public_project / "RSI-Harness"
    (harness / "src/rsi_harness").mkdir(parents=True)
    (harness / "logs/runs").mkdir(parents=True)
    (harness / "pyproject.toml").write_text("[project]\nname = 'rsi-harness'\n")
    (harness / "uv.lock").write_text("version = 1\n")
    (harness / "src/rsi_harness/__init__.py").write_text("__version__ = 'test'\n")
    (harness / "logs/runs/.gitkeep").write_bytes(b"")
    return {
        "private": private,
        "state": private / "state.json",
        "dispatch": private / "dispatch.json",
        "preparation": private / "preparation.json",
        "proposal": private / "proposal.md",
        "feedback": private / "feedback.json",
        "comments": private / "comments.json",
        "confirmation": agent / "confirmation.md",
        "assumptions_binding": agent / "assumptions-result-binding.json",
        "evidence": agent / "evidence.md",
        "assumptions": agent / "assumptions.md",
        "handoff": agent / "handoff.md",
        "public_reply": agent / "public-reply.json",
        "generation_ledger": agent / "generation-result.json",
        "review_ledger": agent / "reviews.json",
        "run": private / "run",
        "attestation": private / "validation-attestation.json",
        "validation_report": private / "validation-report.json",
        "output": output,
        "public_project": public_project,
        "repository": private / "repository",
        "manifest": private / "publication-manifest.json",
}


def write_validation_attestation(
    paths: dict[str, Path],
    *,
    generation_result: Path = FIXTURES / "generation-result.json",
    initial_review: Path | None = FIXTURES / "review-pass.json",
    rereview: Path | None = None,
    final_correction_performed: bool = False,
    correction_count: int = 0,
) -> str:
    if not paths["validation_report"].exists():
        write_json(
            paths["validation_report"],
            {
                "ok": True,
                "task_dir": str(paths["output"] / "metric-task"),
                "errors": 0,
                "warnings": 0,
                "findings": [],
                "compiler": {"status": "passed", "detail": "compiled"},
            },
        )
    value = {
        "schema": 1,
        "public_commit": PUBLIC_COMMIT,
        "task_tree_sha256": task_tree_hash(paths["output"] / "metric-task"),
        "generation_result_sha256": sha256_file(generation_result),
        "initial_review_sha256": (
            None if initial_review is None else sha256_file(initial_review)
        ),
        "rereview_sha256": None if rereview is None else sha256_file(rereview),
        "final_correction_performed": final_correction_performed,
        "correction_count": correction_count,
        "validation_report_sha256": sha256_file(paths["validation_report"]),
        "validation_exit_code": 0,
        "static_validation": {
            "command": "controller static validator metric-task",
            "result": "PASS",
        },
        "compiler_validation": {
            "command": "Harness compiler metric-task",
            "result": "PASS",
        },
    }
    write_json(paths["attestation"], value)
    return sha256_file(paths["attestation"])


def validation_attestation_args(
    paths: dict[str, Path], *, assembly: bool = False
) -> list[str]:
    if not paths["attestation"].exists():
        write_validation_attestation(paths)
    result = [
        "--validation-report",
        str(paths["validation_report"]),
        "--validation-attestation",
        str(paths["attestation"]),
        "--expected-validation-attestation-sha256",
        sha256_file(paths["attestation"]),
    ]
    if assembly:
        result.extend(
            [
                "--expected-task-tree-sha256",
                task_tree_hash(paths["output"] / "metric-task"),
            ]
        )
    return result


def write_dispatch(
    path: Path,
    trigger: str,
    *,
    trigger_kind: str | None = None,
) -> None:
    value = dict(load_fixture("accepted-discussion.json")["dispatch"])
    value["triggering_comment_node_id"] = trigger
    if trigger_kind is not None:
        value["trigger_kind"] = trigger_kind
    write_json(path, value)


def configure_automatic_pass(
    github: FakeGitHubClient,
    *,
    node_id: str = "DC_pass",
    created_at: str = "2026-08-25T00:00:00Z",
    updated_at: str = "2026-08-25T00:01:00Z",
) -> DiscussionComment:
    proposal_sha256 = canonical_proposal_hash(
        github.discussion.title, github.discussion.body
    )
    marker = DiscussionComment(
        node_id=node_id,
        body=(
            '<!-- rsi-proposal-review:{"schema":2,"decision":"Pass",'
            f'"proposal_sha256":"{proposal_sha256}",'
            f'"discussion_node_id":"{github.discussion.node_id}"}} -->'
        ),
        author_login=github.viewer,
        author_id=100,
        created_at=created_at,
        updated_at=updated_at,
    )
    github.approval = Approval(proposal_sha256, "Pass", node_id)
    github.comments = [marker]
    return marker


def prepare_args(paths: dict[str, Path], *, dry_run: bool = False) -> list[str]:
    result = [
        "prepare",
        "--dispatch",
        str(paths["dispatch"]),
        "--state",
        str(paths["state"]),
        "--preparation-out",
        str(paths["preparation"]),
        "--proposal-out",
        str(paths["proposal"]),
        "--feedback-out",
        str(paths["feedback"]),
        "--comments-out",
        str(paths["comments"]),
        "--skills-commit",
        SKILLS_COMMIT,
        "--public-commit",
        PUBLIC_COMMIT,
    ]
    return result + (["--dry-run"] if dry_run else [])


def apply_assumptions_args(
    paths: dict[str, Path], result: Path, *, dry_run: bool = False
) -> list[str]:
    argv = [
        "apply-assumptions",
        "--state",
        str(paths["state"]),
        "--preparation",
        str(paths["preparation"]),
        "--expected-preparation-sha256",
        sha256_file(paths["preparation"]),
        "--result",
        str(result),
        "--proposal",
        str(paths["proposal"]),
        "--feedback",
        str(paths["feedback"]),
        "--comments",
        str(paths["comments"]),
        "--output-root",
        str(paths["output"]),
        "--confirmation-out",
        str(paths["confirmation"]),
        "--evidence-out",
        str(paths["evidence"]),
        "--assumptions-out",
        str(paths["assumptions"]),
        "--handoff-out",
        str(paths["handoff"]),
        "--public-reply-out",
        str(paths["public_reply"]),
    ]
    return argv + (["--dry-run"] if dry_run else [])


def apply_blocked_assumptions(
    paths: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    current_runtime: Runtime,
) -> dict[str, object]:
    result_path = paths["private"] / "blocked-assumptions.json"
    result = load_fixture("assumptions-result.json")
    result.update(contributor_assumption_blocker())
    write_json(result_path, result)
    payload, _ = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
    )
    return payload


def make_task_output(output: Path, slug: str = "metric-task") -> None:
    required = {
        "task.toml": "version = '1'\n",
        "instruction.md": "Return the exact metric.\n",
        "README.md": "# Metric task\n",
        "environment/Dockerfile": "FROM scratch\n",
        "tests/test.sh": "#!/bin/sh\nexit 0\n",
        "solution/solve.sh": "#!/bin/sh\nexit 0\n",
    }
    for relative, body in required.items():
        target = output / slug / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    (output / slug / "tests/test.sh").chmod(0o755)
    (output / slug / "solution/solve.sh").chmod(0o755)


def advance_to_confirmed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    github: FakeGitHubClient,
) -> dict[str, Path]:
    paths = command_paths(tmp_path)
    current_runtime = runtime(github)
    write_dispatch(paths["dispatch"], "DC_start")
    github.comments = comments_from_fixture()[:2]
    invoke(capsys, prepare_args(paths), current_runtime)
    payload, _ = invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    assert payload["phase"] == "CONFIRMED"
    assert payload["auto_bound"] is True
    return paths


def advance_to_stale(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    github: FakeGitHubClient,
) -> tuple[dict[str, Path], Runtime]:
    paths = command_paths(tmp_path)
    current_runtime = runtime(github)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    preparation = json.loads(paths["preparation"].read_text())
    candidate = TaskState.from_dict(preparation["candidate_state"])
    stale = replace(
        candidate,
        phase=Phase.STALE_PROPOSAL,
        processed_comment_ids=tuple(preparation["plan"]["processed_comment_ids"]),
    )
    write_json(paths["state"], stale.to_dict())
    write_json(
        paths["public_reply"],
        {
            "schema": 1,
            "kind": "stale-proposal",
            "discussion_node_id": stale.source.discussion_node_id,
            "confirmation_version": stale.confirmation.version,
            "source_result_sha256": "a" * 64,
            "text": "",
        },
    )
    return paths, current_runtime


def test_parser_exposes_exact_worker_subcommands_and_help() -> None:
    parser = build_parser()
    subparsers = next(
        action for action in parser._actions if getattr(action, "choices", None)
    )
    assert set(subparsers.choices) == {
        "post-failure",
        "prepare",
        "apply-assumptions",
        "bind-confirmation",
        "apply-generation",
        "build-blocked-reply",
        "assemble-publication",
        "build-publication-binding",
        "inspect-publication",
        "publication-preflight",
        "invalidate-publication",
        "reserve-publication",
        "apply-publication-reservation",
        "complete-publication",
        "finalize-publication",
        "publish",
        "post-reply",
        "reset",
    }
    assert "private Discussion task worker" in parser.format_help()
    assert "--dry-run" in subparsers.choices["prepare"].format_help()
    assert "--dry-run" in subparsers.choices["publish"].format_help()


@pytest.mark.parametrize("environment_dispatch", [False, True])
def test_failure_reply_needs_no_state_and_keeps_full_agent_feedback(tmp_path, capsys, environment_dispatch):
    github = FakeGitHubClient()
    dispatch = tmp_path / "dispatch.json"
    write_dispatch(dispatch, "DC_start")
    error = tmp_path / "workflow-error.json"
    write_json(error, {"command": "prepare", "details": "State fetch failed: connection reset"})
    report = tmp_path / "assumptions-result.json"
    write_json(report, {"evidence_markdown": "Full official evidence", "public_blocker": "Complete explanation, including proposed alternatives"})
    current_runtime = runtime(github, extra_environ={
        "RSI_FAILURE_DISPATCH_JSON": dispatch.read_text(),
        "GITHUB_REPOSITORY": "OpenRSI-Foundation/RSI-Skills", "GITHUB_RUN_ID": "71",
    })
    argv = ["post-failure", "--workflow-error", str(error), "--agent-result", str(report),
            "--failed-step", "Authoritative controller prepare"]
    if not environment_dispatch:
        argv += ["--dispatch", str(dispatch)]
    dry, _ = invoke(capsys, argv + ["--dry-run"], current_runtime)
    assert not dry["posted"] and not github.upserts
    payload, _ = invoke(capsys, argv, current_runtime)
    assert payload["posted"]
    body = github.upserts[-1]["body"]
    for text in ("Authoritative controller prepare", "connection reset", "Full official evidence",
                 "Complete explanation, including proposed alternatives", "Structured Agent report error",
                 "actions/runs/71", "reply `/task retry`", "rerun the failed workflow"):
        assert text in body
    replay, _ = invoke(capsys, argv, current_runtime)
    assert replay["replayed"] and len(github.upserts) == 1


def test_controller_prepare_diagnostic_survives_missing_state(tmp_path, capsys):
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    github.approval = None
    github.comments = [github.comments[1]]
    diagnostic_root = tmp_path / "new-controller-directory"
    current_runtime = runtime(github, extra_environ={"RSI_CONTROLLER_ROOT": str(diagnostic_root)})
    invoke(capsys, prepare_args(paths), current_runtime, expected_code=4)
    diagnostic = json.loads((diagnostic_root / "workflow-error.json").read_text())
    assert diagnostic["command"] == "prepare"
    assert "approval" in diagnostic["details"].lower()
    assert not paths["state"].exists()
    invoke(capsys, ["post-failure", "--dispatch", str(paths["dispatch"]),
                   "--workflow-error", str(diagnostic_root / "workflow-error.json")], current_runtime)
    assert diagnostic["details"] in github.upserts[-1]["body"]


def test_first_feedback_command_prepares_assumptions_without_prior_state(tmp_path, capsys):
    github = FakeGitHubClient()
    github.comments = [comments_from_fixture()[0], comments_from_fixture()[2]]
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_feedback")

    payload, _ = invoke(capsys, prepare_args(paths), runtime(github))

    assert payload["mode"] == "ASSUME"
    assert "score exact integer output" in paths["feedback"].read_text()
    preparation = cli_module._read_preparation(str(paths["preparation"]), sha256_file(paths["preparation"]))
    assert preparation["plan"]["feedback"] == ["score exact integer output"]


@pytest.mark.parametrize("mutation", ["unauthorized", "edited"])
def test_failure_reply_retains_author_and_trigger_authority(tmp_path, capsys, mutation):
    github = FakeGitHubClient()
    dispatch = tmp_path / "dispatch.json"
    write_dispatch(dispatch, "DC_start")
    trigger = github.comments[1]
    if mutation == "unauthorized":
        trigger = replace(trigger, author_login="outsider", author_id=999)
    else:
        trigger = replace(trigger, updated_at="2026-08-25T00:02:00Z")
    github.comments[1] = trigger
    invoke(capsys, ["post-failure", "--dispatch", str(dispatch)], runtime(github), expected_code=4)
    assert not github.upserts


def test_fixture_lifecycle_reconciles_feedback_reconfirmation_and_real_manifest(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    fixtures = comments_from_fixture()

    write_dispatch(paths["dispatch"], "DC_start")
    github.comments = fixtures[:2]
    payload, _ = invoke(capsys, prepare_args(paths), current_runtime)
    assert payload == {
        "changed": True,
        "command": "prepare",
        "dry_run": False,
        "mode": "ASSUME",
        "ok": True,
        "preparation_sha256": sha256_file(paths["preparation"]),
        "state_changed": False,
    }
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    first = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert first.confirmation.version == 1
    assert first.confirmation.confirmed_by_comment_id == "DC_start"
    assert paths["handoff"].read_text() == load_fixture("assumptions-result.json")[
        "handoff_markdown"
    ]

    make_task_output(paths["output"])
    payload, _ = invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        current_runtime,
    )
    assert payload["result"] == "PASS"
    assert payload["phase"] == "PUBLISHING"

    payload, _ = invoke(
        capsys,
        [
            "assemble-publication",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(paths["generation_ledger"]),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths, assembly=True),
            "--output-root",
            str(paths["output"]),
            "--private-project-root",
            str(ROOT),
            "--public-project-root",
            str(paths["public_project"]),
            "--destination",
            str(paths["repository"]),
            "--manifest-out",
            str(paths["manifest"]),
        ],
        current_runtime,
    )
    assert payload["assembled"] is True
    manifest_json = json.loads(paths["manifest"].read_text())
    assert manifest_json["schema"] == 3
    assert manifest_json["slug"] == "metric-task"
    assert len(manifest_json["task_tree_sha256"]) == 64
    assert (paths["repository"] / ".agents/skills/harbor-task-validator/SKILL.md").is_file()

    stale, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
        expected_code=3,
    )
    assert stale == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"


def test_corrected_internal_review_can_complete_publication(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])

    generation_path = paths["private"] / "generation-one.json"
    generation = load_fixture("generation-result.json")
    generation["correction_count"] = 1
    write_json(generation_path, generation)

    initial_path = paths["private"] / "initial-internal.json"
    initial = load_fixture("review-pass.json")
    initial.update(
        {
            "decision": "BLOCKED",
            "blocker_kind": "INTERNAL",
            "decision_category": "IMPLEMENTATION_WORKFLOW",
            "public_blocker": "The generated entrypoint requires an implementation repair.",
            "findings": [
                {
                    "severity": "BLOCKER",
                    "evidence": "The generated entrypoint is unreachable.",
                    "requirement": "The task must expose a reachable entrypoint.",
                    "required_correction": "Repair the generated entrypoint.",
                }
            ],
        }
    )
    write_json(initial_path, initial)

    rereview_path = paths["private"] / "rereview-pass.json"
    rereview = load_fixture("review-pass.json")
    rereview["review_pass"] = "RE-REVIEW"
    write_json(rereview_path, rereview)

    write_validation_attestation(
        paths,
        generation_result=generation_path,
        initial_review=initial_path,
        rereview=rereview_path,
        correction_count=1,
    )
    applied, _ = invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(generation_path),
            "--initial-review",
            str(initial_path),
            "--rereview",
            str(rereview_path),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        current_runtime,
    )
    assert applied["result"] == "PASS"
    assert json.loads(paths["review_ledger"].read_text())["initial"] == initial

    assembled, _ = invoke(
        capsys,
        [
            "assemble-publication",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(paths["generation_ledger"]),
            "--initial-review",
            str(initial_path),
            "--rereview",
            str(rereview_path),
            *validation_attestation_args(paths, assembly=True),
            "--output-root",
            str(paths["output"]),
            "--private-project-root",
            str(ROOT),
            "--public-project-root",
            str(paths["public_project"]),
            "--destination",
            str(paths["repository"]),
            "--manifest-out",
            str(paths["manifest"]),
        ],
        current_runtime,
    )

    assert assembled["assembled"] is True
    provenance = json.loads(
        (paths["repository"] / ".rsi/provenance.json").read_text()
    )
    assert provenance["initial_review_decision"] == "CHANGES_REQUIRED"
    assert provenance["rereview_decision"] == "PASS"


def test_ready_apply_replay_mutates_nothing_and_prepare_resumes_generation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    tracked = [
        paths["state"],
        paths["preparation"],
        paths["proposal"],
        paths["feedback"],
        paths["comments"],
        paths["confirmation"],
        paths["evidence"],
        paths["assumptions"],
        paths["handoff"],
    ]
    before = {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in tracked}

    payload, _ = invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    assert payload["changed"] is False
    assert payload["replayed"] is True
    assert before == {
        path: (path.stat().st_mtime_ns, path.read_bytes()) for path in tracked
    }

    payload, _ = invoke(capsys, prepare_args(paths), current_runtime)
    assert payload["changed"] is True
    assert payload["mode"] == "GENERATE"


def test_ready_replay_rejects_different_private_artifacts_without_mutation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    tracked = (
        paths["state"],
        paths["confirmation"],
        paths["evidence"],
        paths["assumptions"],
        paths["handoff"],
    )
    before = {path: path.read_bytes() for path in tracked}
    changed_result = load_fixture("assumptions-result.json")
    changed_result["evidence_markdown"] = "Different private evidence."
    changed_result["assumptions_markdown"] = "Different private assumptions."
    changed_result["handoff_markdown"] = "Different private handoff."
    changed_path = paths["private"] / "changed-replay-result.json"
    write_json(changed_path, changed_result)

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, changed_path),
        current_runtime,
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert before == {path: path.read_bytes() for path in tracked}
    assert not paths["public_reply"].exists()


def test_ready_confirmation_exposes_only_semantic_bytes_to_the_agent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    result_path = FIXTURES / "assumptions-result.json"
    invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
    )

    semantic_confirmation = load_fixture("assumptions-result.json")[
        "confirmation_markdown"
    ].encode("utf-8")
    confirmation = paths["confirmation"].read_bytes()

    assert confirmation == semantic_confirmation
    assert b"rsi-controller:" not in confirmation
    result_fingerprint = hashlib.sha256(result_path.read_bytes()).hexdigest().encode(
        "ascii"
    )
    assert result_fingerprint not in confirmation


def test_exact_result_binding_is_durable_beside_semantic_agent_artifacts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    result_path = FIXTURES / "assumptions-result.json"
    invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
    )
    result = load_fixture("assumptions-result.json")

    assert json.loads(paths["assumptions_binding"].read_text(encoding="utf-8")) == {
        "output_sha256": {
            "assumptions": hashlib.sha256(
                result["assumptions_markdown"].encode("utf-8")
            ).hexdigest(),
            "confirmation": hashlib.sha256(
                result["confirmation_markdown"].encode("utf-8")
            ).hexdigest(),
            "evidence": hashlib.sha256(
                result["evidence_markdown"].encode("utf-8")
            ).hexdigest(),
            "handoff": hashlib.sha256(
                result["handoff_markdown"].encode("utf-8")
            ).hexdigest(),
            "public_reply": None,
        },
        "preparation_sha256": sha256_file(paths["preparation"]),
        "result_sha256": sha256_file(result_path),
        "schema": 1,
    }


@pytest.mark.parametrize(
    ("output_flag", "alternate_spelling"),
    [
        pytest.param("--evidence-out", False, id="evidence"),
        pytest.param("--assumptions-out", False, id="assumptions"),
        pytest.param("--handoff-out", False, id="handoff"),
        pytest.param("--public-reply-out", False, id="public-reply"),
        pytest.param("--state", True, id="state-relative-spelling"),
    ],
)
def test_apply_assumptions_rejects_output_alias_of_derived_binding_without_mutation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    output_flag: str,
    alternate_spelling: bool,
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    binding = paths["assumptions_binding"]
    alias = str(binding)
    if alternate_spelling:
        alias = f"{binding.parent}/./{binding.name}"
        assert alias != str(binding)
    argv = apply_assumptions_args(paths, FIXTURES / "assumptions-result.json")
    argv[argv.index(output_flag) + 1] = alias

    def snapshot() -> dict[str, tuple[int, int, bytes]]:
        return {
            str(path.relative_to(paths["private"])): (
                path.stat().st_mode,
                path.stat().st_mtime_ns,
                path.read_bytes(),
            )
            for path in paths["private"].rglob("*")
            if path.is_file()
        }

    before = snapshot()
    payload, stderr = invoke(
        capsys,
        argv,
        current_runtime,
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert snapshot() == before


@pytest.mark.parametrize("status", ["READY", "BLOCKED"])
@pytest.mark.parametrize("binding_bytes", [None, b"{}\n"])
def test_assumptions_replay_requires_exact_controller_binding(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: str,
    binding_bytes: bytes | None,
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    if status == "READY":
        result_path = FIXTURES / "assumptions-result.json"
        invoke(
            capsys,
            apply_assumptions_args(paths, result_path),
            current_runtime,
        )
    else:
        result_path = paths["private"] / "blocked-assumptions.json"
        blocked = load_fixture("assumptions-result.json")
        blocked.update(contributor_assumption_blocker())
        write_json(result_path, blocked)
        invoke(
            capsys,
            apply_assumptions_args(paths, result_path),
            current_runtime,
        )
    if binding_bytes is None:
        paths["assumptions_binding"].unlink(missing_ok=True)
    else:
        paths["assumptions_binding"].write_bytes(binding_bytes)
    tracked = (
        paths["state"],
        paths["confirmation"],
        paths["evidence"],
        paths["assumptions"],
        paths["handoff"],
        paths["public_reply"],
        paths["assumptions_binding"],
    )
    before = {
        path: path.read_bytes() if path.exists() else None
        for path in tracked
    }

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert before == {
        path: path.read_bytes() if path.exists() else None
        for path in tracked
    }


def test_ready_replay_rejects_missing_artifact_with_different_raw_result(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    paths["handoff"].unlink()
    tracked = (
        paths["state"],
        paths["confirmation"],
        paths["evidence"],
        paths["assumptions"],
    )
    before = {path: path.read_bytes() for path in tracked}
    changed_result = load_fixture("assumptions-result.json")
    changed_result["handoff_markdown"] = "Different private handoff."
    changed_path = paths["private"] / "missing-handoff-replay-result.json"
    write_json(changed_path, changed_result)

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, changed_path),
        current_runtime,
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert before == {path: path.read_bytes() for path in tracked}
    assert not paths["handoff"].exists()


def test_ready_replay_rejects_lexically_different_raw_result(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    tracked = (
        paths["state"],
        paths["confirmation"],
        paths["evidence"],
        paths["assumptions"],
        paths["handoff"],
    )
    before = {path: path.read_bytes() for path in tracked}
    lexical_path = paths["private"] / "lexical-replay-result.json"
    lexical_path.write_text(
        json.dumps(
            load_fixture("assumptions-result.json"),
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, lexical_path),
        current_runtime,
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert before == {path: path.read_bytes() for path in tracked}


def test_blocked_replay_rejects_missing_identity_and_different_raw_result(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    apply_blocked_assumptions(paths, capsys, current_runtime)
    paths["evidence"].unlink()
    paths["public_reply"].unlink()
    tracked = (
        paths["state"],
        paths["confirmation"],
        paths["assumptions"],
        paths["handoff"],
    )
    before = {path: path.read_bytes() for path in tracked}
    changed_result = load_fixture("assumptions-result.json")
    changed_result.update(contributor_assumption_blocker())
    changed_result["evidence_markdown"] = "Different private blocker evidence."
    changed_path = paths["private"] / "changed-blocked-replay-result.json"
    write_json(changed_path, changed_result)

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, changed_path),
        current_runtime,
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert before == {path: path.read_bytes() for path in tracked}
    assert not paths["evidence"].exists()
    assert not paths["public_reply"].exists()


def test_duplicate_prepare_on_fresh_runner_materializes_generation_inputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    transient_inputs = (
        paths["preparation"],
        paths["proposal"],
        paths["feedback"],
        paths["comments"],
    )
    for path in transient_inputs:
        path.unlink()

    payload, _ = invoke(capsys, prepare_args(paths), current_runtime)

    assert payload["changed"] is True
    assert payload["mode"] == "GENERATE"
    assert all(path.exists() for path in transient_inputs)


def test_prepare_installs_agent_inputs_read_only(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")

    payload, _ = invoke(capsys, prepare_args(paths), runtime(github))

    assert payload["mode"] == "ASSUME"
    for path in (paths["preparation"], paths["proposal"], paths["feedback"]):
        assert stat.S_IMODE(path.stat().st_mode) == 0o444


def test_apply_assumptions_rejects_internal_terminal_result_without_mutation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), runtime(github))
    result_path = paths["private"] / "unsafe-public-assumptions.json"
    result = load_fixture("assumptions-result.json")
    unsafe = "The Dockerfile remains pending validation before generation."
    result.update(
        {
            "status": "BLOCKED",
            "confirmation_markdown": "",
            "blockers": [unsafe],
            "blocker_kind": "INTERNAL",
            "decision_category": "IMPLEMENTATION_WORKFLOW",
            "contract_area": "NONE",
            "blocker_basis": {
                "proposal_gap_or_contradiction": "",
                "official_evidence_gap": "",
                "material_resolutions": [],
                "no_default_reason": "",
                "public_question": "",
                "decision_impact": "",
            },
            "public_blocker": unsafe,
        }
    )
    write_json(result_path, result)

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        runtime(github),
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    for path in (
        paths["state"],
        paths["evidence"],
        paths["assumptions"],
        paths["handoff"],
        paths["public_reply"],
    ):
        assert not path.exists()


def test_contributor_assumption_can_include_implementation_context(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    config = (ROOT / "automation/codex-home/config.toml").read_text(encoding="utf-8")
    result = load_fixture("assumptions-result.json")
    result.update(
        contributor_assumption_blocker(
            question=(
                "Should this exact runtime configuration define the scientific contract?\n\n"
                + config
            ),
            impact="The answer would expose model-visible controller configuration.",
        )
    )
    result_path = paths["private"] / "config-leak-assumptions.json"
    write_json(result_path, result)

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
    )

    assert payload["reply_kind"] == "blocked"
    assert stderr == ""
    artifact = json.loads(paths["public_reply"].read_text(encoding="utf-8"))
    assert config in artifact["text"]


def test_assumption_public_exemption_is_bound_to_prepared_input_bytes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    question = (
        "Should the evaluator use the prepared-but-unbound exact public metric "
        "description 7d4914fb895d43ca89f85f0bc5836d18?"
    )
    impact = "The answer fixes the evaluator reward and ranking semantics."
    public_blocker = f"{question}\n\nImpact: {impact}"
    paths["proposal"].chmod(0o600)
    paths["proposal"].write_text(public_blocker + "\n", encoding="utf-8")
    result = load_fixture("assumptions-result.json")
    result.update(contributor_assumption_blocker(question=question, impact=impact))
    result_path = paths["private"] / "unbound-public-exemption.json"
    write_json(result_path, result)

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert not paths["state"].exists()
    assert not paths["public_reply"].exists()


def test_assumption_private_corpus_exempts_exact_prepared_public_proposal_bytes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    question = (
        "Should the scientific evaluator use exact-match or normalized accuracy "
        "for every submitted candidate answer?"
    )
    impact = "The answer fixes the evaluator reward and ranking semantics."
    public_blocker = f"{question}\n\nImpact: {impact}"
    github.discussion = replace(github.discussion, body=public_blocker)
    marker = configure_automatic_pass(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], marker.node_id, trigger_kind="proposal_pass")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    result = load_fixture("assumptions-result.json")
    result.update(contributor_assumption_blocker(question=question, impact=impact))
    result["assumptions_markdown"] = public_blocker
    result["handoff_markdown"] = public_blocker
    result_path = paths["private"] / "publicly-bound-assumptions.json"
    write_json(result_path, result)

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
    )

    assert payload["status"] == "BLOCKED"
    assert payload["reply_kind"] == "blocked"
    assert stderr == ""
    artifact = json.loads(paths["public_reply"].read_text(encoding="utf-8"))
    assert artifact["text"] == public_blocker


def test_contributor_assumption_allows_a_novel_long_public_question(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    question = (
        "Should evaluation rank candidates by exact-match accuracy across every "
        "held-out example, or by normalized accuracy after canonicalizing case "
        "and whitespace?"
    )
    impact = (
        "The choice changes the scientific reward and can reverse the ordering "
        "of otherwise identical candidate systems."
    )
    result = load_fixture("assumptions-result.json")
    result.update(contributor_assumption_blocker(question=question, impact=impact))
    result_path = paths["private"] / "long-public-question.json"
    write_json(result_path, result)

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
    )

    assert payload["status"] == "BLOCKED"
    assert payload["reply_kind"] == "blocked"
    assert stderr == ""
    artifact = json.loads(paths["public_reply"].read_text(encoding="utf-8"))
    assert artifact["text"] == f"{question}\n\nImpact: {impact}"


def test_contributor_assumption_allows_normal_task_file_names(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    question = (
        "Should task.toml request network access while the Dockerfile downloads "
        "the immutable evaluation artifact?"
    )
    impact = "The answer fixes the task network boundary."
    result = load_fixture("assumptions-result.json")
    result.update(contributor_assumption_blocker(question=question, impact=impact))
    result_path = paths["private"] / "normal-task-file-question.json"
    write_json(result_path, result)

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
    )

    assert payload["reply_kind"] == "blocked"
    assert stderr == ""
    artifact = json.loads(paths["public_reply"].read_text(encoding="utf-8"))
    assert artifact["text"] == f"{question}\n\nImpact: {impact}"


def test_assumption_reply_kind_drives_bound_post_and_mismatch_fails_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    result = load_fixture("assumptions-result.json")
    result.update(contributor_assumption_blocker())
    expected_reply_kind = "blocked"
    result_path = paths["private"] / "blocked-assumptions.json"
    write_json(result_path, result)

    applied, _ = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
    )

    assert applied["reply_kind"] == expected_reply_kind
    wrong_kind = "internal-blocked" if expected_reply_kind == "blocked" else "blocked"
    post_args = [
        "post-reply",
        "--state",
        str(paths["state"]),
        "--comments",
        str(paths["comments"]),
        "--kind",
        wrong_kind,
        "--reply-artifact",
        str(paths["public_reply"]),
        "--expected-reply-artifact-sha256",
        applied["reply_artifact_sha256"],
    ]
    payload, _ = invoke(capsys, post_args, current_runtime, expected_code=3)
    assert payload == {"error": "invalid-input", "ok": False}
    assert github.upserts == []

    post_args[post_args.index(wrong_kind)] = applied["reply_kind"]
    posted, _ = invoke(capsys, post_args, current_runtime)
    assert posted["kind"] == expected_reply_kind
    assert github.upserts[-1]["kind"] == expected_reply_kind


@pytest.mark.parametrize(
    ("decision_category", "question"),
    [
        ("IMPLEMENTATION_BACKEND", "Which database adapter should be selected?"),
        ("IMPLEMENTATION_DEPENDENCY", "Which PostgreSQL client library should the task use?"),
        ("IMPLEMENTATION_TRANSPORT", "Should the evaluator use HTTP or a Unix socket?"),
        ("IMPLEMENTATION_PACKAGING", "How should the artifact bundle be laid out?"),
        ("IMPLEMENTATION_RUNNER_AGGREGATION", "Which runner should aggregate shard results?"),
        ("IMPLEMENTATION_PERMISSIONS", "Which repository permission should the worker request?"),
        (
            "IMPLEMENTATION_VALIDATOR_ENVIRONMENT_TOOLING",
            "Which compiler should the validator environment install?",
        ),
        ("IMPLEMENTATION_TIMEOUT", "How long should the validation timeout be?"),
        ("IMPLEMENTATION_WORKFLOW", "Which workflow job should perform the retry?"),
    ],
)
def test_apply_assumptions_cannot_emit_a_reply_for_implementation_decisions(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    decision_category: str,
    question: str,
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    result = load_fixture("assumptions-result.json")
    result.update(contributor_assumption_blocker(question=question))
    result["decision_category"] = decision_category
    result_path = paths["private"] / "implementation-question.json"
    write_json(result_path, result)

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert "reply_artifact_sha256" not in payload
    assert stderr == "discussion-task: invalid input\n"
    assert not paths["state"].exists()
    assert not paths["public_reply"].exists()
    assert github.upserts == []


def test_apply_assumptions_dry_run_preflights_existing_handoff_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), runtime(github))
    paths["handoff"].mkdir()

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(
            paths, FIXTURES / "assumptions-result.json", dry_run=True
        ),
        runtime(github),
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert paths["handoff"].is_dir()
    for path in (
        paths["state"],
        paths["confirmation"],
        paths["evidence"],
        paths["assumptions"],
        paths["public_reply"],
    ):
        assert not path.exists()


def test_preparation_digest_and_relational_validation_reject_author_redirect(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    payload, _ = invoke(capsys, prepare_args(paths), runtime(github))
    expected = payload["preparation_sha256"]
    assert expected == sha256_file(paths["preparation"])

    preparation = json.loads(paths["preparation"].read_text())
    preparation["candidate_state"]["source"].update(
        {"author_login": "other-user", "author_id": 999}
    )
    paths["preparation"].chmod(0o600)
    write_json(paths["preparation"], preparation)
    payload, stderr = invoke(
        capsys,
        [
            *apply_assumptions_args(
                paths,
                FIXTURES / "assumptions-result.json",
            ),
            "--expected-preparation-sha256",
            str(expected),
        ],
        runtime(github),
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"


def test_preparation_relational_validation_rejects_plan_and_dispatch_tampering(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), runtime(github))
    for field, value in (
        ("plan", {"mode": "REVISE", "feedback": ["redirect"], "processed_comment_ids": ["DC_start"], "rejected_command_ids": []}),
        ("dispatch", {"source_repository": "OpenRSI-Foundation/OpenRSI-Index", "discussion_number": 129, "discussion_node_id": "D_kw129", "triggering_comment_node_id": "DC_start"}),
    ):
        original = json.loads(paths["preparation"].read_text())
        original[field] = value
        paths["preparation"].chmod(0o600)
        write_json(paths["preparation"], original)
        payload, _ = invoke(
            capsys,
            [
                *apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
                "--expected-preparation-sha256",
                sha256_file(paths["preparation"]),
            ],
            runtime(github),
            expected_code=3,
        )
        assert payload == {"error": "invalid-input", "ok": False}
        write_dispatch(paths["dispatch"], "DC_start")
        invoke(capsys, prepare_args(paths), runtime(github))


def test_prepare_rejects_duplicate_network_comments_but_sorts_reordered_comments(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_feedback")
    fixture = comments_from_fixture()
    github.comments = [fixture[2], fixture[1], fixture[0]]
    payload, _ = invoke(capsys, prepare_args(paths), runtime(github))
    assert payload["mode"] == "ASSUME"
    assert json.loads(paths["feedback"].read_text()) == ["score exact integer output"]

    duplicate = replace(fixture[2], node_id="DC_start")
    github.comments = [fixture[0], fixture[1], duplicate]
    write_dispatch(paths["dispatch"], "DC_start")
    payload, stderr = invoke(
        capsys,
        prepare_args(paths),
        runtime(github),
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"


def test_blocked_state_is_resumable_only_by_new_feedback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    blocked_path = paths["private"] / "blocked-assumptions.json"
    blocked = load_fixture("assumptions-result.json")
    blocked.update(contributor_assumption_blocker())
    write_json(blocked_path, blocked)
    invoke(capsys, apply_assumptions_args(paths, blocked_path), current_runtime)
    state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert state.result is FinalStatus.BLOCKED

    fixture = comments_from_fixture()
    github.comments = fixture[:3]
    write_dispatch(paths["dispatch"], "DC_feedback")
    payload, _ = invoke(capsys, prepare_args(paths), current_runtime)
    assert payload["mode"] == "REVISE"


def test_feedback_semantic_change_remains_an_assumption_revision(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    fixture = comments_from_fixture()

    github.comments = fixture[:3]
    write_dispatch(paths["dispatch"], "DC_feedback")
    payload, _ = invoke(capsys, prepare_args(paths), current_runtime)
    assert payload["mode"] == "ASSUME"
    prepared = json.loads(paths["preparation"].read_text())
    assert prepared["plan"]["feedback"] == ["score exact integer output"]
    assert prepared["confirm_comment_id"] == "DC_feedback"

    revised_result = paths["private"] / "revised-assumptions.json"
    revised = load_fixture("assumptions-result.json")
    revised["confirmation_markdown"] = (
        "Confirm that Judge evaluates the current modified Work snapshot."
    )
    revised["assumptions_markdown"] = (
        "The latest feedback overrides conflicting Proposal text."
    )
    write_json(revised_result, revised)
    invoke(capsys, apply_assumptions_args(paths, revised_result), current_runtime)

    state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert state.phase is Phase.CONFIRMED
    assert state.result is None
    assert state.confirmation.version == 1
    assert state.confirmation.confirmed_by_comment_id == "DC_feedback"
    assert "current modified Work snapshot" in paths["confirmation"].read_text()


def test_same_proposal_stale_state_recovers_for_new_feedback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths, current_runtime = advance_to_stale(tmp_path, capsys, github)
    github.comments = comments_from_fixture()[:3]
    write_dispatch(paths["dispatch"], "DC_feedback")

    payload, _ = invoke(capsys, prepare_args(paths), current_runtime)

    assert payload["mode"] == "REVISE"
    prepared = json.loads(paths["preparation"].read_text())
    assert prepared["candidate_state"]["phase"] == "ASSUMPTIONS"
    assert prepared["plan"]["feedback"] == ["score exact integer output"]


def test_prepare_accepts_a_current_org_owner_and_serializes_authority_snapshot(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    github.owners = frozenset({("org-owner", 99)})
    owner_start = DiscussionComment(
        node_id="DC_owner_start",
        body="/task",
        author_login="org-owner",
        author_id=99,
        created_at="2026-08-25T00:02:00Z",
        updated_at="2026-08-25T00:02:00Z",
    )
    github.comments = [github.comments[0], owner_start]
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], owner_start.node_id)

    payload, _ = invoke(capsys, prepare_args(paths), runtime(github))

    assert payload["mode"] == "ASSUME"
    preparation = json.loads(paths["preparation"].read_text())
    assert preparation["authorized_actors"] == [
        {"id": 99, "login": "org-owner"},
        {"id": 42, "login": "task-author"},
    ]
    assert preparation["plan"]["processed_comment_ids"] == ["DC_owner_start"]
    assert preparation["confirm_comment_id"] == "DC_owner_start"


@pytest.mark.parametrize("feedback", ["retry", "Keep the original evaluation protocol."])
def test_repeated_feedback_from_distinct_comments_applies_ready_assumptions(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    feedback: str,
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    comments = comments_from_fixture()
    github.comments = [
        comments[0],
        replace(comments[1], body=f"/task {feedback}"),
        replace(comments[2], body=f"/task {feedback}"),
    ]
    write_dispatch(paths["dispatch"], comments[2].node_id)
    current_runtime = runtime(github)

    prepared, _ = invoke(capsys, prepare_args(paths), current_runtime)
    assert prepared["mode"] == "ASSUME"
    assert json.loads(paths["feedback"].read_text()) == [feedback, feedback]

    applied, _ = invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    assert applied["status"] == "READY"
    assert applied["phase"] == "CONFIRMED"
    bound = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert bound.processed_comment_ids == (comments[1].node_id, comments[2].node_id)
    assert bound.confirmation.confirmed_by_comment_id == comments[2].node_id


def test_ready_assumptions_bind_latest_command_without_a_public_reply(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    comments = comments_from_fixture()
    github.comments = comments[:3]
    write_dispatch(paths["dispatch"], "DC_feedback")
    current_runtime = runtime(github)

    prepared, _ = invoke(capsys, prepare_args(paths), current_runtime)
    preparation = json.loads(paths["preparation"].read_text())
    assert prepared["mode"] == "ASSUME"
    assert preparation["confirm_comment_id"] == "DC_feedback"

    result_path = paths["private"] / "exact-result.json"
    result_bytes = (FIXTURES / "assumptions-result.json").read_bytes()
    result_path.write_bytes(result_bytes)
    applied, _ = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
    )

    confirmation_bytes = load_fixture("assumptions-result.json")[
        "confirmation_markdown"
    ].encode("utf-8")
    bound = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert applied == {
        "auto_bound": True,
        "changed": True,
        "command": "apply-assumptions",
        "dry_run": False,
        "ok": True,
        "phase": "CONFIRMED",
        "confirmation_version": 1,
        "replayed": False,
        "status": "READY",
    }
    assert bound.phase is Phase.CONFIRMED
    assert bound.confirmation.confirmed_by_comment_id == "DC_feedback"
    assert bound.confirmation.sha256 == hashlib.sha256(confirmation_bytes).hexdigest()
    assert paths["confirmation"].read_bytes() == confirmation_bytes
    assert not paths["public_reply"].exists()

    replayed, _ = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
    )
    assert replayed["auto_bound"] is True
    assert replayed["replayed"] is True
    assert replayed["changed"] is False
    assert not paths["public_reply"].exists()


@pytest.mark.parametrize(
    ("proposal_body", "confirmation", "handoff"),
    [
        (
            "Work trains and materializes one checkpoint. Judge evaluates that exact snapshot.",
            "Work materializes the trained checkpoint; Judge evaluates that snapshot.",
            "Keep candidate-producing training in Work and do not reopen the boundary.",
        ),
        (
            "Judge performs evaluation-time retraining because adaptation is the measured method; the fixed compute cost is part of evaluation.",
            "Judge runs the proposal's fixed evaluation-time retraining protocol.",
            "Preserve the proposal's justified retraining evaluation mode.",
        ),
        (
            "Judge uses only https://score.example.test through the declared bounded scoring service; no other network access is allowed.",
            "Judge may call only the proposal's bounded scoring service.",
            "Use the declared service endpoint without widening network access.",
        ),
    ],
    ids=("work-checkpoint", "evaluation-retraining", "bounded-service"),
)
def test_ready_contract_variants_auto_bind_and_enter_generation_without_a_reply(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    proposal_body: str,
    confirmation: str,
    handoff: str,
) -> None:
    github = FakeGitHubClient()
    proposal_sha256 = canonical_proposal_hash(github.discussion.title, proposal_body)
    github.discussion = replace(github.discussion, body=proposal_body)
    github.approval = replace(github.approval, sha256=proposal_sha256)
    github.comments[0] = replace(
        github.comments[0],
        body=(
            '<!-- rsi-proposal-review:{"schema":1,"decision":"Strong Accept",'
            f'"proposal_sha256":"{proposal_sha256}",'
            '"discussion_node_id":"D_kw128"} -->'
        ),
    )
    paths = command_paths(tmp_path)
    current_runtime = runtime(github)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    result = load_fixture("assumptions-result.json")
    result["confirmation_markdown"] = confirmation
    result["handoff_markdown"] = handoff
    result_path = paths["private"] / "ready-contract.json"
    write_json(result_path, result)

    applied, _ = invoke(
        capsys,
        apply_assumptions_args(paths, result_path),
        current_runtime,
    )
    continued, _ = invoke(capsys, prepare_args(paths), current_runtime)

    state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert applied["auto_bound"] is True
    assert state.phase is Phase.CONFIRMED
    assert state.proposal.sha256 == proposal_sha256
    assert state.confirmation.confirmed_by_comment_id == "DC_start"
    assert proposal_body in paths["proposal"].read_text()
    assert paths["confirmation"].read_text() == confirmation
    assert paths["handoff"].read_text() == handoff
    assert not paths["public_reply"].exists()
    assert continued["mode"] == "GENERATE"


def test_schema_two_pass_approval_prepares_schema_one_state(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    proposal_sha256 = canonical_proposal_hash(
        github.discussion.title, github.discussion.body
    )
    github.approval = Approval(proposal_sha256, "Pass", "DC_review")
    github.comments[0] = replace(
        github.comments[0],
        body=(
            '<!-- rsi-proposal-review:{"schema":2,"decision":"Pass",'
            f'"proposal_sha256":"{proposal_sha256}",'
            '"discussion_node_id":"D_kw128"} -->'
        ),
    )
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")

    payload, _ = invoke(capsys, prepare_args(paths), runtime(github))

    candidate = TaskState.from_dict(
        json.loads(paths["preparation"].read_text())["candidate_state"]
    )
    assert payload["mode"] == "ASSUME"
    assert candidate.schema == 1
    assert candidate.proposal == Approval(proposal_sha256, "Pass", "DC_review")


def test_first_automatic_pass_dispatch_starts_assumptions_and_replay_is_noop(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    marker = configure_automatic_pass(github)
    paths = command_paths(tmp_path)
    write_dispatch(
        paths["dispatch"],
        marker.node_id,
        trigger_kind="proposal_pass",
    )
    current_runtime = runtime(github)

    first, _ = invoke(capsys, prepare_args(paths), current_runtime)

    preparation = json.loads(paths["preparation"].read_text())
    assert first["mode"] == "ASSUME"
    assert preparation["dispatch"]["trigger_kind"] == "proposal_pass"
    assert preparation["plan"]["processed_comment_ids"] == [marker.node_id]
    assert preparation["confirm_comment_id"] == marker.node_id

    applied, _ = invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    assert applied["phase"] == "CONFIRMED"
    assert TaskState.from_dict(
        json.loads(paths["state"].read_text())
    ).confirmation.confirmed_by_comment_id == marker.node_id

    replay, _ = invoke(capsys, prepare_args(paths), current_runtime)
    assert replay["mode"] == "NOOP"
    assert replay["changed"] is False
    assert replay["state_changed"] is False


def test_recovery_materializes_fresh_observations_for_duplicate_noop(tmp_path, capsys):
    github = FakeGitHubClient()
    marker = configure_automatic_pass(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths['dispatch'], marker.node_id, trigger_kind='proposal_pass')
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(capsys, apply_assumptions_args(paths, FIXTURES / 'assumptions-result.json'), current_runtime)
    before = paths['state'].read_bytes()
    for key in ('preparation', 'proposal', 'feedback', 'comments'):
        paths[key].unlink()
    result, _ = invoke(capsys, prepare_args(paths) + ['--materialize-observations'], current_runtime)
    assert result['mode'] == 'NOOP'
    assert result['state_changed'] is False
    assert paths['state'].read_bytes() == before
    assert all(paths[key].exists() for key in ('preparation', 'proposal', 'feedback', 'comments'))


def test_new_automatic_pass_for_edited_unpublished_proposal_reruns_assumptions(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    first_marker = configure_automatic_pass(github)
    paths = command_paths(tmp_path)
    write_dispatch(
        paths["dispatch"],
        first_marker.node_id,
        trigger_kind="proposal_pass",
    )
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    prior = TaskState.from_dict(json.loads(paths["state"].read_text()))

    github.discussion = replace(
        github.discussion,
        body=github.discussion.body + "\nApproved semantic revision.",
    )
    next_marker = configure_automatic_pass(
        github,
        node_id="DC_pass_v2",
        created_at="2026-08-25T00:02:00Z",
        updated_at="2026-08-25T00:03:00Z",
    )
    write_dispatch(
        paths["dispatch"],
        next_marker.node_id,
        trigger_kind="proposal_pass",
    )

    payload, _ = invoke(capsys, prepare_args(paths), current_runtime)

    preparation = json.loads(paths["preparation"].read_text())
    candidate = TaskState.from_dict(preparation["candidate_state"])
    assert payload["mode"] == "ASSUME"
    assert candidate.proposal.sha256 != prior.proposal.sha256
    assert candidate.phase is Phase.ASSUMPTIONS
    assert preparation["confirm_comment_id"] == next_marker.node_id


def test_fresh_same_hash_automatic_pass_recovers_stale_then_replays_noop(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    first_marker = configure_automatic_pass(github)
    paths = command_paths(tmp_path)
    write_dispatch(
        paths["dispatch"],
        first_marker.node_id,
        trigger_kind="proposal_pass",
    )
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    confirmed = TaskState.from_dict(json.loads(paths["state"].read_text()))
    stale = replace(
        confirmed,
        phase=Phase.STALE_PROPOSAL,
        result=None,
        confirmation=Confirmation(confirmed.confirmation.version, None, None),
    )
    write_json(paths["state"], stale.to_dict())
    fresh_marker = configure_automatic_pass(
        github,
        node_id="DC_pass_same_hash_v2",
        created_at="2026-08-25T00:02:00Z",
        updated_at="2026-08-25T00:03:00Z",
    )
    write_dispatch(
        paths["dispatch"],
        fresh_marker.node_id,
        trigger_kind="proposal_pass",
    )

    prepared, _ = invoke(capsys, prepare_args(paths), current_runtime)

    assert prepared["mode"] == "ASSUME"
    preparation = json.loads(paths["preparation"].read_text(encoding="utf-8"))
    assert preparation["candidate_state"]["phase"] == "ASSUMPTIONS"
    assert preparation["plan"]["processed_comment_ids"] == [fresh_marker.node_id]
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    recovered = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert recovered.phase is Phase.CONFIRMED
    assert fresh_marker.node_id in recovered.processed_comment_ids

    replay, _ = invoke(capsys, prepare_args(paths), current_runtime)
    assert replay["mode"] == "NOOP"
    assert replay["changed"] is False


@pytest.mark.parametrize(
    "case",
    [
        "wrong-trigger-kind",
        "legacy-four-field-auto-start",
        "schema-one-marker",
        "trigger-not-current-marker",
        "stale-hash",
        "mutated-marker-body",
        "app-viewer-mismatch",
    ],
)
def test_automatic_pass_dispatch_failures_are_closed_before_state_change(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    github = FakeGitHubClient()
    marker = configure_automatic_pass(github)
    paths = command_paths(tmp_path)
    trigger = marker.node_id
    trigger_kind: str | None = "proposal_pass"
    current_runtime = runtime(github)
    expected_code = 4

    if case == "wrong-trigger-kind":
        trigger_kind = "automatic"
        expected_code = 3
    elif case == "legacy-four-field-auto-start":
        trigger_kind = None
    elif case == "schema-one-marker":
        legacy = comments_from_fixture()[0]
        github.comments = [legacy]
        github.approval = Approval(
            canonical_proposal_hash(github.discussion.title, github.discussion.body),
            "Strong Accept",
            legacy.node_id,
        )
        trigger = legacy.node_id
    elif case == "trigger-not-current-marker":
        trigger = "DC_other_bot_comment"
        github.comments.append(
            replace(marker, node_id=trigger, body="proposal review in progress")
        )
    elif case == "stale-hash":
        github.comments = [
            replace(marker, body=marker.body.replace(github.approval.sha256, "f" * 64))
        ]
    elif case == "mutated-marker-body":
        github.comments = [
            replace(marker, body=marker.body.replace('"schema":2', '"schema": 2'))
        ]
    else:
        github.viewer = "other-app[bot]"
        current_runtime = runtime(
            github,
            extra_environ={"RSI_DISCUSSION_BOT_LOGIN": "review-bot"},
        )

    write_dispatch(
        paths["dispatch"],
        trigger,
        trigger_kind=trigger_kind,
    )
    payload, stderr = invoke(
        capsys,
        prepare_args(paths),
        current_runtime,
        expected_code=expected_code,
    )

    expected_error = "invalid-input" if expected_code == 3 else "authorization-failed"
    assert payload == {"error": expected_error, "ok": False}
    assert stderr == (
        "discussion-task: invalid input\n"
        if expected_code == 3
        else "discussion-task: authorization failed\n"
    )
    assert not paths["state"].exists()
    assert not paths["preparation"].exists()


@pytest.mark.parametrize("explicit", [False, True])
def test_trigger_kind_manual_dispatch_preserves_legacy_task_authority(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    explicit: bool,
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(
        paths["dispatch"],
        "DC_start",
        trigger_kind="comment" if explicit else None,
    )

    payload, _ = invoke(capsys, prepare_args(paths), runtime(github))

    assert payload["mode"] == "ASSUME"
    assert json.loads(paths["preparation"].read_text())["dispatch"][
        "trigger_kind"
    ] == "comment"


@pytest.mark.parametrize(
    ("lineage", "expected_mode"),
    (("bound", "GENERATE"), ("blocked", "REVISE"), ("stale", "REVISE")),
)
def test_exact_base_nonpublication_lineage_migrates_after_authoritative_prepare(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    lineage: str,
    expected_mode: str,
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    confirmed = TaskState.from_dict(json.loads(paths["state"].read_text()))
    state = replace(
        confirmed,
        skills=Skills("OpenRSI-Foundation/RSI-Skills", AUTOMATIC_FLOW_BASE_SKILLS_COMMIT),
    )
    trigger = "DC_start"
    if lineage == "blocked":
        state = replace(
            state,
            phase=Phase.ASSUMPTIONS,
            result=FinalStatus.BLOCKED,
            confirmation=Confirmation(state.confirmation.version, None, None),
        )
        github.comments = comments_from_fixture()[:3]
        trigger = "DC_feedback"
    elif lineage == "stale":
        state = replace(
            state,
            phase=Phase.STALE_PROPOSAL,
            result=None,
            confirmation=Confirmation(state.confirmation.version, None, None),
        )
        github.comments = comments_from_fixture()[:3]
        trigger = "DC_feedback"
    state.to_dict()
    write_json(paths["state"], state.to_dict())
    write_dispatch(paths["dispatch"], trigger)
    current_runtime = runtime(github)

    payload, stderr = invoke(capsys, prepare_args(paths), current_runtime)

    assert payload["mode"] == expected_mode
    assert stderr == ""
    preparation = json.loads(paths["preparation"].read_text(encoding="utf-8"))
    assert preparation["state_before"]["skills"]["commit"] == (
        AUTOMATIC_FLOW_BASE_SKILLS_COMMIT
    )
    assert preparation["candidate_state"]["skills"]["commit"] == SKILLS_COMMIT
    if lineage == "bound":
        invoke(
            capsys,
            [
                "bind-confirmation",
                "--state",
                str(paths["state"]),
                "--preparation",
                str(paths["preparation"]),
                "--expected-preparation-sha256",
                sha256_file(paths["preparation"]),
                "--confirmation",
                str(paths["confirmation"]),
            ],
            current_runtime,
        )
    elif lineage in {"blocked", "stale"}:
        invoke(
            capsys,
            apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
            current_runtime,
        )
    migrated = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert migrated.skills == Skills("OpenRSI-Foundation/RSI-Skills", SKILLS_COMMIT)


def test_active_nonpublication_lineage_migrates_from_previous_skills_revision(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    confirmed = TaskState.from_dict(json.loads(paths["state"].read_text()))
    previous_commit = "e" * 40
    state = replace(
        confirmed,
        skills=Skills("OpenRSI-Foundation/RSI-Skills", previous_commit),
        phase=Phase.ASSUMPTIONS,
        result=FinalStatus.BLOCKED,
        confirmation=Confirmation(confirmed.confirmation.version, None, None),
    )
    state.to_dict()
    write_json(paths["state"], state.to_dict())
    github.comments = comments_from_fixture()[:3]
    write_dispatch(paths["dispatch"], "DC_feedback")

    payload, stderr = invoke(
        capsys,
        prepare_args(paths),
        runtime(github),
    )

    assert payload["mode"] == "REVISE"
    assert stderr == ""
    preparation = json.loads(paths["preparation"].read_text(encoding="utf-8"))
    assert preparation["state_before"]["skills"]["commit"] == previous_commit
    assert preparation["candidate_state"]["skills"]["commit"] == SKILLS_COMMIT


@pytest.mark.parametrize("phase", [Phase.PUBLISHING, Phase.PUBLISHED])
@pytest.mark.parametrize("reply_kind", ["status", "accepted", "publication"])
def test_automatic_pass_cannot_replace_reserved_or_published_proposal(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    phase: Phase,
    reply_kind: str,
) -> None:
    github = FakeGitHubClient()
    first_marker = configure_automatic_pass(github)
    paths = command_paths(tmp_path)
    write_dispatch(
        paths["dispatch"],
        first_marker.node_id,
        trigger_kind="proposal_pass",
    )
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    confirmed = TaskState.from_dict(json.loads(paths["state"].read_text()))
    immutable = replace(
        confirmed,
        phase=phase,
        result=FinalStatus.PASS,
        publication=Publication(
            "metric-task-d128",
            "9001",
            "https://github.com/OpenRSI-Foundation/metric-task-d128",
            "e" * 64,
        ),
    )
    immutable.to_dict()
    write_json(paths["state"], immutable.to_dict())
    before = paths["state"].read_bytes()

    github.discussion = replace(
        github.discussion,
        body=github.discussion.body + "\nReplacement proposal.",
    )
    replacement = configure_automatic_pass(
        github,
        node_id="DC_pass_replacement",
        created_at="2026-08-25T00:02:00Z",
        updated_at="2026-08-25T00:03:00Z",
    )
    write_dispatch(
        paths["dispatch"],
        replacement.node_id,
        trigger_kind="proposal_pass",
    )

    payload, stderr = invoke(
        capsys, prepare_args(paths), current_runtime,
        expected_code=3 if phase is Phase.PUBLISHING else 0,
    )
    if phase is Phase.PUBLISHING:
        assert payload == {"error": "invalid-input", "ok": False}
        assert stderr == "discussion-task: invalid input\n"
        assert paths["state"].read_bytes() == before
    else:
        assert payload["mode"] == "STATUS"
        assert stderr == ""
        preparation = cli_module._read_preparation(str(paths["preparation"]), sha256_file(paths["preparation"]))
        assert preparation["candidate_state"].proposal == immutable.proposal
        updated = TaskState.from_dict(json.loads(paths["state"].read_text()))
        assert updated.proposal == immutable.proposal
        assert updated.confirmation == immutable.confirmation
        assert updated.publication == immutable.publication
        reply_args = [
            "post-reply", "--state", str(paths["state"]),
            "--comments", str(paths["comments"]), "--kind", reply_kind,
        ]
        response, _ = invoke(capsys, reply_args, current_runtime)
        assert response["kind"] == "status"
        assert "A task repository already exists for this Discussion:" in github.upserts[-1]["body"]
        assert immutable.publication.repository_url in github.upserts[-1]["body"]
        assert "Make revisions there, or submit a new Discussion" in github.upserts[-1]["body"]
        assert "to start fresh task generation." in github.upserts[-1]["body"]
        assert "Editing this Discussion does not regenerate the existing task." in github.upserts[-1]["body"]
        assert "ACCEPTED" not in github.upserts[-1]["body"]
        reply_replay, _ = invoke(capsys, reply_args, current_runtime)
        assert reply_replay["replayed"] is True
        assert len(github.upserts) == 1
        assert TaskState.from_dict(json.loads(paths["state"].read_text())) == updated
        replay, _ = invoke(capsys, prepare_args(paths), current_runtime)
        assert replay["mode"] == "NOOP"


@pytest.mark.parametrize("mutated", [False, True])
def test_automatic_pass_reply_revalidates_exact_current_marker(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mutated: bool,
) -> None:
    github = FakeGitHubClient()
    marker = configure_automatic_pass(github)
    paths = command_paths(tmp_path)
    write_dispatch(
        paths["dispatch"],
        marker.node_id,
        trigger_kind="proposal_pass",
    )
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    apply_blocked_assumptions(paths, capsys, current_runtime)
    if mutated:
        github.comments = [
            replace(
                marker,
                body=marker.body + "\nmutated",
                updated_at="2026-08-25T00:09:00Z",
            )
        ]
    argv = [
        "post-reply",
        "--state",
        str(paths["state"]),
        "--comments",
        str(paths["comments"]),
        "--kind",
        "blocked",
        "--reply-artifact",
        str(paths["public_reply"]),
        "--expected-reply-artifact-sha256",
        sha256_file(paths["public_reply"]),
    ]

    payload, stderr = invoke(
        capsys,
        argv,
        current_runtime,
        expected_code=4 if mutated else 0,
    )

    if mutated:
        assert payload == {"error": "authorization-failed", "ok": False}
        assert stderr == "discussion-task: authorization failed\n"
        assert not github.upserts
    else:
        assert payload["posted"] is True
        assert github.upserts[-1]["triggering_comment_node_id"] == marker.node_id


def test_blocked_answer_is_the_next_ready_assumption_authority(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    current_runtime = runtime(github)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    blocked_path = paths["private"] / "blocked.json"
    blocked = load_fixture("assumptions-result.json")
    blocked.update(
        contributor_assumption_blocker(
            question="Which exact integer metric should be used?"
        )
    )
    write_json(blocked_path, blocked)
    blocked_output, _ = invoke(
        capsys,
        apply_assumptions_args(paths, blocked_path),
        current_runtime,
    )
    assert blocked_output["phase"] == "ASSUMPTIONS"
    assert blocked_output["auto_bound"] is False
    assert blocked_output["reply_artifact_sha256"] == sha256_file(
        paths["public_reply"]
    )

    answer = DiscussionComment(
        node_id="DC_answer",
        body="/task use exact match",
        author_login="task-author",
        author_id=42,
        created_at="2026-08-25T00:03:00Z",
        updated_at="2026-08-25T00:03:00Z",
    )
    github.comments = [*comments_from_fixture()[:2], answer]
    write_dispatch(paths["dispatch"], answer.node_id)
    invoke(capsys, prepare_args(paths), current_runtime)
    preparation = json.loads(paths["preparation"].read_text())
    assert preparation["plan"]["mode"] == "REVISE"
    assert preparation["confirm_comment_id"] == answer.node_id

    applied, _ = invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    rebound = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert applied["auto_bound"] is True
    assert rebound.phase is Phase.CONFIRMED
    assert rebound.confirmation.confirmed_by_comment_id == answer.node_id
    assert not paths["public_reply"].exists()


@pytest.mark.parametrize(
    ("node_id", "body"),
    [
        ("DC_legacy_start", "/task"),
        ("DC_legacy_confirm", "/task confirm"),
    ],
    ids=("new-start", "legacy-confirm"),
)
def test_legacy_unbound_review_binds_without_reset_or_another_confirmation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    node_id: str,
    body: str,
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    current = TaskState.from_dict(json.loads(paths["state"].read_text()))
    legacy = replace(
        current,
        phase=Phase.ASSUMPTIONS,
        confirmation=Confirmation(
            current.confirmation.version,
            current.confirmation.sha256,
            None,
        ),
    )
    write_json(paths["state"], legacy.to_dict())
    command = DiscussionComment(
        node_id=node_id,
        body=body,
        author_login="task-author",
        author_id=42,
        created_at="2026-08-25T00:03:00Z",
        updated_at="2026-08-25T00:03:00Z",
    )
    github.comments = [*comments_from_fixture()[:2], command]
    write_dispatch(paths["dispatch"], command.node_id)
    current_runtime = runtime(github)

    prepared, _ = invoke(capsys, prepare_args(paths), current_runtime)
    preparation = json.loads(paths["preparation"].read_text())
    assert prepared["mode"] == "GENERATE"
    assert preparation["confirm_comment_id"] == command.node_id
    invoke(
        capsys,
        [
            "bind-confirmation",
            "--state",
            str(paths["state"]),
            "--preparation",
            str(paths["preparation"]),
            "--expected-preparation-sha256",
            sha256_file(paths["preparation"]),
            "--confirmation",
            str(paths["confirmation"]),
        ],
        current_runtime,
    )

    rebound = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert rebound.phase is Phase.CONFIRMED
    assert rebound.confirmation.confirmed_by_comment_id == command.node_id
    assert rebound.confirmation.sha256 == legacy.confirmation.sha256


def test_dry_run_performs_authoritative_validation_without_mutation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    before = set(paths["private"].rglob("*"))
    payload, _ = invoke(capsys, prepare_args(paths, dry_run=True), runtime(github))
    assert payload["dry_run"] is True
    assert payload["mode"] == "ASSUME"
    assert github.fetches == 5
    assert set(paths["private"].rglob("*")) == before

    paths = advance_to_confirmed(tmp_path / "confirmed", capsys, github)
    make_task_output(paths["output"])
    invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        runtime(github),
    )
    before = {path: path.read_bytes() for path in paths["private"].rglob("*") if path.is_file()}
    payload, _ = invoke(
        capsys,
        [
            "assemble-publication",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(paths["generation_ledger"]),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths, assembly=True),
            "--output-root",
            str(paths["output"]),
            "--private-project-root",
            str(ROOT),
            "--public-project-root",
            str(paths["public_project"]),
            "--destination",
            str(paths["repository"]),
            "--manifest-out",
            str(paths["manifest"]),
            "--dry-run",
        ],
        runtime(github),
    )
    assert payload["dry_run"] is True
    assert not paths["repository"].exists()
    assert not paths["manifest"].exists()
    assert before == {
        path: path.read_bytes()
        for path in paths["private"].rglob("*")
        if path.is_file()
    }


def test_prepare_dry_run_can_materialize_only_local_assumption_inputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")

    payload, _ = invoke(
        capsys,
        [*prepare_args(paths, dry_run=True), "--materialize-local-inputs"],
        runtime(github),
    )

    assert payload["mode"] == "ASSUME"
    assert payload["dry_run"] is True
    assert payload["state_changed"] is False
    assert paths["preparation"].is_file()
    assert paths["proposal"].is_file()
    assert paths["feedback"].is_file()
    assert paths["comments"].is_file()
    assert not paths["state"].exists()


def test_prepare_reports_semantic_state_change_for_existing_status_command(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    status = DiscussionComment(
        node_id="DC_status",
        body="/task",
        author_login=github.discussion.author_login,
        author_id=github.discussion.author_id,
        created_at="2026-08-25T00:10:00Z",
        updated_at="2026-08-25T00:10:00Z",
    )
    github.comments.append(status)
    write_dispatch(paths["dispatch"], status.node_id)

    payload, _ = invoke(capsys, prepare_args(paths), runtime(github))

    assert payload["mode"] == "STATUS"
    assert payload["state_changed"] is True
    state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert status.node_id in state.processed_comment_ids


def test_prepare_allows_publisher_resume_from_an_older_skills_revision(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        runtime(github),
    )
    before = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert before.phase is Phase.PUBLISHING

    args = prepare_args(paths)
    args[args.index("--skills-commit") + 1] = "f" * 40
    payload, _ = invoke(capsys, args, runtime(github))

    assert payload["mode"] == "NOOP"
    after = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert after.skills == before.skills
    assert after.phase is Phase.PUBLISHING


def test_prepare_uses_current_workflow_skills_revision_before_publication(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    args = prepare_args(paths)
    args[args.index("--skills-commit") + 1] = "f" * 40

    payload, stderr = invoke(capsys, args, runtime(github))

    assert payload["mode"] == "GENERATE"
    assert stderr == ""
    preparation = json.loads(paths["preparation"].read_text(encoding="utf-8"))
    assert preparation["state_before"]["skills"]["commit"] == SKILLS_COMMIT
    assert preparation["candidate_state"]["skills"]["commit"] == "f" * 40


@pytest.mark.parametrize("correction_count", [0, 1, 2])
def test_blocked_generation_retains_completed_lifecycle_and_real_validation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    correction_count: int,
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    generation_path = paths["private"] / "blocked-generation.json"
    generation = load_fixture("generation-result.json")
    generation.update(
        {
            "status": "BLOCKED",
            **contributor_generation_blocker(),
            "correction_count": correction_count,
            "validation_results": [
                {
                    "command": generation["validation_commands"][0],
                    "outcome": "FAIL",
                    "details": "Authoritative validator rejected the edit.",
                }
            ],
        }
    )
    write_json(generation_path, generation)

    def review(path: Path, review_pass: str) -> Path:
        value = load_fixture("review-pass.json")
        value.update(
            {
                "review_pass": review_pass,
                "decision": "CHANGES_REQUIRED",
                "findings": [
                    {
                        "severity": "MAJOR",
                        "evidence": "The validator report records a task error.",
                        "requirement": "The selected edit must validate.",
                        "required_correction": "Correct the task package.",
                    }
                ],
                "checks_rerun": ["trusted validator"],
                "residual_risks": ["The task remains blocked."],
            }
        )
        write_json(
            path,
            value,
        )
        return path

    initial = (
        review(paths["private"] / "initial-blocked.json", "INITIAL")
        if correction_count >= 1
        else None
    )
    rereview = (
        review(paths["private"] / "rereview-blocked.json", "RE-REVIEW")
        if correction_count == 2
        else None
    )
    write_json(
        paths["validation_report"],
        {
            "ok": False,
            "task_dir": str(paths["output"] / "metric-task"),
            "errors": 1,
            "warnings": 0,
            "findings": [
                {
                    "severity": "ERROR",
                    "code": "TEST_FAILURE",
                    "path": str(paths["output"] / "metric-task/task.toml"),
                    "message": "invalid task",
                }
            ],
            "compiler": {"status": "failed", "detail": "compile failed"},
        },
    )
    write_json(
        paths["attestation"],
        {
            "schema": 1,
            "public_commit": PUBLIC_COMMIT,
            "task_tree_sha256": task_tree_hash(paths["output"] / "metric-task"),
            "generation_result_sha256": sha256_file(generation_path),
            "initial_review_sha256": None if initial is None else sha256_file(initial),
            "rereview_sha256": None if rereview is None else sha256_file(rereview),
            "final_correction_performed": correction_count == 2,
            "correction_count": correction_count,
            "validation_report_sha256": sha256_file(paths["validation_report"]),
            "validation_exit_code": 1,
            "static_validation": {"command": "trusted validator", "result": "FAIL"},
            "compiler_validation": {"command": "trusted compiler", "result": "FAIL"},
        },
    )
    argv = [
        "apply-generation",
        "--state",
        str(paths["state"]),
        "--generation-result",
        str(generation_path),
        "--validation-report",
        str(paths["validation_report"]),
        "--validation-attestation",
        str(paths["attestation"]),
        "--expected-validation-attestation-sha256",
        sha256_file(paths["attestation"]),
        "--output-root",
        str(paths["output"]),
        "--generation-ledger-out",
        str(paths["generation_ledger"]),
        "--review-ledger-out",
        str(paths["review_ledger"]),
    ]
    if initial is not None:
        argv.extend(["--initial-review", str(initial)])
    if rereview is not None:
        argv.extend(["--rereview", str(rereview)])
    if correction_count == 2:
        argv.append("--final-correction-performed")

    payload, _ = invoke(capsys, argv, runtime(github))

    assert payload["result"] == "BLOCKED"
    ledger = json.loads(paths["review_ledger"].read_text())
    assert (ledger["initial"] is not None) is (correction_count >= 1)
    assert (ledger["rereview"] is not None) is (correction_count == 2)
    assert ledger["final_correction_performed"] is (correction_count == 2)
    blocked_state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert blocked_state.phase is Phase.CONFIRMED
    assert blocked_state.result is FinalStatus.BLOCKED
    assert blocked_state.confirmation.sha256 is not None
    assert blocked_state.confirmation.confirmed_by_comment_id == "DC_start"


def test_contributor_blocker_after_internal_review_uses_the_correction_lifecycle() -> None:
    generation = load_fixture("generation-result.json")
    generation.update(
        {
            "status": "BLOCKED",
            **contributor_generation_blocker(),
            "correction_count": 1,
            "changed_paths": [],
            "validation_results": [
                {
                    "command": generation["validation_commands"][0],
                    "outcome": "NOT_RUN",
                    "details": "A contributor-owned contract choice is required.",
                }
            ],
        }
    )
    review = load_fixture("review-pass.json")
    review.update(
        {
            "decision": "BLOCKED",
            "blocker_kind": "INTERNAL",
            "decision_category": "IMPLEMENTATION_WORKFLOW",
            "public_blocker": "The generated workflow requires an implementation repair.",
            "findings": [
                {
                    "severity": "BLOCKER",
                    "evidence": "The generated entrypoint is unreachable.",
                    "requirement": "The task must expose a reachable entrypoint.",
                    "required_correction": "Repair the generated entrypoint.",
                }
            ],
        }
    )

    status = cli_module._generation_lifecycle(
        parse_generation_result(generation),
        parse_review_result(review),
        None,
        False,
    )

    assert status is FinalStatus.BLOCKED


def test_post_confirmation_answer_amends_the_bound_contract_and_generates_directly(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    original_confirmation = paths["confirmation"].read_bytes()
    original_handoff = paths["handoff"].read_bytes()
    confirmed = TaskState.from_dict(json.loads(paths["state"].read_text()))
    blocked = TaskState(
        **{
            **confirmed.__dict__,
            "result": FinalStatus.BLOCKED,
        }
    )
    write_json(paths["state"], blocked.to_dict())
    answer = DiscussionComment(
        node_id="DC_post_confirm_answer",
        body="/task use the contributor-owned answer directly",
        author_login="task-author",
        author_id=42,
        created_at="2026-08-25T00:05:00Z",
        updated_at="2026-08-25T00:05:00Z",
    )
    github.comments = [*comments_from_fixture()[:2], comments_from_fixture()[4], answer]
    write_dispatch(paths["dispatch"], answer.node_id)

    prepared, _ = invoke(capsys, prepare_args(paths), runtime(github))
    assert prepared["mode"] == "GENERATE"
    preparation = json.loads(paths["preparation"].read_text())
    assert preparation["plan"]["feedback"] == [
        "use the contributor-owned answer directly"
    ]
    assert preparation["confirm_comment_id"] == answer.node_id

    bound, _ = invoke(
        capsys,
        [
            "bind-confirmation",
            "--state",
            str(paths["state"]),
            "--preparation",
            str(paths["preparation"]),
            "--expected-preparation-sha256",
            sha256_file(paths["preparation"]),
            "--confirmation",
            str(paths["confirmation"]),
        ],
        runtime(github),
    )

    amended = paths["confirmation"].read_bytes()
    state_after = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert original_confirmation in amended
    assert b"use the contributor-owned answer directly" in amended
    assert state_after.phase is Phase.CONFIRMED
    assert state_after.result is None
    assert state_after.confirmation.version == confirmed.confirmation.version + 1
    assert state_after.confirmation.sha256 == hashlib.sha256(amended).hexdigest()
    assert state_after.confirmation.confirmed_by_comment_id == answer.node_id
    assert paths["handoff"].read_bytes() == original_handoff

    replayed, _ = invoke(
        capsys,
        [
            "bind-confirmation",
            "--state",
            str(paths["state"]),
            "--preparation",
            str(paths["preparation"]),
            "--expected-preparation-sha256",
            sha256_file(paths["preparation"]),
            "--confirmation",
            str(paths["confirmation"]),
        ],
        runtime(github),
    )
    assert replayed["replayed"] is True
    assert replayed["changed"] is False

    write_json(paths["state"], blocked.to_dict())
    recovered, _ = invoke(
        capsys,
        [
            "bind-confirmation",
            "--state",
            str(paths["state"]),
            "--preparation",
            str(paths["preparation"]),
            "--expected-preparation-sha256",
            sha256_file(paths["preparation"]),
            "--confirmation",
            str(paths["confirmation"]),
        ],
        runtime(github),
    )
    assert recovered["changed"] is True
    assert TaskState.from_dict(json.loads(paths["state"].read_text())) == state_after


@pytest.mark.parametrize(
    ("blocker_kind", "public_blocker", "expected_kind", "expected_text"),
    [
        (
            "CONTRIBUTOR_INPUT",
            (
                "Should the fixed metric use exact-match or normalized accuracy?\n\n"
                "Impact: The answer fixes the scientific evaluator reward."
            ),
            "blocked",
            "Should the fixed metric use exact-match or normalized accuracy?",
        ),
    ],
)
def test_generation_blocked_reply_contains_the_scientific_question(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    blocker_kind: str,
    public_blocker: str,
    expected_kind: str,
    expected_text: str,
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    state = json.loads(paths["state"].read_text())
    state["result"] = "BLOCKED"
    write_json(paths["state"], state)
    generation = load_fixture("generation-result.json")
    generation.update(
        {
            "status": "BLOCKED",
            "blocker_kind": blocker_kind,
            "public_blocker": public_blocker,
            "changed_paths": [],
            "validation_results": [
                {
                    "command": generation["validation_commands"][0],
                    "outcome": "NOT_RUN",
                    "details": "Generation could not continue.",
                }
            ],
        }
    )
    generation.update(
        {
            "decision_category": "CONTRIBUTOR_EVALUATION_REWARD",
            "contract_area": "EVALUATION_REWARD",
            "blocker_basis": {
                "proposal_gap_or_contradiction": "The accepted proposal names no scientific metric.",
                "official_evidence_gap": "No immutable source selects a metric.",
                "material_resolutions": [
                    "Use exact match.",
                    "Use normalized accuracy.",
                ],
                "no_default_reason": "The choice changes the scientific contract.",
                "public_question": (
                    "Should the fixed metric use exact-match or normalized accuracy?"
                ),
                "decision_impact": (
                    "The answer fixes the scientific evaluator reward."
                ),
            },
        }
    )
    generation_path = paths["private"] / "blocked-reply-generation.json"
    reply_path = paths["private"] / "blocked-reply.json"
    write_json(generation_path, generation)

    payload, _ = invoke(
        capsys,
        [
            "build-blocked-reply",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(generation_path),
            "--output",
            str(reply_path),
        ],
        runtime(github),
    )

    artifact = json.loads(reply_path.read_text())
    assert payload["kind"] == expected_kind
    assert artifact["kind"] == expected_kind
    assert expected_text in artifact["text"]


def test_independent_review_contributor_blocker_becomes_the_actionable_reply(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    state = json.loads(paths["state"].read_text())
    state["result"] = "BLOCKED"
    write_json(paths["state"], state)
    review = load_fixture("review-pass.json")
    question = "Should evaluation use exact-match or normalized accuracy?"
    review.update(
        {
            "decision": "BLOCKED",
            "blocker_kind": "CONTRIBUTOR_INPUT",
            "decision_category": "CONTRIBUTOR_EVALUATION_REWARD",
            "contract_area": "EVALUATION_REWARD",
            "blocker_basis": {
                "proposal_gap_or_contradiction": "The accepted proposal names no scientific metric.",
                "official_evidence_gap": "No immutable source selects a metric.",
                "material_resolutions": [
                    "Use exact match.",
                    "Use normalized accuracy.",
                ],
                "no_default_reason": "The choice changes the scientific contract.",
                "public_question": question,
                "decision_impact": "The answer fixes the scientific evaluator reward.",
            },
            "public_blocker": (
                question
                + "\n\nImpact: The answer fixes the scientific evaluator reward."
            ),
            "findings": [
                {
                    "severity": "BLOCKER",
                    "evidence": "The confirmed contract leaves both metrics open.",
                    "requirement": "Evaluation must select one fixed metric.",
                    "required_correction": "Bind the contributor-owned metric choice.",
                }
            ],
        }
    )
    review_path = paths["private"] / "blocked-review.json"
    reply_path = paths["private"] / "blocked-review-reply.json"
    write_json(review_path, review)

    payload, _ = invoke(
        capsys,
        [
            "build-blocked-reply",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(review_path),
            "--output",
            str(reply_path),
        ],
        runtime(github),
    )

    artifact = json.loads(reply_path.read_text())
    assert payload["kind"] == "blocked"
    assert artifact["kind"] == "blocked"
    assert question in artifact["text"]


def test_independent_review_internal_blocker_requires_automatic_correction(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    state = json.loads(paths["state"].read_text())
    state["result"] = "BLOCKED"
    write_json(paths["state"], state)
    review = load_fixture("review-pass.json")
    summary = (
        "Independent review could not verify a compatible evaluator transport "
        "within the bounded automatic repair flow."
    )
    review.update(
        {
            "decision": "BLOCKED",
            "blocker_kind": "INTERNAL",
            "decision_category": "IMPLEMENTATION_TRANSPORT",
            "public_blocker": summary,
            "findings": [
                {
                    "severity": "BLOCKER",
                    "evidence": "The evaluator transport could not be verified.",
                    "requirement": "Evaluation must use a supported transport.",
                    "required_correction": "Select and verify a supported adapter.",
                }
            ],
        }
    )
    review_path = paths["private"] / "internal-blocked-review.json"
    reply_path = paths["private"] / "internal-blocked-review-reply.json"
    write_json(review_path, review)

    payload, _ = invoke(
        capsys,
        [
            "build-blocked-reply",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(review_path),
            "--output",
            str(reply_path),
        ],
        runtime(github),
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert not reply_path.exists()


def test_internal_generation_blocker_is_rejected_before_public_reply(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    state = json.loads(paths["state"].read_text())
    state["result"] = "BLOCKED"
    write_json(paths["state"], state)
    blocker = (
        "The frozen compiler requires at least one Work GPU, but the confirmed "
        "contract is CPU-only."
    )
    summary = "Generation completed, but final compiler validation found WORK_GPU_INVALID."
    generation = load_fixture("generation-result.json")
    generation.update(
        {
            "status": "BLOCKED",
            "blocker_kind": "INTERNAL",
            "decision_category": "IMPLEMENTATION_WORKFLOW",
            "public_blocker": blocker,
            "summary": summary,
            "changed_paths": [
                "metric-task/environment/Dockerfile",
                "metric-task/tests/test.sh",
            ],
            "validation_results": [
                {
                    "command": generation["validation_commands"][0],
                    "outcome": "NOT_RUN",
                    "details": "WORK_GPU_INVALID at metric-task/task.toml:7.",
                }
            ],
            "warning_dispositions": [
                {
                    "warning": "The shared Judge runtime remains execution-dependent.",
                    "disposition": "BLOCKED",
                    "evidence": "The validator could not establish the requested GPU lane.",
                }
            ],
        }
    )
    generation_path = paths["private"] / "internal-generation.json"
    reply_path = paths["private"] / "internal-generation-reply.json"
    write_json(generation_path, generation)
    write_json(
        paths["validation_report"],
        {
            "ok": False,
            "task_dir": "output/metric-task",
            "errors": 1,
            "warnings": 0,
            "findings": [
                {
                    "severity": "ERROR",
                    "code": "WORK_GPU_INVALID",
                    "path": "metric-task/task.toml",
                    "message": "Work requires one GPU but the contract requests none.",
                }
            ],
            "compiler": {
                "status": "failed",
                "detail": "HarborTaskCompiler rejected work.gpu_count=0.",
            },
        },
    )

    payload, _ = invoke(
        capsys,
        [
            "build-blocked-reply",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(generation_path),
            "--validation-report",
            str(paths["validation_report"]),
            "--output",
            str(reply_path),
        ],
        runtime(github),
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert not reply_path.exists()


@pytest.mark.parametrize("publicly_bound", (True, False))
def test_contributor_generation_reply_does_not_depend_on_private_overlap(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    publicly_bound: bool,
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    state = json.loads(paths["state"].read_text())
    state["result"] = "BLOCKED"
    write_json(paths["state"], state)
    question = "Should the scientific evaluator use exact-match or normalized accuracy?"
    impact = "The answer fixes the evaluator reward and ranking semantics."
    public_blocker = f"{question}\n\nImpact: {impact}"
    generation = load_fixture("generation-result.json")
    generation.update(
        {
            "status": "BLOCKED",
            "blocker_kind": "CONTRIBUTOR_INPUT",
            "decision_category": "CONTRIBUTOR_EVALUATION_REWARD",
            "contract_area": "EVALUATION_REWARD",
            "blocker_basis": {
                "proposal_gap_or_contradiction": "The Proposal does not select one metric.",
                "official_evidence_gap": "Official evidence permits both metrics.",
                "material_resolutions": ["Use exact match.", "Use normalized accuracy."],
                "no_default_reason": "The choice changes scientific ranking semantics.",
                "public_question": question,
                "decision_impact": impact,
            },
            "public_blocker": public_blocker,
            "changed_paths": [],
            "validation_results": [
                {
                    "command": generation["validation_commands"][0],
                    "outcome": "NOT_RUN",
                    "details": "Generation awaits the contributor decision.",
                }
            ],
        }
    )
    generation_path = paths["private"] / "contributor-generation.json"
    reply_path = paths["private"] / "contributor-generation-reply.json"
    write_json(generation_path, generation)
    paths["handoff"].chmod(0o644)
    paths["handoff"].write_text(
        "Private handoff context:\n" + public_blocker + "\n",
        encoding="utf-8",
    )
    paths["handoff"].chmod(0o444)
    if publicly_bound:
        paths["proposal"].chmod(0o644)
        paths["proposal"].write_text(public_blocker + "\n", encoding="utf-8")
        paths["proposal"].chmod(0o444)
    payload, _ = invoke(
        capsys,
        [
            "build-blocked-reply",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(generation_path),
            "--output",
            str(reply_path),
        ],
        runtime(github),
    )

    artifact = json.loads(reply_path.read_text(encoding="utf-8"))
    assert payload["kind"] == "blocked"
    assert artifact["kind"] == "blocked"
    assert public_blocker in artifact["text"]
    assert "### Validation results" not in artifact["text"]
    assert "Generation awaits the contributor decision." not in artifact["text"]


def test_prepare_dry_run_validates_every_output_parent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    missing_parent = paths["private"] / "missing"
    args = prepare_args(paths, dry_run=True)
    args[args.index(str(paths["feedback"]))] = str(missing_parent / "feedback.json")
    payload, stderr = invoke(
        capsys,
        args,
        runtime(github),
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert github.fetches == 5
    assert not missing_parent.exists()


def test_validation_attestation_binds_reviewed_tree_and_all_lifecycle_inputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    attestation_sha = write_validation_attestation(paths)
    payload, _ = invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            "--validation-report",
            str(paths["validation_report"]),
            "--validation-attestation",
            str(paths["attestation"]),
            "--expected-validation-attestation-sha256",
            attestation_sha,
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        runtime(github),
    )
    expected_tree = task_tree_hash(paths["output"] / "metric-task")
    assert payload["task_tree_sha256"] == expected_tree
    assert payload["validation_attestation_sha256"] == attestation_sha

    (paths["output"] / "metric-task/instruction.md").write_text(
        "MUTATED AFTER REVIEW AND VALIDATION\n",
        encoding="utf-8",
    )
    payload, stderr = invoke(
        capsys,
        [
            "assemble-publication",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(paths["generation_ledger"]),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            "--validation-report",
            str(paths["validation_report"]),
            "--validation-attestation",
            str(paths["attestation"]),
            "--expected-validation-attestation-sha256",
            attestation_sha,
            "--expected-task-tree-sha256",
            expected_tree,
            "--output-root",
            str(paths["output"]),
            "--private-project-root",
            str(ROOT),
            "--public-project-root",
            str(paths["public_project"]),
            "--destination",
            str(paths["repository"]),
            "--manifest-out",
            str(paths["manifest"]),
        ],
        runtime(github),
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert not paths["repository"].exists()


def inject_private_tree_leak(
    paths: dict[str, Path],
    leak_source: str,
) -> bytes:
    if leak_source == "prompt":
        private_body = (ROOT / "automation/prompts/assumptions.md").read_bytes()
    elif leak_source == "skill-reference":
        private_body = (
            ROOT
            / ".agents/skills/harbor-task-agent/references/environment-design.md"
        ).read_bytes()
    elif leak_source == "openai-schema":
        private_body = (
            ROOT / "automation/schemas/openai/generation.schema.json"
        ).read_bytes()
    elif leak_source == "internal-schema":
        private_body = (ROOT / "automation/schemas/generation.schema.json").read_bytes()
    elif leak_source == "state":
        private_body = paths["state"].read_bytes()
    elif leak_source == "preparation":
        private_body = (paths["run"] / "preparation.json").read_bytes()
    elif leak_source == "transient-generation":
        private_body = (paths["run"] / "selected-generation.json").read_bytes()
    elif leak_source == "transient-review":
        private_body = (paths["run"] / "selected-initial-review.json").read_bytes()
    elif leak_source == "transient-validation":
        private_body = (
            paths["run"] / "selected-validation-report.json"
        ).read_bytes()
    elif leak_source == "durable-generation":
        private_body = paths["generation_ledger"].read_bytes()
    elif leak_source == "durable-reviews":
        private_body = paths["review_ledger"].read_bytes()
    else:
        private_body = (
            f"# Private {leak_source}\n\n".encode()
            + (f"{leak_source}-private-ledger-sentinel ".encode() * 40)
        )
        paths[leak_source].write_bytes(private_body)
        if leak_source == "confirmation":
            state = TaskState.from_dict(json.loads(paths["state"].read_text()))
            write_json(
                paths["state"],
                replace(
                    state,
                    confirmation=replace(
                        state.confirmation,
                        sha256=hashlib.sha256(private_body).hexdigest(),
                    ),
                ).to_dict(),
            )
    (paths["output"] / "metric-task/README.md").write_bytes(
        b"# Generated task\n\n" + private_body
    )
    return private_body


@pytest.mark.parametrize(
    "leak_source",
    (
        "prompt",
        "skill-reference",
        "openai-schema",
        "internal-schema",
        "confirmation",
        "handoff",
        "state",
    ),
)
def test_apply_generation_does_not_block_on_private_text_overlap(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    leak_source: str,
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    write_validation_attestation(paths)
    private_body = inject_private_tree_leak(paths, leak_source)
    write_validation_attestation(paths)

    payload, stderr = invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        runtime(github),
    )

    assert payload["result"] == "PASS"
    assert payload["phase"] == "PUBLISHING"
    assert stderr == ""
    assert (paths["output"] / "metric-task/README.md").read_bytes().endswith(
        private_body
    )


@pytest.mark.parametrize(
    "leak_source",
    (
        "prompt",
        "skill-reference",
        "openai-schema",
        "internal-schema",
        "confirmation",
        "handoff",
        "state",
        "durable-generation",
        "durable-reviews",
    ),
)
def test_assembly_does_not_block_on_private_text_overlap(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    leak_source: str,
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    write_validation_attestation(paths)
    invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        runtime(github),
    )
    private_body = inject_private_tree_leak(paths, leak_source)
    write_validation_attestation(paths, generation_result=paths["generation_ledger"])

    payload, stderr = invoke(
        capsys,
        [
            "assemble-publication",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(paths["generation_ledger"]),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths, assembly=True),
            "--output-root",
            str(paths["output"]),
            "--private-project-root",
            str(ROOT),
            "--public-project-root",
            str(paths["public_project"]),
            "--destination",
            str(paths["repository"]),
            "--manifest-out",
            str(paths["manifest"]),
        ],
        runtime(github),
    )

    assert payload["assembled"] is True
    assert stderr == ""
    assert (paths["repository"] / "metric-task/README.md").read_bytes().endswith(
        private_body
    )


@pytest.mark.parametrize("schema", [1, 2, 3])
def test_assembly_replay_validates_attestation_and_existing_manifest(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    schema: int,
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    attestation_sha = write_validation_attestation(paths)
    invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        runtime(github),
    )
    assembly_args = [
        "assemble-publication",
        "--state",
        str(paths["state"]),
        "--generation-result",
        str(paths["generation_ledger"]),
        "--initial-review",
        str(FIXTURES / "review-pass.json"),
        *validation_attestation_args(paths, assembly=True),
        "--output-root",
        str(paths["output"]),
        "--private-project-root",
        str(ROOT),
        "--public-project-root",
        str(paths["public_project"]),
        "--destination",
        str(paths["repository"]),
        "--manifest-out",
        str(paths["manifest"]),
    ]
    invoke(capsys, assembly_args, runtime(github))
    if schema != 3:
        from .test_generated_tree import make_legacy_manifest

        manifest = make_legacy_manifest(
            paths["repository"],
            TaskState.from_dict(json.loads(paths["state"].read_text())),
            cli_module._manifest(str(paths["manifest"])),
            schema=schema,
        )
        write_json(paths["manifest"], cli_module._manifest_dict(manifest))
    before_manifest = paths["manifest"].read_bytes()
    before_readme = (paths["repository"] / "README.md").read_bytes()
    before_provenance = (paths["repository"] / ".rsi/provenance.json").read_bytes()
    payload, _ = invoke(capsys, assembly_args, runtime(github))
    assert paths["manifest"].read_bytes() == before_manifest
    assert (paths["repository"] / "README.md").read_bytes() == before_readme
    assert (
        paths["repository"] / ".rsi/provenance.json"
    ).read_bytes() == before_provenance
    assert ("cluster_runner_tree_sha256" in payload) == (schema != 1)
    if schema != 1:
        assert payload["bundle_schema"] == schema
    assert payload["replayed"] is True
    provenance = json.loads(
        (paths["repository"] / ".rsi/provenance.json").read_text(encoding="utf-8")
    )
    assert provenance["validation_attestation_sha256"] == attestation_sha


@pytest.mark.parametrize(
    "field",
    [
        "task_tree_sha256",
        "generation_result_sha256",
        "initial_review_sha256",
        "validation_report_sha256",
        "validation_exit_code",
        "correction_count",
        "final_correction_performed",
        "public_commit",
    ],
)
def test_validation_attestation_rejects_mismatched_bound_field(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    field: str,
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    write_validation_attestation(paths)
    value = json.loads(paths["attestation"].read_text())
    value[field] = (
        not value[field]
        if field == "final_correction_performed"
        else (1 if field in {"correction_count", "validation_exit_code"} else "f" * 64)
    )
    write_json(paths["attestation"], value)
    payload, _ = invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            "--validation-report",
            str(paths["validation_report"]),
            "--validation-attestation",
            str(paths["attestation"]),
            "--expected-validation-attestation-sha256",
            sha256_file(paths["attestation"]),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        runtime(github),
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}


def test_apply_generation_rejects_incoherent_confirmed_state_at_decode(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    write_validation_attestation(paths)
    raw = json.loads(paths["state"].read_text())
    raw["confirmation"]["sha256"] = None
    write_json(paths["state"], raw)
    payload, stderr = invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        runtime(github),
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"


def test_live_generation_paths_reject_pre_decision_category_artifacts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    legacy_generation = FIXTURES / "generation-result-legacy.json"
    legacy_review = FIXTURES / "review-pass-legacy.json"
    with pytest.raises(AgentResultError):
        parse_generation_result(load_fixture(legacy_generation.name))
    with pytest.raises(AgentResultError):
        parse_review_result(load_fixture(legacy_review.name))
    legacy_assumptions = load_fixture("assumptions-result.json")
    del legacy_assumptions["decision_category"]
    with pytest.raises(AgentResultError):
        parse_assumptions_result(legacy_assumptions)

    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    attestation_sha256 = write_validation_attestation(
        paths,
        generation_result=legacy_generation,
        initial_review=legacy_review,
    )
    apply_argv = [
        "apply-generation",
        "--state",
        str(paths["state"]),
        "--generation-result",
        str(legacy_generation),
        "--initial-review",
        str(legacy_review),
        "--validation-report",
        str(paths["validation_report"]),
        "--validation-attestation",
        str(paths["attestation"]),
        "--expected-validation-attestation-sha256",
        attestation_sha256,
        "--output-root",
        str(paths["output"]),
        "--generation-ledger-out",
        str(paths["generation_ledger"]),
        "--review-ledger-out",
        str(paths["review_ledger"]),
    ]
    payload, _ = invoke(
        capsys,
        apply_argv,
        runtime(github),
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}
    assert not paths["generation_ledger"].exists()

    state = json.loads(paths["state"].read_text())
    state["result"] = "BLOCKED"
    write_json(paths["state"], state)
    reply_path = paths["private"] / "legacy-blocked-reply.json"
    payload, _ = invoke(
        capsys,
        [
            "build-blocked-reply",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(legacy_generation),
            "--output",
            str(reply_path),
        ],
        runtime(github),
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}
    assert not reply_path.exists()


def test_durable_publication_recovers_exact_pre_decision_category_ledgers(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    current_runtime = runtime(github)
    invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        current_runtime,
    )
    legacy_generation = FIXTURES / "generation-result-legacy.json"
    legacy_review = FIXTURES / "review-pass-legacy.json"
    paths["generation_ledger"].write_bytes(legacy_generation.read_bytes())
    attestation_sha256 = write_validation_attestation(
        paths,
        generation_result=legacy_generation,
        initial_review=legacy_review,
    )
    task_sha256 = task_tree_hash(paths["output"] / "metric-task")
    controller = paths["private"] / "controller"
    controller.mkdir()
    binding = controller / "publication-binding.json"
    bound, _ = invoke(
        capsys,
        [
            "build-publication-binding",
            "--state",
            str(paths["state"]),
            "--comments",
            str(paths["comments"]),
            "--viewer-login",
            github.viewer,
            "--validation-attestation-sha256",
            attestation_sha256,
            "--task-tree-sha256",
            task_sha256,
            "--output",
            str(binding),
        ],
        current_runtime,
    )
    reservation = paths["private"] / "reservation.json"
    inspected, _ = invoke(
        capsys,
        [
            "inspect-publication",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(paths["generation_ledger"]),
            "--validation-attestation",
            str(paths["attestation"]),
            "--binding",
            str(binding),
            "--expected-binding-sha256",
            str(bound["binding_sha256"]),
            "--expected-public-commit",
            PUBLIC_COMMIT,
            "--reservation-out",
            str(reservation),
        ],
        current_runtime,
    )
    assert inspected["action"] == "RESUME"
    assert inspected["task_tree_sha256"] == task_sha256
    assembled, _ = invoke(
        capsys,
        [
            "assemble-publication",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(paths["generation_ledger"]),
            "--initial-review",
            str(legacy_review),
            "--validation-report",
            str(paths["validation_report"]),
            "--validation-attestation",
            str(paths["attestation"]),
            "--expected-validation-attestation-sha256",
            attestation_sha256,
            "--expected-task-tree-sha256",
            task_sha256,
            "--output-root",
            str(paths["output"]),
            "--private-project-root",
            str(ROOT),
            "--public-project-root",
            str(paths["public_project"]),
            "--destination",
            str(paths["repository"]),
            "--manifest-out",
            str(paths["manifest"]),
        ],
        current_runtime,
    )
    assert assembled["assembled"] is True
    assert sha256_file(paths["generation_ledger"]) == sha256_file(legacy_generation)


@pytest.mark.parametrize("phase", [Phase.PUBLISHING, Phase.PUBLISHED])
def test_exact_base_publication_state_accepts_only_exact_base_durable_ledgers(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    phase: Phase,
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    confirmed = TaskState.from_dict(json.loads(paths["state"].read_text()))
    publication = (
        Publication(None, None, None, None)
        if phase is Phase.PUBLISHING
        else Publication(
            "metric-task-d128",
            "9001",
            "https://github.com/OpenRSI-Foundation/metric-task-d128",
            "d" * 64,
        )
    )
    base_state = replace(
        confirmed,
        skills=Skills("OpenRSI-Foundation/RSI-Skills", AUTOMATIC_FLOW_BASE_SKILLS_COMMIT),
        phase=phase,
        result=FinalStatus.PASS,
        publication=publication,
    )
    base_generation = load_fixture("generation-result-cd4f785.json")
    base_review = load_fixture("review-pass-cd4f785.json")

    parsed_generation = parse_durable_generation_result(
        base_generation,
        state=base_state,
    )
    parsed_review = parse_durable_review_result(
        base_review,
        state=base_state,
        expected_pass=ReviewPass.INITIAL,
        expected_correction_count=0,
    )

    assert parsed_generation.decision_category is DecisionCategory.NONE
    assert parsed_generation.contract_area.value == "NONE"
    assert parsed_review.decision_category is DecisionCategory.NONE
    assert parsed_review.contract_area.value == "NONE"
    non_base_state = replace(
        base_state,
        skills=Skills("OpenRSI-Foundation/RSI-Skills", "e" * 40),
    )
    with pytest.raises(AgentResultError):
        parse_durable_generation_result(base_generation, state=non_base_state)
    with pytest.raises(AgentResultError):
        parse_durable_review_result(
            base_review,
            state=non_base_state,
            expected_pass=ReviewPass.INITIAL,
            expected_correction_count=0,
        )


@pytest.mark.parametrize(
    ("phase", "expected_action"),
    ((Phase.PUBLISHING, "RESUME"), (Phase.PUBLISHED, "REPLY")),
)
def test_exact_base_publication_accepts_current_attestation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    phase: Phase,
    expected_action: str,
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    make_task_output(paths["output"])
    task_sha256 = task_tree_hash(paths["output"] / "metric-task")
    confirmed = TaskState.from_dict(json.loads(paths["state"].read_text()))
    publication = (
        Publication(None, None, None, None)
        if phase is Phase.PUBLISHING
        else Publication(
            "metric-task-d128",
            "9001",
            "https://github.com/OpenRSI-Foundation/metric-task-d128",
            task_sha256,
        )
    )
    base_state = replace(
        confirmed,
        skills=Skills("OpenRSI-Foundation/RSI-Skills", AUTOMATIC_FLOW_BASE_SKILLS_COMMIT),
        phase=phase,
        result=FinalStatus.PASS,
        publication=publication,
    )
    write_json(paths["state"], base_state.to_dict())
    base_generation = FIXTURES / "generation-result-cd4f785.json"
    base_review = FIXTURES / "review-pass-cd4f785.json"
    paths["generation_ledger"].write_bytes(base_generation.read_bytes())
    write_json(
        paths["review_ledger"],
        {
            "schema": 1,
            "initial": load_fixture(base_review.name),
            "rereview": None,
            "final_correction_performed": False,
        },
    )
    write_json(
        paths["validation_report"],
        {
            "ok": True,
            "task_dir": str(paths["output"] / "metric-task"),
            "errors": 0,
            "warnings": 0,
            "findings": [],
            "compiler": {"status": "passed", "detail": "compiled"},
        },
    )
    attestation = {
        "schema": 1,
        "public_commit": PUBLIC_COMMIT,
        "task_tree_sha256": task_sha256,
        "generation_result_sha256": sha256_file(base_generation),
        "initial_review_sha256": sha256_file(base_review),
        "rereview_sha256": None,
        "final_correction_performed": False,
        "correction_count": 0,
        "validation_report_sha256": sha256_file(paths["validation_report"]),
        "validation_exit_code": 0,
        "static_validation": {
            "command": "private validate_task.py --json with pinned Public Harness root",
            "result": "PASS",
        },
        "compiler_validation": {
            "command": "pinned Public RSI-Harness HarborTaskCompiler read-only compile",
            "result": "PASS",
        },
    }
    write_json(paths["attestation"], attestation)
    binding = paths["private"] / "base-publication-binding.json"
    bound, _ = invoke(
        capsys,
        [
            "build-publication-binding",
            "--state",
            str(paths["state"]),
            "--comments",
            str(paths["comments"]),
            "--viewer-login",
            github.viewer,
            "--validation-attestation-sha256",
            sha256_file(paths["attestation"]),
            "--task-tree-sha256",
            task_sha256,
            "--output",
            str(binding),
        ],
        current_runtime,
    )
    reservation = paths["private"] / "base-reservation.json"

    inspected, stderr = invoke(
        capsys,
        [
            "inspect-publication",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(paths["generation_ledger"]),
            "--validation-attestation",
            str(paths["attestation"]),
            "--binding",
            str(binding),
            "--expected-binding-sha256",
            str(bound["binding_sha256"]),
            "--expected-public-commit",
            PUBLIC_COMMIT,
            "--reservation-out",
            str(reservation),
        ],
        current_runtime,
    )

    assert stderr == ""
    assert inspected["action"] == expected_action
    if phase is Phase.PUBLISHING:
        assembled, _ = invoke(
            capsys,
            [
                "assemble-publication",
                "--state",
                str(paths["state"]),
                "--generation-result",
                str(paths["generation_ledger"]),
                "--initial-review",
                str(base_review),
                "--validation-report",
                str(paths["validation_report"]),
                "--validation-attestation",
                str(paths["attestation"]),
                "--expected-validation-attestation-sha256",
                sha256_file(paths["attestation"]),
                "--expected-task-tree-sha256",
                task_sha256,
                "--output-root",
                str(paths["output"]),
                "--private-project-root",
                str(ROOT),
                "--public-project-root",
                str(paths["public_project"]),
                "--destination",
                str(paths["repository"]),
                "--manifest-out",
                str(paths["manifest"]),
            ],
            current_runtime,
        )
        assert assembled["assembled"] is True


def test_durable_result_loader_rejects_ineligible_state_and_non_success_legacy_shapes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    confirmed = TaskState.from_dict(json.loads(paths["state"].read_text()))
    legacy_generation = load_fixture("generation-result-legacy.json")
    legacy_review = load_fixture("review-pass-legacy.json")
    with pytest.raises(AgentResultError):
        parse_durable_generation_result(legacy_generation, state=confirmed)

    make_task_output(paths["output"])
    invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        runtime(github),
    )
    publishing = TaskState.from_dict(json.loads(paths["state"].read_text()))
    current = parse_durable_generation_result(
        load_fixture("generation-result.json"), state=publishing
    )
    assert current.decision_category is DecisionCategory.NONE
    assert parse_durable_generation_result(
        legacy_generation, state=publishing
    ).decision_category is DecisionCategory.NONE
    assert parse_durable_review_result(
        legacy_review,
        state=publishing,
        expected_pass=ReviewPass.INITIAL,
        expected_correction_count=0,
    ).decision_category is DecisionCategory.NONE
    assert parse_durable_review_result(
        load_fixture("review-pass.json"),
        state=publishing,
        expected_pass=ReviewPass.INITIAL,
        expected_correction_count=0,
    ).decision_category is DecisionCategory.NONE
    published = replace(
        publishing,
        phase=Phase.PUBLISHED,
        publication=Publication(
            "metric-task-d128",
            "9001",
            "https://github.com/OpenRSI-Foundation/metric-task-d128",
            task_tree_hash(paths["output"] / "metric-task"),
        ),
    )
    published.to_dict()
    assert parse_durable_generation_result(
        legacy_generation, state=published
    ).decision_category is DecisionCategory.NONE

    malformed_generation = [
        {**legacy_generation, "status": "BLOCKED"},
        {
            **legacy_generation,
            "status": "BLOCKED",
            "blocker_kind": "INTERNAL",
            "public_blocker": "Legacy internal failure.",
        },
        {
            **legacy_generation,
            "status": "BLOCKED",
            "blocker_kind": "CONTRIBUTOR_INPUT",
            "contract_area": "EVALUATION_REWARD",
            "public_blocker": "Which metric?\n\nImpact: The reward changes.",
        },
        {**legacy_generation, "unexpected": "value"},
        {key: value for key, value in legacy_generation.items() if key != "summary"},
    ]
    for value in malformed_generation:
        with pytest.raises(AgentResultError):
            parse_durable_generation_result(value, state=publishing)

    malformed_review = [
        {**legacy_review, "decision": "BLOCKED"},
        {
            **legacy_review,
            "decision": "BLOCKED",
            "blocker_kind": "INTERNAL",
            "public_blocker": "Legacy internal failure.",
        },
        {
            **legacy_review,
            "decision": "BLOCKED",
            "blocker_kind": "CONTRIBUTOR_INPUT",
            "contract_area": "EVALUATION_REWARD",
            "public_blocker": "Which metric?\n\nImpact: The reward changes.",
        },
        {**legacy_review, "unexpected": "value"},
        {key: value for key, value in legacy_review.items() if key != "checks_rerun"},
    ]
    for value in malformed_review:
        with pytest.raises(AgentResultError):
            parse_durable_review_result(
                value,
                state=publishing,
                expected_pass=ReviewPass.INITIAL,
                expected_correction_count=0,
            )


def test_assembly_dry_run_uses_real_task_five_preflight(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path / "work", capsys, github)
    make_task_output(paths["output"])
    attestation_sha = write_validation_attestation(paths)
    invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            "--validation-report",
            str(paths["validation_report"]),
            "--validation-attestation",
            str(paths["attestation"]),
            "--expected-validation-attestation-sha256",
            attestation_sha,
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        runtime(github),
    )
    bad_project = tmp_path / "trusted-private"
    (bad_project / ".agents/skills/harbor-task-validator").mkdir(parents=True)
    bad_runtime = Runtime(
        environ={
            "RSI_DISCUSSION_APP_TOKEN": TOKEN,
            "RSI_DISCUSSION_BOT_LOGIN": github.viewer,
            "RSI_PUBLISH_TOKEN": PUBLISH_TOKEN,
        },
        github_client_factory=lambda token: github,
        private_project_root=bad_project,
    )
    payload, _ = invoke(
        capsys,
        [
            "assemble-publication",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(paths["generation_ledger"]),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            "--validation-report",
            str(paths["validation_report"]),
            "--validation-attestation",
            str(paths["attestation"]),
            "--expected-validation-attestation-sha256",
            attestation_sha,
            "--expected-task-tree-sha256",
            task_tree_hash(paths["output"] / "metric-task"),
            "--output-root",
            str(paths["output"]),
            "--private-project-root",
            str(bad_project),
            "--public-project-root",
            str(paths["public_project"]),
            "--destination",
            str(paths["repository"]),
            "--manifest-out",
            str(paths["manifest"]),
            "--dry-run",
        ],
        bad_runtime,
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}
    assert not paths["repository"].exists()
    assert not paths["manifest"].exists()


def test_publish_uses_real_publisher_and_published_replay_has_no_http_or_git_mutation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    current_runtime = runtime(github)
    invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        current_runtime,
    )
    invoke(
        capsys,
        [
            "assemble-publication",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(paths["generation_ledger"]),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths, assembly=True),
            "--output-root",
            str(paths["output"]),
            "--private-project-root",
            str(ROOT),
            "--public-project-root",
            str(paths["public_project"]),
            "--destination",
            str(paths["repository"]),
            "--manifest-out",
            str(paths["manifest"]),
        ],
        current_runtime,
    )

    http = FakePublishHTTP(
        [
            http_response({}, 404),
            http_response(repository_payload(), 201),
            http_response({}, 404),
            http_response({}, 404),
            http_response([]),
            http_response([]),
            http_response(repository_payload(size=12)),
            http_response(provenance_payload(paths["repository"])),
            http_response({"id": 42}, 201),
            http_response({}, 204),
        ]
    )
    runner = FakePublishRunner()

    def publisher_factory(token: str, reserve_repository):
        return Publisher(
            token,
            reserve_repository=reserve_repository,
            http=http,
            runner=runner,
            api_url="https://api.github.test",
        )

    publish_runtime = runtime(github, publisher_factory=publisher_factory)
    argv = [
        "publish",
        "--state",
        str(paths["state"]),
        "--manifest",
        str(paths["manifest"]),
    ]
    payload, _ = invoke(capsys, argv, publish_runtime)
    assert payload == {
        "command": "publish",
        "created": True,
        "dry_run": False,
        "ok": True,
        "published": True,
        "pushed": True,
        "repository_name": "metric-task-d128",
        "team_access": True,
    }
    published = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert published.phase is Phase.PUBLISHED
    assert published.publication.repository_id == "9001"
    request_count = len(http.requests)
    runner_count = len(runner.calls)
    state_before = (paths["state"].stat().st_mtime_ns, paths["state"].read_bytes())

    replay, _ = invoke(capsys, argv, publish_runtime)
    assert replay["replayed"] is True
    assert len(http.requests) == request_count
    assert len(runner.calls) == runner_count
    assert state_before == (paths["state"].stat().st_mtime_ns, paths["state"].read_bytes())


def test_publish_dry_run_validates_manifest_without_calling_publisher(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    current_runtime = runtime(github)
    invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        current_runtime,
    )
    invoke(
        capsys,
        [
            "assemble-publication",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(paths["generation_ledger"]),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths, assembly=True),
            "--output-root",
            str(paths["output"]),
            "--private-project-root",
            str(ROOT),
            "--public-project-root",
            str(paths["public_project"]),
            "--destination",
            str(paths["repository"]),
            "--manifest-out",
            str(paths["manifest"]),
        ],
        current_runtime,
    )

    def forbidden_factory(*_: object) -> Publisher:
        raise AssertionError("publisher must not be constructed during dry-run")

    before = paths["state"].read_bytes()
    payload, _ = invoke(
        capsys,
        [
            "publish",
            "--state",
            str(paths["state"]),
            "--manifest",
            str(paths["manifest"]),
            "--dry-run",
        ],
        runtime(github, publisher_factory=forbidden_factory),
    )
    assert payload["validated"] is True
    assert payload["published"] is False
    assert paths["state"].read_bytes() == before


def test_post_reply_uses_bound_public_artifact_and_dry_run_never_mutates_discussion(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    applied = apply_blocked_assumptions(paths, capsys, current_runtime)
    assert applied["reply_artifact_sha256"] == sha256_file(paths["public_reply"])
    before = paths["state"].read_bytes()
    payload, _ = invoke(
        capsys,
        [
            "post-reply",
            "--state",
            str(paths["state"]),
            "--comments",
            str(paths["comments"]),
            "--kind",
            "blocked",
            "--reply-artifact",
            str(paths["public_reply"]),
            "--expected-reply-artifact-sha256",
            sha256_file(paths["public_reply"]),
            "--dry-run",
        ],
        current_runtime,
    )
    assert payload["posted"] is False
    assert not github.upserts
    assert paths["state"].read_bytes() == before

    payload, stderr = invoke(
        capsys,
        [
            "post-reply",
            "--state",
            str(paths["state"]),
            "--comments",
            str(paths["comments"]),
            "--kind",
            "status",
            "--text-file",
            TOKEN,
            "--dry-run",
        ],
        current_runtime,
        expected_code=2,
    )
    assert payload == {"error": "usage", "ok": False}
    assert stderr == "discussion-task: invalid arguments\n"


def test_ready_assumptions_post_one_informational_accepted_reply(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    argv = [
        "post-reply",
        "--state",
        str(paths["state"]),
        "--comments",
        str(paths["comments"]),
        "--kind",
        "accepted",
    ]

    first, _ = invoke(capsys, argv, current_runtime)
    replay, _ = invoke(capsys, argv, current_runtime)

    assert first["posted"] is True
    assert first["replayed"] is False
    assert replay["posted"] is False
    assert replay["replayed"] is True
    assert len(github.upserts) == 1
    assert github.upserts[-1]["kind"] == "accepted"
    assert github.upserts[-1]["version"] == 1
    assert "ACCEPTED" in github.upserts[-1]["body"]
    assert "/task" not in github.upserts[-1]["body"]


def test_accepted_reply_retries_idempotently_in_successful_later_phases(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    make_task_output(paths["output"])
    current_runtime = runtime(github)
    invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(FIXTURES / "generation-result.json"),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        current_runtime,
    )
    argv = [
        "post-reply",
        "--state",
        str(paths["state"]),
        "--comments",
        str(paths["comments"]),
        "--kind",
        "accepted",
    ]

    publishing, _ = invoke(capsys, argv, current_runtime)
    publishing_replay, _ = invoke(capsys, argv, current_runtime)
    state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    published = replace(
        state,
        phase=Phase.PUBLISHED,
        publication=Publication(
            "metric-task-d128",
            "9001",
            "https://github.com/OpenRSI-Foundation/metric-task-d128",
            task_tree_hash(paths["output"] / "metric-task"),
        ),
    )
    write_json(paths["state"], published.to_dict())
    published_replay, _ = invoke(capsys, argv, current_runtime)

    assert publishing["posted"] is True
    assert publishing_replay["replayed"] is True
    assert published_replay["replayed"] is True
    assert len(github.upserts) == 1
    assert github.upserts[0]["kind"] == "accepted"
    assert github.upserts[0]["version"] == published.confirmation.version


def test_blocked_assumptions_cannot_post_accepted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    apply_blocked_assumptions(paths, capsys, current_runtime)

    payload, stderr = invoke(
        capsys,
        [
            "post-reply",
            "--state",
            str(paths["state"]),
            "--comments",
            str(paths["comments"]),
            "--kind",
            "accepted",
        ],
        current_runtime,
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert github.upserts == []


def test_progress_reply_appends_each_continuous_phase_for_the_task_command(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)

    first, _ = invoke(
        capsys,
        [
            "post-reply",
            "--preparation",
            str(paths["preparation"]),
            "--expected-preparation-sha256",
            sha256_file(paths["preparation"]),
            "--kind",
            "progress",
            "--progress",
            "assumptions",
        ],
        current_runtime,
    )
    assert first == {
        "command": "post-reply",
        "dry_run": False,
        "kind": "progress",
        "ok": True,
        "posted": True,
        "replayed": False,
    }
    first_upsert = github.upserts[-1]
    assert first_upsert["kind"] == "progress"
    assert first_upsert["version"] == 0
    assert first_upsert["triggering_comment_node_id"] == "DC_start"
    assert (
        "⏳ Task is building. Minor revisions may still be needed in some cases. "
        "This usually takes about 5–15 minutes."
    ) in first_upsert["body"]
    assert "resolved" not in first_upsert["body"].casefold()
    assert "5–15 minutes" in first_upsert["body"]

    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    second, _ = invoke(
        capsys,
        [
            "post-reply",
            "--preparation",
            str(paths["preparation"]),
            "--expected-preparation-sha256",
            sha256_file(paths["preparation"]),
            "--kind",
            "progress",
            "--progress",
            "generation",
        ],
        current_runtime,
    )
    assert second["posted"] is True
    second_upsert = github.upserts[-1]
    assert second_upsert["kind"] == "progress"
    assert second_upsert["version"] == 0
    assert second_upsert["triggering_comment_node_id"] == "DC_start"
    assert "generating the task package" in second_upsert["body"]
    assert first_upsert["body"].split("\n")[-1] == second_upsert["body"].split("\n")[-1]

    payload, stderr = invoke(
        capsys,
        [
            "post-reply",
            "--preparation",
            str(paths["preparation"]),
            "--expected-preparation-sha256",
            sha256_file(paths["preparation"]),
            "--kind",
            "progress",
            "--progress",
            "waiting",
        ],
        current_runtime,
        expected_code=2,
    )
    assert payload == {"error": "usage", "ok": False}
    assert stderr == "discussion-task: invalid arguments\n"
    assert len(github.upserts) == 2


@pytest.mark.parametrize("report_kind", ["assumptions", "generation", "review"])
def test_failed_progress_preserves_rejected_agent_explanation_without_saving_state(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    report_kind: str,
) -> None:
    from automation.tests.test_agent_results import (
        assumptions_payload,
        generation_payload,
        review_payload,
    )

    explanation = (
        "required frozen held-out set/bootstrap/cache absent; producing set requires "
        "executing pipeline/model forbidden at Stages 7–8. No task files written.\n\n"
        + "Full diagnostic evidence: source=/mnt/data/frozen-set; setup.sh was not run.\n" * 80
    ).strip()
    factory, parser = {
        "assumptions": (assumptions_payload, parse_assumptions_result),
        "generation": (generation_payload, parse_generation_result),
        "review": (review_payload, parse_review_result),
    }[report_kind]
    report = factory(public_blocker=explanation)
    report["decision" if report_kind == "review" else "status"] = "BLOCKED"
    with pytest.raises(AgentResultError):
        parser(report)

    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    result_path = tmp_path / "rejected-agent-result.json"
    write_json(result_path, report)
    before = paths["state"].read_bytes() if paths["state"].exists() else None
    result_bytes = result_path.read_bytes()
    result, stderr = invoke(
        capsys,
        [
            "post-reply", "--preparation", str(paths["preparation"]),
            "--expected-preparation-sha256", sha256_file(paths["preparation"]),
            "--kind", "progress", "--progress", "failed",
            "--agent-result", str(result_path),
        ],
        current_runtime,
    )
    assert result["posted"] is True
    assert stderr == ""
    reply = github.upserts[-1]
    assert explanation in reply["body"]
    assert "Task preparation failed before completion" in reply["body"]
    assert "No contributor action is required" not in reply["body"]
    assert reply["kind"] == "progress"
    assert reply["triggering_comment_node_id"] == "DC_start"
    assert result_path.read_bytes() == result_bytes
    assert (paths["state"].read_bytes() if paths["state"].exists() else None) == before


@pytest.mark.parametrize("content", [None, "", "{}"])
def test_failed_progress_without_agent_diagnostic_keeps_generic_reply(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str | None,
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    result_path = tmp_path / "agent-result.json"
    if content is not None:
        result_path.write_text(content)
    result, _ = invoke(
        capsys,
        [
            "post-reply", "--preparation", str(paths["preparation"]),
            "--expected-preparation-sha256", sha256_file(paths["preparation"]),
            "--kind", "progress", "--progress", "failed",
            "--agent-result", str(result_path),
        ],
        current_runtime,
    )
    assert result["posted"] is True
    assert "internal workflow failure" in github.upserts[-1]["body"]
    assert "Agent-provided feedback" not in github.upserts[-1]["body"]


def test_successful_progress_rejects_agent_failure_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    result, _ = invoke(
        capsys,
        [
            "post-reply", "--preparation", str(paths["preparation"]),
            "--expected-preparation-sha256", sha256_file(paths["preparation"]),
            "--kind", "progress", "--progress", "publication",
            "--agent-result", str(tmp_path / "agent-result.json"),
        ],
        current_runtime,
        expected_code=3,
    )
    assert result == {"error": "invalid-input", "ok": False}
    assert github.upserts == []


def test_blocked_replay_rejects_missing_controller_reply_identity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    apply_blocked_assumptions(paths, capsys, current_runtime)
    paths["public_reply"].unlink()
    before = paths["state"].read_bytes()

    payload, stderr = invoke(
        capsys,
        apply_assumptions_args(
            paths,
            paths["private"] / "blocked-assumptions.json",
        ),
        current_runtime,
        expected_code=3,
    )

    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert paths["state"].read_bytes() == before
    assert not paths["public_reply"].exists()


def test_post_reply_refetches_complete_history_and_retry_is_idempotent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    apply_blocked_assumptions(paths, capsys, current_runtime)
    argv = [
        "post-reply",
        "--state",
        str(paths["state"]),
        "--comments",
        str(paths["comments"]),
        "--kind",
        "blocked",
        "--reply-artifact",
        str(paths["public_reply"]),
        "--expected-reply-artifact-sha256",
        sha256_file(paths["public_reply"]),
    ]
    first, _ = invoke(capsys, argv, current_runtime)
    assert first["posted"] is True
    assert github.upserts[-1]["triggering_comment_node_id"] == "DC_start"
    assert ";trigger=DC_start -->" in github.upserts[-1]["body"]
    fetches = github.fetches
    second, _ = invoke(capsys, argv, current_runtime)
    assert second["posted"] is False
    assert second["replayed"] is True
    assert len(github.upserts) == 1
    assert github.fetches > fetches


def test_post_reply_rejects_authoritative_trigger_edited_after_prepare(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    apply_blocked_assumptions(paths, capsys, current_runtime)
    github.comments = [
        comment
        if comment.node_id != "DC_start"
        else replace(comment, updated_at="2026-08-25T00:09:00Z")
        for comment in github.comments
    ]
    payload, stderr = invoke(
        capsys,
        [
            "post-reply",
            "--state",
            str(paths["state"]),
            "--comments",
            str(paths["comments"]),
            "--kind",
            "blocked",
            "--reply-artifact",
            str(paths["public_reply"]),
            "--expected-reply-artifact-sha256",
            sha256_file(paths["public_reply"]),
        ],
        current_runtime,
        expected_code=4,
    )
    assert payload == {"error": "authorization-failed", "ok": False}
    assert stderr == "discussion-task: authorization failed\n"
    assert not github.upserts


@pytest.mark.parametrize(
    "change",
    ["proposal-body", "edited-review", "replacement-review"],
)
def test_post_reply_rejects_obsolete_proposal_or_review_authority(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    change: str,
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    apply_blocked_assumptions(paths, capsys, current_runtime)
    if change == "proposal-body":
        github.discussion = replace(
            github.discussion,
            body=github.discussion.body + "\nAuthoritative edit.",
        )
    elif change == "edited-review":
        github.comments = [
            comment
            if comment.node_id != "DC_review"
            else replace(
                comment,
                body=comment.body.replace("Strong Accept", "Reject"),
                updated_at="2026-08-25T00:08:00Z",
            )
            for comment in github.comments
        ]
    else:
        github.comments.append(
            DiscussionComment(
                node_id="DC_new_review",
                body=(
                    '<!-- rsi-proposal-review:{"schema":1,"decision":"Accept",'
                    '"proposal_sha256":"'
                    + github.approval.sha256
                    + '","discussion_node_id":"D_kw128"} -->'
                ),
                author_login=github.viewer,
                author_id=100,
                created_at="2026-08-25T00:08:00Z",
                updated_at="2026-08-25T00:08:00Z",
            )
        )
    payload, _ = invoke(
        capsys,
        [
            "post-reply",
            "--state",
            str(paths["state"]),
            "--comments",
            str(paths["comments"]),
            "--kind",
            "blocked",
            "--reply-artifact",
            str(paths["public_reply"]),
            "--expected-reply-artifact-sha256",
            sha256_file(paths["public_reply"]),
        ],
        current_runtime,
        expected_code=4,
    )
    assert payload == {"error": "authorization-failed", "ok": False}
    assert not github.upserts


def test_stale_proposal_reply_allows_old_equal_and_missing_approval_idempotently(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths, current_runtime = advance_to_stale(tmp_path, capsys, github)
    argv = [
        "post-reply",
        "--state",
        str(paths["state"]),
        "--comments",
        str(paths["comments"]),
        "--kind",
        "stale-proposal",
        "--reply-artifact",
        str(paths["public_reply"]),
        "--expected-reply-artifact-sha256",
        sha256_file(paths["public_reply"]),
    ]
    payload, _ = invoke(capsys, argv, current_runtime)
    assert payload["posted"] is True
    assert payload["replayed"] is False
    assert len(github.upserts) == 1

    payload, _ = invoke(capsys, argv, current_runtime)
    assert payload["posted"] is False
    assert payload["replayed"] is True
    assert len(github.upserts) == 1

    github.discussion = replace(
        github.discussion,
        body=github.discussion.body + "\nUnreviewed semantic edit.",
    )
    payload, _ = invoke(capsys, argv, current_runtime)
    assert payload["posted"] is False
    assert payload["replayed"] is True
    assert len(github.upserts) == 1


def test_stale_proposal_reply_rejects_new_accepted_approval_on_every_retry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths, current_runtime = advance_to_stale(tmp_path, capsys, github)
    edited = replace(
        github.discussion,
        body=github.discussion.body + "\nAccepted semantic edit.",
    )
    github.discussion = edited
    edited_hash = canonical_proposal_hash(edited.title, edited.body)
    github.comments.append(
        DiscussionComment(
            node_id="DC_new_review",
            body=(
                '<!-- rsi-proposal-review:{"schema":1,"decision":"Strong Accept",'
                '"proposal_sha256":"'
                + edited_hash
                + '","discussion_node_id":"D_kw128"} -->'
            ),
            author_login=github.viewer,
            author_id=100,
            created_at="2026-08-25T00:08:00Z",
            updated_at="2026-08-25T00:08:00Z",
        )
    )
    argv = [
        "post-reply",
        "--state",
        str(paths["state"]),
        "--comments",
        str(paths["comments"]),
        "--kind",
        "stale-proposal",
        "--reply-artifact",
        str(paths["public_reply"]),
        "--expected-reply-artifact-sha256",
        sha256_file(paths["public_reply"]),
    ]
    for _ in range(2):
        payload, stderr = invoke(
            capsys,
            argv,
            current_runtime,
            expected_code=4,
        )
        assert payload == {"error": "authorization-failed", "ok": False}
        assert stderr == "discussion-task: authorization failed\n"
        assert not github.upserts


def test_generated_task_file_cannot_be_used_as_reply_artifact(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    current_runtime = runtime(github)
    invoke(capsys, prepare_args(paths), current_runtime)
    apply_blocked_assumptions(paths, capsys, current_runtime)
    make_task_output(paths["output"])
    task_prose = paths["output"] / "metric-task/instruction.md"
    payload, _ = invoke(
        capsys,
        [
            "post-reply",
            "--state",
            str(paths["state"]),
            "--comments",
            str(paths["comments"]),
            "--kind",
            "blocked",
            "--reply-artifact",
            str(task_prose),
            "--expected-reply-artifact-sha256",
            sha256_file(task_prose),
        ],
        current_runtime,
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}
    assert not github.upserts


@pytest.mark.parametrize("bad_number", [True, False, "128", 128.0, 0, -1])
def test_dispatch_rejects_boolean_float_string_and_nonpositive_numbers(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_number: object,
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    dispatch = dict(load_fixture("accepted-discussion.json")["dispatch"])
    dispatch["discussion_number"] = bad_number
    write_json(paths["dispatch"], dispatch)
    payload, stderr = invoke(
        capsys,
        prepare_args(paths),
        runtime(github),
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"
    assert github.fetches == 0


def test_malformed_json_duplicate_keys_symlinks_and_exception_payloads_are_redacted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    paths["dispatch"].write_text(
        '{"source_repository":"OpenRSI-Foundation/OpenRSI-Index","discussion_number":128,'
        '"discussion_number":128,"discussion_node_id":"D_kw128",'
        '"triggering_comment_node_id":"DC_start","payload":"'
        + PRIVATE_ERROR
        + '"}',
        encoding="utf-8",
    )
    invoke(capsys, prepare_args(paths), runtime(github), expected_code=3)

    real_dispatch = paths["private"] / "real-dispatch.json"
    write_dispatch(real_dispatch, "DC_start")
    paths["dispatch"].unlink()
    paths["dispatch"].symlink_to(real_dispatch)
    invoke(capsys, prepare_args(paths), runtime(github), expected_code=3)

    paths["dispatch"].unlink()
    write_dispatch(paths["dispatch"], "DC_start")
    payload, stderr = invoke(
        capsys,
        prepare_args(paths),
        runtime(RaisingGitHubClient()),
        expected_code=5,
    )
    assert payload == {"error": "operation-failed", "ok": False}
    assert stderr == "discussion-task: operation failed\n"


def test_descriptor_anchored_read_rejects_file_to_symlink_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    victim = tmp_path / "victim.json"
    private = tmp_path / "private.json"
    victim.write_text('{"safe":true}\n', encoding="utf-8")
    private.write_text(PRIVATE_PROPOSAL, encoding="utf-8")
    real_open = cli_module.os.open
    swapped = False

    def swapping_open(
        path: str | bytes,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal swapped
        if dir_fd is not None and path == victim.name and not swapped:
            swapped = True
            victim.unlink()
            victim.symlink_to(private)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(cli_module.os, "open", swapping_open)
    with pytest.raises(cli_module.InvalidInput, match="input file was invalid"):
        cli_module._read_bytes(str(victim))
    assert swapped is True


def test_descriptor_anchored_write_rejects_parent_swap_without_redirecting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_parent = tmp_path / "out"
    moved_parent = tmp_path / "out-before-swap"
    output_parent.mkdir()
    target = output_parent / "result.json"
    real_rename = cli_module.os.rename
    swapped = False

    def swapping_rename(
        source: str | bytes,
        destination: str | bytes,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal swapped
        if src_dir_fd is not None and dst_dir_fd is not None and not swapped:
            swapped = True
            real_rename(output_parent, moved_parent)
            output_parent.mkdir()
        real_rename(
            source,
            destination,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
        )

    monkeypatch.setattr(cli_module.os, "rename", swapping_rename)
    with pytest.raises(cli_module.OperationFailure, match="atomic output failed"):
        cli_module._atomic_write(str(target), b'{"safe":true}\n')
    assert swapped is True
    assert not target.exists()


def test_output_root_empty_check_rejects_hidden_nonempty_symlink_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "output"
    hidden = tmp_path / "hidden-output"
    empty = tmp_path / "empty"
    output.mkdir()
    empty.mkdir()
    (output / "secret-task").mkdir()
    (output / "secret-task/instruction.md").write_text(
        PRIVATE_PROPOSAL,
        encoding="utf-8",
    )
    real_scandir = cli_module.os.scandir
    swapped = False

    def swapping_scandir(path: object) -> object:
        nonlocal swapped
        if not swapped:
            swapped = True
            output.rename(hidden)
            output.symlink_to(empty, target_is_directory=True)
        return real_scandir(path)

    monkeypatch.setattr(cli_module.os, "scandir", swapping_scandir)
    with pytest.raises(cli_module.InvalidInput, match="task output"):
        cli_module._output_root_is_empty(str(output))
    assert swapped is True
    assert output.is_symlink()
    assert (hidden / "secret-task/instruction.md").read_text() == PRIVATE_PROPOSAL


def test_output_root_empty_check_rejects_directory_identity_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "output"
    moved = tmp_path / "output-before-swap"
    output.mkdir()
    real_scandir = cli_module.os.scandir
    swapped = False

    def swapping_scandir(path: object) -> object:
        nonlocal swapped
        if not swapped:
            swapped = True
            output.rename(moved)
            output.mkdir()
        return real_scandir(path)

    monkeypatch.setattr(cli_module.os, "scandir", swapping_scandir)
    with pytest.raises(cli_module.InvalidInput, match="task output"):
        cli_module._output_root_is_empty(str(output))
    assert swapped is True
    assert output.is_dir()


def test_secret_flags_and_untrusted_boolean_generation_fields_fail_without_echo(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = advance_to_confirmed(tmp_path, capsys, github)
    payload, stderr = invoke(
        capsys,
        [*prepare_args(paths), "--token", TOKEN + PRIVATE_ERROR],
        runtime(github),
        expected_code=2,
    )
    assert payload == {"error": "usage", "ok": False}
    assert stderr == "discussion-task: invalid arguments\n"

    make_task_output(paths["output"])
    invalid_generation = paths["private"] / "invalid-generation.json"
    value = load_fixture("generation-result.json")
    value["correction_count"] = True
    value["summary"] = PRIVATE_ERROR
    write_json(invalid_generation, value)
    payload, stderr = invoke(
        capsys,
        [
            "apply-generation",
            "--state",
            str(paths["state"]),
            "--generation-result",
            str(invalid_generation),
            "--initial-review",
            str(FIXTURES / "review-pass.json"),
            *validation_attestation_args(paths),
            "--output-root",
            str(paths["output"]),
            "--generation-ledger-out",
            str(paths["generation_ledger"]),
            "--review-ledger-out",
            str(paths["review_ledger"]),
        ],
        runtime(github),
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"


def test_manifest_contract_rejects_boolean_schema_and_never_reconstructs_from_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHubClient()
    paths = command_paths(tmp_path)
    paths["repository"].mkdir()
    write_json(
        paths["manifest"],
        {
            "schema": True,
            "repository_root": str(paths["repository"]),
            "slug": "metric-task",
            "task_tree_sha256": "a" * 64,
            "validator_tree_sha256": "b" * 64,
            "readme_base64": base64.b64encode(b"private task").decode(),
            "provenance_base64": base64.b64encode(b"{}\n").decode(),
        },
    )
    write_json(paths["state"], {"private": PRIVATE_ERROR})
    payload, stderr = invoke(
        capsys,
        [
            "publish",
            "--state",
            str(paths["state"]),
            "--manifest",
            str(paths["manifest"]),
            "--dry-run",
        ],
        runtime(github),
        expected_code=3,
    )
    assert payload == {"error": "invalid-input", "ok": False}
    assert stderr == "discussion-task: invalid input\n"


def test_runtime_manifest_type_is_the_real_task_five_contract() -> None:
    fields = set(AssemblyManifest.__dataclass_fields__)
    assert fields == {
        "repository_root",
        "slug",
        "task_tree_sha256",
        "validator_tree_sha256",
        "runner_tree_sha256",
        "harness_tree_sha256",
        "readme_bytes",
        "provenance_bytes",
        "schema",
        "cluster_validator_tree_sha256",
        "cluster_runner_tree_sha256",
    }


def test_operational_assumption_failure_reply_is_not_a_contributor_blocker(tmp_path, capsys):
    from automation.tests.test_agent_results import assumptions_payload
    github = FakeGitHubClient()
    dispatch = tmp_path / "dispatch.json"
    write_dispatch(dispatch, "DC_start")
    report = tmp_path / "assumptions-result.json"
    write_json(report, assumptions_payload(status="FAILED", confirmation_markdown="",
        evidence_markdown="Supplied runtime lacks mandatory numerical gates.",
        handoff_markdown="Supply the released compatible runtime; keep the contract unchanged."))
    payload, _ = invoke(capsys, ["post-failure", "--dispatch", str(dispatch),
        "--agent-result", str(report), "--failed-step", "assumptions-result.json"], runtime(github))
    assert payload["posted"]
    body = github.upserts[-1]["body"]
    assert "no contributor decision is requested" in body
    assert "mandatory numerical gates" in body
    assert "keep the contract unchanged" in body
    assert "Structured Agent report error" not in body


def test_failed_assumption_never_commits_state_or_confirmation(tmp_path, capsys):
    from automation.tests.test_agent_results import assumptions_payload
    github = FakeGitHubClient()
    current_runtime = runtime(github)
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    before = paths["state"].read_bytes() if paths["state"].exists() else None
    report = tmp_path / "failed.json"
    write_json(report, assumptions_payload(status="FAILED", confirmation_markdown=""))
    payload, _ = invoke(capsys, apply_assumptions_args(paths, report), current_runtime, expected_code=5)
    assert payload["error"] == "operation-failed"
    assert (paths["state"].read_bytes() if paths["state"].exists() else None) == before
    assert not paths["confirmation"].exists()
    assert not paths["assumptions_binding"].exists()
