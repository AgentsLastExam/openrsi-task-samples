from __future__ import annotations

import base64
import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import automation.discussion_task.publish as publish_module
from automation.discussion_task.generated_tree import (
    AssemblyManifest,
    assemble_repository,
)
from automation.discussion_task.github_api import HTTPResponse
from automation.discussion_task.models import (
    Approval,
    Confirmation,
    FinalStatus,
    Phase,
    Publication,
    PublicRevision,
    Skills,
    Source,
    TaskState,
)
from automation.discussion_task.publication_state import publication_key
from automation.discussion_task.publish import Publisher, PublisherError
from automation.discussion_task.state_git import CommandResult

from .test_generated_tree import PROJECT_ROOT, make_output, make_public_project

TOKEN = "publication-token-never-log"
PRIVATE_TASK_TEXT = "complete private generated task content never log"


def state(*, repository_id: str | None = None, task_hash: str | None = None) -> TaskState:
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
        proposal=Approval("a" * 64, "Strong Accept", "DC_review"),
        skills=Skills("OpenRSI-Foundation/RSI-Skills", "b" * 40),
        public=PublicRevision("OpenRSI-Foundation/OpenRSI-Index", "e" * 40),
        phase=Phase.PUBLISHING,
        result=FinalStatus.PASS,
        processed_comment_ids=("DC_task", "DC_confirm"),
        confirmation=Confirmation(2, "c" * 64, "DC_confirm"),
        publication=Publication(
            "safe-task-d128" if repository_id else None,
            repository_id,
            "https://github.com/OpenRSI-Foundation/safe-task-d128" if repository_id else None,
            task_hash,
        ),
    )


def make_repository(
    tmp_path: Path,
) -> tuple[Path, TaskState, dict[str, Any], AssemblyManifest]:
    output = make_output(tmp_path)
    public_project = make_public_project(tmp_path / "public")
    repository = tmp_path / "assembled"
    current = state()
    assemble_repository(
        output,
        "safe-task",
        PROJECT_ROOT,
        repository,
        public_project_root=public_project,
        state=current,
        static_validation="PASS",
        compiler_validation="PASS",
        validation_attestation_sha256="d" * 64,
        initial_review_decision="PASS",
        rereview_decision=None,
        correction_count=0,
    )
    (repository / "safe-task/instruction.md").write_text(PRIVATE_TASK_TEXT)
    # Reassemble after the deliberate fixture content change so provenance is truthful.
    output_task = output / "safe-task/instruction.md"
    output_task.write_text(PRIVATE_TASK_TEXT)
    for path in sorted(repository.rglob("*"), reverse=True):
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            path.rmdir()
    repository.rmdir()
    manifest = assemble_repository(
        output,
        "safe-task",
        PROJECT_ROOT,
        repository,
        public_project_root=public_project,
        state=current,
        static_validation="PASS",
        compiler_validation="PASS",
        validation_attestation_sha256="d" * 64,
        initial_review_decision="PASS",
        rereview_decision=None,
        correction_count=0,
    )
    provenance = json.loads((repository / ".rsi/provenance.json").read_bytes())
    return repository, current, provenance, manifest


def response(value: object, status: int = 200) -> HTTPResponse:
    return HTTPResponse(status=status, body=json.dumps(value).encode())


def repo_payload(
    *, repository_id: int = 9001, size: int = 0, description: str | None = None
) -> dict[str, object]:
    return {
        "id": repository_id,
        "name": "safe-task-d128",
        "full_name": "OpenRSI-Foundation/safe-task-d128",
        "private": True,
        "visibility": "private",
        "owner": {"login": "OpenRSI-Foundation"},
        "html_url": "https://github.com/OpenRSI-Foundation/safe-task-d128",
        "clone_url": "https://github.com/OpenRSI-Foundation/safe-task-d128.git",
        "default_branch": "main",
        "size": size,
        "description": description,
    }


def provenance_payload(provenance: dict[str, Any]) -> dict[str, object]:
    body = json.dumps(provenance, sort_keys=True, indent=2).encode() + b"\n"
    return {
        "type": "file",
        "name": "provenance.json",
        "path": ".rsi/provenance.json",
        "encoding": "base64",
        "content": base64.b64encode(body).decode(),
        "sha": "d" * 40,
    }


def github_wrapped_provenance_payload(
    provenance: dict[str, Any],
) -> dict[str, object]:
    payload = provenance_payload(provenance)
    encoded = payload["content"]
    assert isinstance(encoded, str)
    payload["content"] = "\n".join(
        encoded[index : index + 60] for index in range(0, len(encoded), 60)
    ) + "\n"
    return payload


def empty_remote_evidence() -> list[HTTPResponse]:
    return [response({}, 404), response({}, 404), response([]), response([])]


class FakeHTTP:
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
                "json": json.loads(body) if body else None,
            }
        )
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        return self.responses.pop(0)


class FakeRunner:
    def __init__(self, events: list[str] | None = None, *, fail_push: bool = False) -> None:
        self.calls: list[tuple[tuple[str, ...], Path, dict[str, str]]] = []
        self.events = events if events is not None else []
        self.fail_push = fail_push

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        args = tuple(argv)
        environment = dict(env or {})
        self.calls.append((args, cwd, environment))
        if len(args) > 1 and args[1] == "push":
            self.events.append("push")
            if self.fail_push:
                return CommandResult(1, PRIVATE_TASK_TEXT, TOKEN + PRIVATE_TASK_TEXT)
        return CommandResult(0, "", "")


def test_reserve_checkpoint_only_creates_bound_empty_repository(
    tmp_path: Path,
) -> None:
    repository, current, _, manifest = make_repository(tmp_path)
    key = publication_key(current, "safe-task", manifest.task_tree_sha256)
    description = f"RSI Task Factory reservation {key}"
    http = FakeHTTP(
        [
            response({}, 404),
            response(repo_payload(description=description), 201),
        ]
    )
    runner = FakeRunner()

    reservation = Publisher(
        TOKEN,
        http=http,
        runner=runner,
        reserve_repository=lambda *_: None,
        api_url="https://api.github.test",
    ).reserve(repository, "safe-task", current, manifest=manifest)

    assert reservation.repository_id == "9001"
    assert reservation.publication_key == key
    assert not runner.calls
    assert http.requests[-1]["json"] == {
        "name": "safe-task-d128",
        "private": True,
        "auto_init": False,
        "description": description,
    }
    assert all("collaborators" not in request["url"] for request in http.requests)
    assert all("/teams/" not in request["url"] for request in http.requests)


def test_reserve_checkpoint_recovers_only_exact_deterministic_binding(
    tmp_path: Path,
) -> None:
    repository, current, _, manifest = make_repository(tmp_path)
    key = publication_key(current, "safe-task", manifest.task_tree_sha256)
    description = f"RSI Task Factory reservation {key}"
    http = FakeHTTP(
        [response(repo_payload(description=description)), *empty_remote_evidence()[1:]]
    )

    reservation = Publisher(
        TOKEN,
        http=http,
        runner=FakeRunner(),
        reserve_repository=lambda *_: None,
        api_url="https://api.github.test",
    ).reserve(repository, "safe-task", current, manifest=manifest)

    assert reservation.publication_key == key
    assert all(item["method"] == "GET" for item in http.requests)

    mismatch = FakeHTTP([response(repo_payload(description=description + "x"))])
    with pytest.raises(PublisherError, match="reservation did not match"):
        Publisher(
            TOKEN,
            http=mismatch,
            runner=FakeRunner(),
            reserve_repository=lambda *_: None,
            api_url="https://api.github.test",
        ).reserve(repository, "safe-task", current, manifest=manifest)


def test_reserve_checkpoint_recovers_githubs_409_for_a_bound_empty_repository(
    tmp_path: Path,
) -> None:
    repository, current, _, manifest = make_repository(tmp_path)
    key = publication_key(current, "safe-task", manifest.task_tree_sha256)
    description = f"RSI Task Factory reservation {key}"
    http = FakeHTTP(
        [response(repo_payload(description=description)), response({}, 409)]
    )

    reservation = Publisher(
        TOKEN,
        http=http,
        runner=FakeRunner(),
        reserve_repository=lambda *_: None,
        api_url="https://api.github.test",
    ).reserve(repository, "safe-task", current, manifest=manifest)

    assert reservation.repository_id == "9001"
    assert reservation.publication_key == key
    assert [request["url"] for request in http.requests] == [
        "https://api.github.test/repos/OpenRSI-Foundation/safe-task-d128",
        "https://api.github.test/repos/OpenRSI-Foundation/safe-task-d128/git/ref/heads/main",
    ]


def test_complete_resumes_matching_provenance_without_second_push(
    tmp_path: Path,
) -> None:
    repository, current, provenance, manifest = make_repository(tmp_path)
    key = publication_key(current, "safe-task", manifest.task_tree_sha256)
    description = f"RSI Task Factory reservation {key}"
    reserved = replace(
        current,
        publication=Publication(
            "safe-task-d128",
            "9001",
            "https://github.com/OpenRSI-Foundation/safe-task-d128",
            manifest.task_tree_sha256,
        ),
    )
    http = FakeHTTP(
        [
            response(repo_payload(size=12, description=description)),
            response(provenance_payload(provenance)),
            response({}, 204),
            response({}, 204),
        ]
    )
    runner = FakeRunner()

    result = Publisher(
        TOKEN,
        http=http,
        runner=runner,
        reserve_repository=lambda *_: None,
        api_url="https://api.github.test",
    ).complete(repository, "safe-task", reserved, manifest=manifest)

    assert result.pushed is False
    assert not runner.calls
    assert http.requests[-2]["url"].endswith("/collaborators/task-author")
    assert http.requests[-1]["url"].endswith(
        "/orgs/OpenRSI-Foundation/teams/all-crowdsourcing-write/repos/OpenRSI-Foundation/safe-task-d128"
    )
    assert http.requests[-1]["json"] == {"permission": "push"}


def test_complete_reports_missing_team_permission_without_failing(
    tmp_path: Path,
) -> None:
    repository, current, provenance, manifest = make_repository(tmp_path)
    key = publication_key(current, "safe-task", manifest.task_tree_sha256)
    description = f"RSI Task Factory reservation {key}"
    reserved = replace(
        current,
        publication=Publication(
            "safe-task-d128",
            "9001",
            "https://github.com/OpenRSI-Foundation/safe-task-d128",
            manifest.task_tree_sha256,
        ),
    )
    http = FakeHTTP(
        [
            response(repo_payload(size=12, description=description)),
            response(provenance_payload(provenance)),
            response({}, 204),
            response({"message": "Resource not accessible by integration"}, 403),
        ]
    )

    result = Publisher(
        TOKEN,
        http=http,
        runner=FakeRunner(),
        reserve_repository=lambda *_: None,
        api_url="https://api.github.test",
    ).complete(repository, "safe-task", reserved, manifest=manifest)

    assert result.pushed is False
    assert result.team_access is False
    assert http.requests[-1]["method"] == "PUT"
    assert http.requests[-1]["url"].endswith(
        "/orgs/OpenRSI-Foundation/teams/all-crowdsourcing-write/repos/OpenRSI-Foundation/safe-task-d128"
    )
    assert http.requests[-1]["json"] == {"permission": "push"}


@pytest.mark.parametrize("transient_push_failure", [False, True])
def test_complete_pushes_a_state_reserved_github_409_empty_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transient_push_failure: bool,
) -> None:
    repository, current, provenance, manifest = make_repository(tmp_path)
    key = publication_key(current, "safe-task", manifest.task_tree_sha256)
    description = f"RSI Task Factory reservation {key}"
    reserved = replace(
        current,
        publication=Publication(
            "safe-task-d128",
            "9001",
            "https://github.com/OpenRSI-Foundation/safe-task-d128",
            manifest.task_tree_sha256,
        ),
    )
    http = FakeHTTP(
        [
            response(repo_payload(description=description)),
            response({}, 404),
            response({}, 409),
            response(repo_payload(size=12, description=description)),
            response(provenance_payload(provenance)),
            response({}, 204),
            response({}, 204),
        ]
    )
    runner = FakeRunner()
    delays = []
    monkeypatch.setattr("time.sleep", delays.append)
    failed_push = None

    def run(argv, *, cwd, env=None):
        nonlocal failed_push
        if transient_push_failure and argv[1] == "push" and failed_push is None:
            failed_push = (tuple(argv), cwd, dict(env or {}))
            assert Path(env["GIT_ASKPASS"]).is_file()
            return CommandResult(128, "", "fatal: unable to access remote: HTTP 502")
        return runner(argv, cwd=cwd, env=env)

    result = Publisher(
        TOKEN,
        http=http,
        runner=run,
        reserve_repository=lambda *_: None,
        api_url="https://api.github.test",
    ).complete(repository, "safe-task", reserved, manifest=manifest)

    assert result.pushed is True
    pushes = [call for call in runner.calls if call[0][1] == "push"]
    assert len(pushes) == 1
    assert len([call for call in runner.calls if call[0][1] == "commit"]) == 1
    assert len(delays) == int(transient_push_failure)
    if transient_push_failure:
        assert failed_push == pushes[0]
        assert not Path(pushes[0][2]["GIT_ASKPASS"]).exists()
    assert not http.responses


def test_complete_push_failure_never_grants_collaborator(
    tmp_path: Path,
) -> None:
    repository, current, _, manifest = make_repository(tmp_path)
    key = publication_key(current, "safe-task", manifest.task_tree_sha256)
    description = f"RSI Task Factory reservation {key}"
    reserved = replace(
        current,
        publication=Publication(
            "safe-task-d128",
            "9001",
            "https://github.com/OpenRSI-Foundation/safe-task-d128",
            manifest.task_tree_sha256,
        ),
    )
    http = FakeHTTP(
        [
            response(repo_payload(description=description)),
            response({}, 404),
            response({}, 404),
            response([]),
            response([]),
        ]
    )

    with pytest.raises(PublisherError, match="publication Git command failed"):
        Publisher(
            TOKEN,
            http=http,
            runner=FakeRunner(fail_push=True),
            reserve_repository=lambda *_: None,
            api_url="https://api.github.test",
        ).complete(repository, "safe-task", reserved, manifest=manifest)

    assert all("collaborators" not in item["url"] for item in http.requests)
    assert all("/teams/" not in item["url"] for item in http.requests)


@pytest.mark.parametrize("remote_state", ["published", "advanced", "missing", "unavailable"])
@pytest.mark.parametrize("timeout", [False, True])
def test_complete_reconciles_lost_push_response_only_for_exact_remote_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote_state: str, timeout: bool,
) -> None:
    repository, current, provenance, manifest = make_repository(tmp_path)
    description = "RSI Task Factory reservation " + publication_key(
        current, "safe-task", manifest.task_tree_sha256,
    )
    reserved = replace(current, publication=Publication(
        "safe-task-d128", "9001", "https://github.com/OpenRSI-Foundation/safe-task-d128",
        manifest.task_tree_sha256,
    ))
    http = FakeHTTP([
        response(repo_payload(description=description)),
        response({}, 404), response({}, 409),
        response(repo_payload(size=12, description=description)),
        response(provenance_payload(provenance)), response({}, 204),
        response({}, 204),  # the all-crowdsourcing-write team grant that follows the author grant
    ])
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(remote)],
                   capture_output=True, check=True)
    monkeypatch.setattr("time.sleep", lambda _: None)
    calls = []
    head = None

    def run(argv, *, cwd, env=None):
        nonlocal head
        calls.append((tuple(argv), dict(env or {})))
        command = list(argv)
        if argv[1] == "push":
            assert "--force" not in argv
            if head is None and remote_state != "missing":
                command[3] = str(remote)
                subprocess.run(command, cwd=cwd, env=env, capture_output=True, check=True)
                head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, env=env, text=True).strip()
                if remote_state == "advanced":
                    newer = subprocess.check_output(
                        ["git", "-C", str(remote), "commit-tree", "main^{tree}",
                         "-p", head, "-m", "concurrent update"], env=env, text=True,
                    ).strip()
                    subprocess.run(["git", "-C", str(remote), "update-ref", "refs/heads/main", newer],
                                   env=env, capture_output=True, check=True)
            if timeout:
                raise subprocess.TimeoutExpired(argv, 300, output=TOKEN + PRIVATE_TASK_TEXT)
            return CommandResult(1, PRIVATE_TASK_TEXT, TOKEN)
        if argv[1] == "ls-remote":
            if remote_state == "unavailable":
                return CommandResult(128, "", "permission denied " + TOKEN)
            command[3] = str(remote)
        result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True)
        return CommandResult(result.returncode, result.stdout, result.stderr)

    publisher = Publisher(TOKEN, http=http, runner=run, reserve_repository=lambda *_: None,
                          api_url="https://api.github.test")
    if remote_state == "published":
        assert publisher.complete(repository, "safe-task", reserved, manifest=manifest).pushed
        assert http.requests[-2]["url"].endswith("/collaborators/task-author")
        assert http.requests[-1]["url"].endswith(
            "/orgs/OpenRSI-Foundation/teams/all-crowdsourcing-write/repos/OpenRSI-Foundation/safe-task-d128"
        )
        assert not http.responses
    else:
        with pytest.raises(PublisherError, match="publication Git command failed"):
            publisher.complete(repository, "safe-task", reserved, manifest=manifest)
        assert all("collaborators" not in request["url"] for request in http.requests)
    assert len([argv for argv, _ in calls if argv[1] == "commit"]) == 1
    for argv, env in calls:
        if argv[1] == "push":
            assert not Path(env["GIT_ASKPASS"]).exists()


@pytest.mark.parametrize("operation,timeout", [("push", 300), ("ls-remote", 30), ("commit", None)])
def test_publication_transfer_has_a_separate_bounded_timeout(monkeypatch, tmp_path, operation, timeout):
    def run(argv, **kwargs):
        assert kwargs["timeout"] == timeout
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(publish_module.subprocess, "run", run)
    assert publish_module._subprocess_runner(("git", operation), cwd=tmp_path).returncode == 0


def test_create_reserves_id_before_one_normal_main_push_then_adds_author_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unrelated_secret = "openai-secret-must-not-reach-git"
    monkeypatch.setenv("OPENAI_API_KEY", unrelated_secret)
    repository, current, provenance, manifest = make_repository(tmp_path)
    http = FakeHTTP(
        [
            response({}, 404),
            response(repo_payload(), 201),
            *empty_remote_evidence(),
            response(repo_payload(size=12)),
            response(provenance_payload(provenance)),
            response({"id": 42, "permissions": {"push": True}}, 201),
            response({}, 204),
        ]
    )
    events: list[str] = []
    reservations: list[tuple[str, str, str, str]] = []

    def reserve(name: str, repository_id: str, url: str, tree_hash: str) -> None:
        events.append("reserve")
        reservations.append((name, repository_id, url, tree_hash))

    runner = FakeRunner(events)
    result = Publisher(
        TOKEN,
        http=http,
        runner=runner,
        reserve_repository=reserve,
        api_url="https://api.github.test",
    ).publish(repository, "safe-task", current, manifest=manifest)

    assert result.name == "safe-task-d128"
    assert result.repository_id == "9001"
    assert result.url == "https://github.com/OpenRSI-Foundation/safe-task-d128"
    assert result.created is True
    assert result.pushed is True
    assert events == ["reserve", "push"]
    assert reservations == [
        (
            "safe-task-d128",
            "9001",
            "https://github.com/OpenRSI-Foundation/safe-task-d128",
            provenance["task_tree_sha256"],
        )
    ]

    assert [(item["method"], item["url"].removeprefix("https://api.github.test")) for item in http.requests] == [
        ("GET", "/repos/OpenRSI-Foundation/safe-task-d128"),
        ("POST", "/orgs/OpenRSI-Foundation/repos"),
        ("GET", "/repos/OpenRSI-Foundation/safe-task-d128/contents/.rsi/provenance.json?ref=main"),
        ("GET", "/repos/OpenRSI-Foundation/safe-task-d128/git/ref/heads/main"),
        ("GET", "/repos/OpenRSI-Foundation/safe-task-d128/git/matching-refs/heads/"),
        ("GET", "/repos/OpenRSI-Foundation/safe-task-d128/git/matching-refs/tags/"),
        ("GET", "/repos/OpenRSI-Foundation/safe-task-d128"),
        ("GET", "/repos/OpenRSI-Foundation/safe-task-d128/contents/.rsi/provenance.json?ref=main"),
        ("PUT", "/repos/OpenRSI-Foundation/safe-task-d128/collaborators/task-author"),
        ("PUT", "/orgs/OpenRSI-Foundation/teams/all-crowdsourcing-write/repos/OpenRSI-Foundation/safe-task-d128"),
    ]
    assert http.requests[-1]["json"] == {"permission": "push"}
    assert http.requests[1]["json"] == {
        "name": "safe-task-d128",
        "private": True,
        "auto_init": False,
    }
    assert http.requests[-1]["json"] == {"permission": "push"}
    assert all(
        item["headers"]["X-GitHub-Api-Version"] == "2026-03-10"
        for item in http.requests
    )

    commits = [call for call in runner.calls if len(call[0]) > 1 and call[0][1] == "commit"]
    pushes = [call for call in runner.calls if len(call[0]) > 1 and call[0][1] == "push"]
    assert len(commits) == len(pushes) == 1
    assert "HEAD:refs/heads/main" in pushes[0][0]
    assert not any("force" in argument or "delete" in argument for call in runner.calls for argument in call[0])
    assert all(call[1].is_absolute() and call[1] != repository for call in runner.calls)
    assert all(TOKEN not in " ".join(call[0]) for call in runner.calls)
    assert all(unrelated_secret not in repr(call[2]) for call in runner.calls)
    assert pushes[0][2]["RSI_PUBLISH_GIT_PASSWORD"] == TOKEN
    askpass = Path(pushes[0][2]["GIT_ASKPASS"])
    assert not askpass.exists()


def test_matching_remote_provenance_is_an_idempotent_retry_without_content_push(
    tmp_path: Path,
) -> None:
    repository, current, provenance, manifest = make_repository(tmp_path)
    current = state(repository_id="9001", task_hash=provenance["task_tree_sha256"])
    http = FakeHTTP(
        [
            response(repo_payload(size=12)),
            response(provenance_payload(provenance)),
            response({}, 204),
            response({}, 204),
        ]
    )
    runner = FakeRunner()
    reservations: list[object] = []

    result = Publisher(
        TOKEN,
        http=http,
        runner=runner,
        reserve_repository=lambda *value: reservations.append(value),
        api_url="https://api.github.test",
    ).publish(repository, "safe-task", current, manifest=manifest)

    assert result.created is False
    assert result.pushed is False
    assert not reservations
    assert not runner.calls
    assert http.requests[-1]["method"] == "PUT"
    assert http.requests[-1]["json"] == {"permission": "push"}


def test_matching_remote_provenance_accepts_githubs_wrapped_base64(
    tmp_path: Path,
) -> None:
    repository, _, provenance, manifest = make_repository(tmp_path)
    current = state(repository_id="9001", task_hash=provenance["task_tree_sha256"])
    http = FakeHTTP(
        [
            response(repo_payload(size=12)),
            response(github_wrapped_provenance_payload(provenance)),
            response({}, 204),
            response({}, 204),
        ]
    )

    result = Publisher(
        TOKEN,
        http=http,
        runner=FakeRunner(),
        reserve_repository=lambda *_: pytest.fail("already reserved"),
        api_url="https://api.github.test",
    ).publish(repository, "safe-task", current, manifest=manifest)

    assert result.pushed is False
    assert http.requests[-1]["method"] == "PUT"


def test_remote_provenance_rejects_non_github_base64_whitespace(
    tmp_path: Path,
) -> None:
    repository, _, provenance, manifest = make_repository(tmp_path)
    current = state(repository_id="9001", task_hash=provenance["task_tree_sha256"])
    payload = github_wrapped_provenance_payload(provenance)
    encoded = payload["content"]
    assert isinstance(encoded, str)
    payload["content"] = encoded.replace("\n", " \n", 1)
    http = FakeHTTP([response(repo_payload(size=12)), response(payload)])

    with pytest.raises(PublisherError, match="remote provenance response was invalid"):
        Publisher(
            TOKEN,
            http=http,
            runner=FakeRunner(),
            reserve_repository=lambda *_: pytest.fail("already reserved"),
            api_url="https://api.github.test",
        ).publish(repository, "safe-task", current, manifest=manifest)

    assert all(item["method"] != "PUT" for item in http.requests)


@pytest.mark.parametrize("remote_change", [{"proposal_sha256": "f" * 64}, {"source": {"discussion_node_id": "D_other", "discussion_number": 128, "discussion_url": "https://github.com/OpenRSI-Foundation/OpenRSI-Index/discussions/128"}}])
def test_nonempty_repository_with_mismatched_provenance_is_never_overwritten_or_deleted(
    tmp_path: Path, remote_change: dict[str, Any]
) -> None:
    repository, current, provenance, manifest = make_repository(tmp_path)
    remote = dict(provenance)
    remote.update(remote_change)
    http = FakeHTTP([response(repo_payload(size=12)), response(provenance_payload(remote))])
    runner = FakeRunner()

    with pytest.raises(PublisherError, match="existing repository is not owned by this task publication"):
        Publisher(
            TOKEN,
            http=http,
            runner=runner,
            reserve_repository=lambda *_: pytest.fail("must not reserve"),
            api_url="https://api.github.test",
        ).publish(repository, "safe-task", current, manifest=manifest)

    assert not runner.calls
    assert all(item["method"] not in {"DELETE", "PATCH"} for item in http.requests)
    assert not any("collaborators" in item["url"] for item in http.requests)
    assert not any("/teams/" in item["url"] for item in http.requests)


def test_nonempty_repository_without_provenance_is_never_overwritten(tmp_path: Path) -> None:
    repository, current, _, manifest = make_repository(tmp_path)
    http = FakeHTTP(
        [
            response(repo_payload(size=12)),
            response({}, 404),
            response({"ref": "refs/heads/main", "object": {"type": "commit", "sha": "e" * 40}}),
        ]
    )
    runner = FakeRunner()
    with pytest.raises(PublisherError, match="existing repository is not owned by this task publication"):
        Publisher(
            TOKEN,
            http=http,
            runner=runner,
            reserve_repository=lambda *_: pytest.fail("must not reserve"),
            api_url="https://api.github.test",
        ).publish(repository, "safe-task", current, manifest=manifest)
    assert not runner.calls


def test_empty_existing_repository_can_be_pushed_only_when_same_state_reserved_its_id(
    tmp_path: Path,
) -> None:
    repository, _, provenance, manifest = make_repository(tmp_path)
    responses = [
        response(repo_payload()),
        *empty_remote_evidence(),
    ]
    unreserved_http = FakeHTTP(list(responses))
    unreserved_runner = FakeRunner()
    with pytest.raises(PublisherError, match="not reserved by this State"):
        Publisher(
            TOKEN,
            http=unreserved_http,
            runner=unreserved_runner,
            reserve_repository=lambda *_: pytest.fail("must not reserve an unknown repository"),
            api_url="https://api.github.test",
        ).publish(repository, "safe-task", state(), manifest=manifest)
    assert not unreserved_runner.calls

    reserved_http = FakeHTTP(
        list(responses)
        + [
            response(repo_payload(size=12)),
            response(provenance_payload(provenance)),
            response({}, 204),
            response({}, 204),
        ]
    )
    reserved_runner = FakeRunner()
    current = state(repository_id="9001", task_hash=provenance["task_tree_sha256"])
    result = Publisher(
        TOKEN,
        http=reserved_http,
        runner=reserved_runner,
        reserve_repository=lambda *_: pytest.fail("already reserved"),
        api_url="https://api.github.test",
    ).publish(repository, "safe-task", current, manifest=manifest)
    assert result.pushed is True
    assert len([call for call in reserved_runner.calls if call[0][1] == "push"]) == 1


@pytest.mark.parametrize(
    "responses",
    [
        [response(repo_payload(size=12)), response({}, 404)],
        [
            response(repo_payload()),
            response({}, 404),
            response({}, 404),
            response([{"ref": "refs/heads/other", "object": {"type": "commit", "sha": "e" * 40}}]),
        ],
        [
            response(repo_payload()),
            response({}, 404),
            response({}, 404),
            response([]),
            response([{"ref": "refs/tags/v1", "object": {"type": "tag", "sha": "e" * 40}}]),
        ],
        [
            response(repo_payload()),
            response({}, 404),
            response({}, 404),
            response({"message": "unavailable"}, 500),
        ],
    ],
)
def test_existing_repository_requires_positive_zero_size_and_no_ref_evidence(
    tmp_path: Path, responses: list[HTTPResponse]
) -> None:
    repository, _, provenance, manifest = make_repository(tmp_path)
    current = state(repository_id="9001", task_hash=provenance["task_tree_sha256"])
    runner = FakeRunner()
    with pytest.raises(PublisherError):
        Publisher(
            TOKEN,
            http=FakeHTTP(responses),
            runner=runner,
            reserve_repository=lambda *_: pytest.fail("already reserved"),
            api_url="https://api.github.test",
        ).publish(repository, "safe-task", current, manifest=manifest)
    assert not runner.calls


def test_create_race_accepts_only_the_winner_with_matching_provenance(tmp_path: Path) -> None:
    repository, current, provenance, manifest = make_repository(tmp_path)
    reservations: list[tuple[object, ...]] = []
    http = FakeHTTP(
        [
            response({}, 404),
            response({"message": PRIVATE_TASK_TEXT}, 422),
            response(repo_payload(size=12)),
            response(provenance_payload(provenance)),
            response({}, 204),
            response({}, 204),
        ]
    )
    runner = FakeRunner()
    result = Publisher(
        TOKEN,
        http=http,
        runner=runner,
        reserve_repository=lambda *value: reservations.append(value),
        api_url="https://api.github.test",
    ).publish(repository, "safe-task", current, manifest=manifest)
    assert result.created is False
    assert result.pushed is False
    assert reservations == [
        (
            "safe-task-d128",
            "9001",
            "https://github.com/OpenRSI-Foundation/safe-task-d128",
            provenance["task_tree_sha256"],
        )
    ]
    assert [item["method"] for item in http.requests[:3]] == ["GET", "POST", "GET"]


@pytest.mark.parametrize(
    "changed",
    [
        {"full_name": "attacker/safe-task-d128"},
        {"id": 0},
        {"private": False, "visibility": "public"},
        {"default_branch": "master"},
        {"owner": {"login": "attacker"}},
        {"html_url": "https://attacker.invalid/repo"},
    ],
)
def test_repository_response_identity_visibility_id_and_default_branch_are_validated(
    tmp_path: Path, changed: dict[str, object]
) -> None:
    repository, current, _, manifest = make_repository(tmp_path)
    payload = repo_payload()
    payload.update(changed)
    http = FakeHTTP([response(payload)])
    with pytest.raises(PublisherError, match="repository metadata was invalid"):
        Publisher(
            TOKEN,
            http=http,
            runner=FakeRunner(),
            reserve_repository=lambda *_: None,
            api_url="https://api.github.test",
        ).publish(repository, "safe-task", current, manifest=manifest)


@pytest.mark.parametrize(
    "mutation",
    [
        "readme-replace",
        "validator-replace",
        "validator-add-private",
        "validator-remove",
        "runner-replace",
        "cluster-validator-replace",
        "cluster-runner-remove",
        "harness-replace",
        "harness-add-old-log",
        "rsi-add",
        "provenance-replace",
    ],
)
def test_publisher_binds_every_permitted_support_path_to_the_assembly_manifest(
    tmp_path: Path, mutation: str
) -> None:
    repository, current, _, manifest = make_repository(tmp_path)
    validator = repository / ".agents/skills/harbor-task-validator"
    if mutation == "readme-replace":
        (repository / "README.md").write_text(PRIVATE_TASK_TEXT)
    elif mutation == "validator-replace":
        (validator / "SKILL.md").write_text(PRIVATE_TASK_TEXT)
    elif mutation == "validator-add-private":
        private_generator = validator / "scripts/validate_task.py"
        private_generator.parent.mkdir(exist_ok=True)
        private_generator.write_text(PRIVATE_TASK_TEXT)
    elif mutation == "validator-remove":
        (validator / "references/execution-validation.md").unlink()
    elif mutation == "runner-replace":
        (
            repository / ".agents/skills/rsi-task-runner/references/run-workflow.md"
        ).write_text(PRIVATE_TASK_TEXT)
    elif mutation == "cluster-validator-replace":
        (
            repository / ".agents/skills/cluster-harbor-task-validator/SKILL.md"
        ).write_text(PRIVATE_TASK_TEXT)
    elif mutation == "cluster-runner-remove":
        (
            repository
            / ".agents/skills/cluster-rsi-task-runner/references/run-workflow.md"
        ).unlink()
    elif mutation == "harness-replace":
        (repository / "RSI-Harness/pyproject.toml").write_text(PRIVATE_TASK_TEXT)
    elif mutation == "harness-add-old-log":
        old_log = repository / "RSI-Harness/logs/runs/old/final_result.json"
        old_log.parent.mkdir()
        old_log.write_text("{}\n")
    elif mutation == "rsi-add":
        (repository / ".rsi/private-state.json").write_text(PRIVATE_TASK_TEXT)
    else:
        (repository / ".rsi/provenance.json").write_text("{}\n")

    http = FakeHTTP([])
    with pytest.raises(PublisherError):
        Publisher(
            TOKEN,
            http=http,
            runner=FakeRunner(),
            reserve_repository=lambda *_: None,
            api_url="https://api.github.test",
        ).publish(repository, "safe-task", current, manifest=manifest)
    assert not http.requests


def test_publisher_rejects_a_malformed_manifest_with_a_fixed_error(
    tmp_path: Path,
) -> None:
    repository, current, _, manifest = make_repository(tmp_path)
    malformed = replace(manifest, task_tree_sha256=object())  # type: ignore[arg-type]

    with pytest.raises(PublisherError, match="trusted assembly manifest was invalid"):
        Publisher(
            TOKEN,
            http=FakeHTTP([]),
            runner=FakeRunner(),
            reserve_repository=lambda *_: None,
            api_url="https://api.github.test",
        ).publish(repository, "safe-task", current, manifest=malformed)


def test_publisher_revalidates_trusted_support_immediately_before_staging(
    tmp_path: Path,
) -> None:
    repository, current, _, manifest = make_repository(tmp_path)
    http = FakeHTTP(
        [response({}, 404), response(repo_payload(), 201), *empty_remote_evidence()]
    )
    runner = FakeRunner()

    def reserve_then_mutate(*_: object) -> None:
        (repository / ".agents/skills/harbor-task-validator/SKILL.md").write_text(
            PRIVATE_TASK_TEXT
        )

    with pytest.raises(PublisherError):
        Publisher(
            TOKEN,
            http=http,
            runner=runner,
            reserve_repository=reserve_then_mutate,
            api_url="https://api.github.test",
        ).publish(repository, "safe-task", current, manifest=manifest)
    assert not runner.calls


def test_transport_runner_and_reservation_exceptions_are_fixed_and_redacted(tmp_path: Path) -> None:
    repository, current, _, manifest = make_repository(tmp_path)

    class RaisingHTTP:
        def request(self, **_: object) -> HTTPResponse:
            raise RuntimeError(TOKEN + PRIVATE_TASK_TEXT)

    with pytest.raises(PublisherError) as http_error:
        Publisher(
            TOKEN,
            http=RaisingHTTP(),
            runner=FakeRunner(),
            reserve_repository=lambda *_: None,
        ).publish(repository, "safe-task", current, manifest=manifest)
    assert TOKEN not in repr(http_error.value) + str(http_error.value)
    assert PRIVATE_TASK_TEXT not in repr(http_error.value) + str(http_error.value)
    assert http_error.value.__cause__ is None

    reserve_http = FakeHTTP(
        [response({}, 404), response(repo_payload(), 201), *empty_remote_evidence()]
    )

    def explode(*_: object) -> None:
        raise RuntimeError(TOKEN + PRIVATE_TASK_TEXT)

    with pytest.raises(PublisherError, match="State repository reservation failed") as reserve_error:
        Publisher(
            TOKEN,
            http=reserve_http,
            runner=FakeRunner(),
            reserve_repository=explode,
            api_url="https://api.github.test",
        ).publish(repository, "safe-task", current, manifest=manifest)
    assert TOKEN not in repr(reserve_error.value) + str(reserve_error.value)
    assert PRIVATE_TASK_TEXT not in repr(reserve_error.value) + str(reserve_error.value)
    assert reserve_error.value.__cause__ is None

    runner_http = FakeHTTP(
        [response({}, 404), response(repo_payload(), 201), *empty_remote_evidence()]
    )
    with pytest.raises(PublisherError, match="publication Git command failed") as runner_error:
        Publisher(
            TOKEN,
            http=runner_http,
            runner=FakeRunner(fail_push=True),
            reserve_repository=lambda *_: None,
            api_url="https://api.github.test",
        ).publish(repository, "safe-task", current, manifest=manifest)
    assert TOKEN not in repr(runner_error.value) + str(runner_error.value)
    assert PRIVATE_TASK_TEXT not in repr(runner_error.value) + str(runner_error.value)
    assert runner_error.value.__cause__ is None


def test_staged_copy_is_fully_revalidated_before_any_git_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, current, _, manifest = make_repository(tmp_path)
    http = FakeHTTP(
        [response({}, 404), response(repo_payload(), 201), *empty_remote_evidence()]
    )
    runner = FakeRunner()
    real_copytree = publish_module.shutil.copytree

    def inject_unvalidated_file(*args: object, **options: object) -> Path:
        copied = real_copytree(*args, **options)
        if Path(args[0]) == repository:
            (copied / "outside-private.txt").write_text(PRIVATE_TASK_TEXT)
        return copied

    monkeypatch.setattr(publish_module.shutil, "copytree", inject_unvalidated_file)
    with pytest.raises(PublisherError, match="assembled repository layout was invalid"):
        Publisher(
            TOKEN,
            http=http,
            runner=runner,
            reserve_repository=lambda *_: None,
            api_url="https://api.github.test",
        ).publish(repository, "safe-task", current, manifest=manifest)
    assert not runner.calls
