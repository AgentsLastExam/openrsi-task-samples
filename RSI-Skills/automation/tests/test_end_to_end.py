from __future__ import annotations

import base64
import copy
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from automation.discussion_task.source import SOURCE
from automation.discussion_task.cli import Runtime
from automation.discussion_task.github_api import (
    API_VERSION,
    GitHubClient,
    HTTPResponse,
    task_reply_marker,
)
from automation.discussion_task.models import (
    DiscussionComment,
    FinalStatus,
    Phase,
    TaskState,
)
from automation.discussion_task.publish import Publisher
from automation.discussion_task.publication_state import publication_key
from automation.discussion_task.state_git import CommandResult, StateRepository

from .test_cli import (
    FIXTURES,
    PUBLISH_TOKEN,
    PUBLIC_COMMIT,
    ROOT,
    TOKEN,
    apply_assumptions_args,
    command_paths,
    comments_from_fixture,
    contributor_assumption_blocker,
    invoke,
    load_fixture,
    make_task_output,
    prepare_args,
    sha256_file,
    validation_attestation_args,
    write_dispatch,
    write_json,
)

STATE_TOKEN = "state-token-never-print"
OPENAI_TOKEN = "openai-token-never-print"
PRIVATE_KEY = "private-key-never-print"

STATE_ASKPASS = (
    b"#!/bin/sh\n"
    b'case "$1" in\n'
    b"  *Username*) printf '%s\\n' \"$RSI_STATE_GIT_USERNAME\" ;;\n"
    b"  *) printf '%s\\n' \"$RSI_STATE_GIT_PASSWORD\" ;;\n"
    b"esac\n"
)
PUBLISH_ASKPASS = (
    b"#!/bin/sh\n"
    b'case "$1" in\n'
    b"  *Username*) printf '%s\\n' \"$RSI_PUBLISH_GIT_USERNAME\" ;;\n"
    b"  *) printf '%s\\n' \"$RSI_PUBLISH_GIT_PASSWORD\" ;;\n"
    b"esac\n"
)


def load_public_proposal_automation() -> tuple[object, object]:
    public_root = next(
        (
            candidate
            for parent in ROOT.parents
            for candidate in (
                Path(os.environ.get("RSI_PUBLIC_CHECKOUT", "/nonexistent")),
                parent / "OpenRSI-Index" / ".worktrees" / ROOT.name,
                parent / "OpenRSI-Index",
            )
            if (candidate / "checks/proposal_review_marker.py").is_file()
            and (candidate / "checks/proposal_pass_dispatch.py").is_file()
        ),
        None,
    )
    if public_root is None:
        pytest.skip("cross-repository E2E requires an adjacent Public checkout")
    checks = public_root / "checks"
    marker_path = checks / "proposal_review_marker.py"
    dispatch_path = checks / "proposal_pass_dispatch.py"
    previous_marker = sys.modules.get("proposal_review_marker")
    try:
        marker_spec = importlib.util.spec_from_file_location(
            "proposal_review_marker", marker_path
        )
        assert marker_spec is not None and marker_spec.loader is not None
        marker = importlib.util.module_from_spec(marker_spec)
        sys.modules["proposal_review_marker"] = marker
        marker_spec.loader.exec_module(marker)

        dispatch_spec = importlib.util.spec_from_file_location(
            "task5_public_proposal_pass_dispatch", dispatch_path
        )
        assert dispatch_spec is not None and dispatch_spec.loader is not None
        dispatch = importlib.util.module_from_spec(dispatch_spec)
        sys.path.insert(0, str(checks))
        try:
            dispatch_spec.loader.exec_module(dispatch)
        finally:
            sys.path.remove(str(checks))
    finally:
        if previous_marker is None:
            sys.modules.pop("proposal_review_marker", None)
        else:
            sys.modules["proposal_review_marker"] = previous_marker
    return marker, dispatch


def public_pass_inputs(
    github_http: "DiscussionHTTP",
) -> tuple[dict[str, object], list[dict[str, object]], str, str]:
    marker_module, _ = load_public_proposal_automation()
    discussion = github_http.discussion
    proposal_sha256 = marker_module.canonical_proposal_hash(
        discussion["title"], discussion["body"]
    )
    marker = marker_module.render_review_marker(
        "Pass", proposal_sha256, discussion["node_id"]
    )
    marker_body = (
        "<!-- rubric-review-bot -->\n"
        "<!-- rubric-review-status:completed -->\n"
        + marker
    )
    event: dict[str, object] = {
        "action": "created",
        "repository": {"full_name": discussion["repository"]},
        "discussion": {
            "number": discussion["number"],
            "node_id": discussion["node_id"],
            "updated_at": "2026-08-30T09:59:00Z",
            "title": discussion["title"],
            "body": discussion["body"],
            "category": {"name": discussion["category_name"]},
            "user": {
                "id": discussion["author_id"],
                "login": discussion["author_login"],
            },
        },
        "sender": {
            "id": discussion["author_id"],
            "login": discussion["author_login"],
        },
        "installation": {"id": 777},
    }
    live: list[dict[str, object]] = [
        {
            "data": {
                "viewer": {"login": github_http.viewer},
                "repository": {
                    "nameWithOwner": discussion["repository"],
                    "discussion": {
                        "id": discussion["node_id"],
                        "number": discussion["number"],
                        "lastEditedAt": None,
                        "title": discussion["title"],
                        "body": discussion["body"],
                        "category": {"name": discussion["category_name"]},
                        "comments": {
                            "nodes": [
                                {
                                    "id": "DC_pass",
                                    "body": marker_body,
                                    "author": {"login": github_http.viewer},
                                    "viewerDidAuthor": True,
                                    "createdAt": "2026-08-30T10:00:00Z",
                                    "updatedAt": "2026-08-30T10:01:00Z",
                                }
                            ],
                            "pageInfo": {
                                "hasNextPage": False,
                                "endCursor": None,
                            },
                        },
                    },
                },
            }
        }
    ]
    return event, live, marker_body, proposal_sha256


def assert_askpass_contract(
    askpass: Path,
    environment: Mapping[str, str],
    *,
    expected_bytes: bytes,
    token: str,
    username_variable: str,
    password_variable: str,
    forbidden_secrets: Sequence[str],
) -> None:
    metadata = askpass.lstat()
    assert stat.S_ISREG(metadata.st_mode)
    assert stat.S_IMODE(metadata.st_mode) == 0o700
    assert metadata.st_uid == os.geteuid()
    assert metadata.st_gid == os.getegid()
    assert environment["GIT_ASKPASS"] == str(askpass)
    assert environment[username_variable] == "x-access-token"
    assert environment[password_variable] == token
    assert [name for name, value in environment.items() if value == token] == [
        password_variable
    ]
    script = askpass.read_bytes()
    assert script.startswith(b"#!/bin/sh\n")
    assert script == expected_bytes
    assert all(secret.encode() not in script for secret in forbidden_secrets)


def http_response(value: object, status: int = 200) -> HTTPResponse:
    return HTTPResponse(status, json.dumps(value).encode())


class DiscussionHTTP:
    """Stateful HTTP boundary used by the real GitHub client."""

    def __init__(self) -> None:
        fixture = load_fixture("accepted-discussion.json")
        self.discussion = dict(fixture["discussion"])
        if SOURCE.name == "OpenRSI-X":
            self.discussion.update(repository=SOURCE.repository, repository_name=SOURCE.name,
                                   category_name=SOURCE.category,
                                   url=f"https://github.com/{SOURCE.repository}/discussions/128")
            self.discussion["body"] = json.loads((FIXTURES / "science-discussion-34.json").read_text())["body"]
        self.viewer = fixture["viewer_login"]
        self.source_comments = comments_from_fixture()[:2]
        self.owners: list[dict[str, object]] = []
        self.bot_comments: list[DiscussionComment] = []
        self.requests: list[dict[str, Any]] = []
        self.mutations = 0

    def set_source_comments(self, comments: Sequence[DiscussionComment]) -> None:
        self.source_comments = list(comments)

    @property
    def comments(self) -> list[DiscussionComment]:
        return [*self.source_comments, *self.bot_comments]

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> HTTPResponse:
        request = None if body is None else json.loads(body)
        self.requests.append(
            {"method": method, "url": url, "headers": dict(headers), "json": request}
        )
        if method == "GET" and url.endswith("/user"):
            return http_response({"login": self.viewer})
        if method == "GET" and "/orgs/OpenRSI-Foundation/members?role=admin" in url:
            return http_response(self.owners)
        assert method == "POST" and url.endswith("/graphql")
        query = request["query"]
        variables = request["variables"]
        if "DiscussionTaskSource" in query:
            item = self.discussion
            return http_response(
                {
                    "data": {
                        "repository": {
                            "id": item["repository_id"],
                            "name": item["repository_name"],
                            "nameWithOwner": item["repository"],
                            "discussion": {
                                "id": item["node_id"],
                                "number": item["number"],
                                "title": item["title"],
                                "body": item["body"],
                                "url": item["url"],
                                "author": {
                                    "login": item["author_login"],
                                    "databaseId": item["author_id"],
                                },
                                "category": {
                                    "id": item["category_id"],
                                    "name": item["category_name"],
                                },
                            },
                        }
                    }
                }
            )
        if "DiscussionTaskComments" in query:
            nodes = [self._comment_node(comment) for comment in self.comments]
            return http_response(
                {
                    "data": {
                        "node": {
                            "id": self.discussion["node_id"],
                            "comments": {
                                "nodes": nodes,
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                            },
                        }
                    }
                }
            )
        if "AddDiscussionTaskReply" in query:
            self.mutations += 1
            node_id = f"DC_public_{self.mutations}"
            self.bot_comments.append(
                DiscussionComment(
                    node_id=node_id,
                    body=variables["body"],
                    author_login=self.viewer,
                    author_id=100,
                    created_at=f"2026-08-25T00:1{self.mutations}:00Z",
                    updated_at=f"2026-08-25T00:1{self.mutations}:00Z",
                )
            )
            return http_response(
                {"data": {"addDiscussionComment": {"comment": {"id": node_id}}}}
            )
        if "UpdateDiscussionTaskReply" in query:
            self.mutations += 1
            target = next(
                comment
                for comment in self.bot_comments
                if comment.node_id == variables["commentId"]
            )
            self.bot_comments[self.bot_comments.index(target)] = DiscussionComment(
                node_id=target.node_id,
                body=variables["body"],
                author_login=target.author_login,
                author_id=target.author_id,
                created_at=target.created_at,
                updated_at=f"2026-08-25T00:2{self.mutations}:00Z",
            )
            return http_response(
                {
                    "data": {
                        "updateDiscussionComment": {"comment": {"id": target.node_id}}
                    }
                }
            )
        raise AssertionError("unexpected GraphQL operation")

    @staticmethod
    def _comment_node(comment: DiscussionComment) -> dict[str, object]:
        return {
            "id": comment.node_id,
            "body": comment.body,
            "author": {
                "login": comment.author_login,
                "databaseId": comment.author_id,
            },
            "createdAt": comment.created_at,
            "updatedAt": comment.updated_at,
            "replyTo": (
                None
                if comment.reply_to_node_id is None
                else {"id": comment.reply_to_node_id}
            ),
            "viewerCanDelete": comment.viewer_can_delete,
            "replies": {
                "nodes": [],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            },
        }


class ScriptedStateRunner:
    def __init__(self, root: Path, events: list[str] | None = None) -> None:
        self.root = root.resolve()
        self.events = events
        self.calls: list[tuple[tuple[str, ...], Path, dict[str, str]]] = []
        self.head = "a" * 40
        self.remote_head: str | None = None
        self.pushes = 0
        self._expected = [
            ("git", "remote", "get-url", "--all", "origin"),
            ("git", "remote", "get-url", "--push", "--all", "origin"),
            (
                "git",
                "config",
                "--local",
                "--get-all",
                "http.https://github.com/.extraheader",
            ),
            ("git", "remote", "get-url", "--all", "origin"),
            ("git", "remote", "get-url", "--push", "--all", "origin"),
            (
                "git",
                "fetch",
                "--no-tags",
                "origin",
                "+refs/heads/main:refs/remotes/origin/main",
            ),
            ("git", "remote", "get-url", "--all", "origin"),
            ("git", "remote", "get-url", "--push", "--all", "origin"),
            (
                "git",
                "ls-remote",
                "--exit-code",
                "--heads",
                "origin",
                f"refs/heads/{SOURCE.state_branch(128)}",
            ),
            (
                "git",
                "checkout",
                "-B",
                SOURCE.state_branch(128),
                "refs/remotes/origin/main",
            ),
            ("git", "rev-parse", "HEAD"),
            ("git", "status", "--porcelain=v1", "--untracked-files=all"),
            ("git", "add", "--all"),
            ("git", "commit", "--message", "chore: update Discussion 128 state"),
            ("git", "rev-parse", "HEAD"),
            ("git", "remote", "get-url", "--all", "origin"),
            ("git", "remote", "get-url", "--push", "--all", "origin"),
            (
                "git",
                "ls-remote",
                "--exit-code",
                "--heads",
                "origin",
                f"refs/heads/{SOURCE.state_branch(128)}",
            ),
            ("git", "remote", "get-url", "--all", "origin"),
            ("git", "remote", "get-url", "--push", "--all", "origin"),
            (
                "git",
                "push",
                "--porcelain",
                "https://github.com/OpenRSI-Foundation/RSI-Task-State.git",
                f"HEAD:refs/heads/{SOURCE.state_branch(128)}",
            ),
            ("git", "add", "--all"),
            ("git", "commit", "--message", "chore: update Discussion 128 state"),
            ("git", "rev-parse", "HEAD"),
            ("git", "remote", "get-url", "--all", "origin"),
            ("git", "remote", "get-url", "--push", "--all", "origin"),
            (
                "git",
                "ls-remote",
                "--exit-code",
                "--heads",
                "origin",
                f"refs/heads/{SOURCE.state_branch(128)}",
            ),
            ("git", "remote", "get-url", "--all", "origin"),
            ("git", "remote", "get-url", "--push", "--all", "origin"),
            (
                "git",
                "push",
                "--porcelain",
                "https://github.com/OpenRSI-Foundation/RSI-Task-State.git",
                f"HEAD:refs/heads/{SOURCE.state_branch(128)}",
            ),
            ("git", "add", "--all"),
            ("git", "commit", "--message", "chore: update Discussion 128 state"),
            ("git", "rev-parse", "HEAD"),
            ("git", "remote", "get-url", "--all", "origin"),
            ("git", "remote", "get-url", "--push", "--all", "origin"),
            (
                "git",
                "ls-remote",
                "--exit-code",
                "--heads",
                "origin",
                f"refs/heads/{SOURCE.state_branch(128)}",
            ),
            ("git", "remote", "get-url", "--all", "origin"),
            ("git", "remote", "get-url", "--push", "--all", "origin"),
            (
                "git",
                "push",
                "--porcelain",
                "https://github.com/OpenRSI-Foundation/RSI-Task-State.git",
                f"HEAD:refs/heads/{SOURCE.state_branch(128)}",
            ),
        ]

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        args = tuple(argv)
        environment = dict(env or {})
        assert cwd.resolve() == self.root
        assert len(self.calls) < len(self._expected), "unexpected State Git command"
        assert args == self._expected[len(self.calls)]
        assert STATE_TOKEN not in " ".join(args)
        if args[1] in {"fetch", "ls-remote", "push"}:
            if args[1] == "push":
                assert not any(
                    "force" in argument.casefold() or "delete" in argument.casefold()
                    for argument in args
                )
            assert environment["RSI_STATE_GIT_PASSWORD"] == STATE_TOKEN
            assert environment["RSI_STATE_GIT_USERNAME"] == "x-access-token"
            assert environment["GIT_TERMINAL_PROMPT"] == "0"
            askpass = Path(environment["GIT_ASKPASS"])
            assert_askpass_contract(
                askpass,
                environment,
                expected_bytes=STATE_ASKPASS,
                token=STATE_TOKEN,
                username_variable="RSI_STATE_GIT_USERNAME",
                password_variable="RSI_STATE_GIT_PASSWORD",
                forbidden_secrets=(
                    STATE_TOKEN,
                    PUBLISH_TOKEN,
                    TOKEN,
                    OPENAI_TOKEN,
                    PRIVATE_KEY,
                ),
            )
        else:
            assert not environment
        self.calls.append((args, cwd, environment))
        stdout = ""
        returncode = 0
        if args[1:] in {
            ("remote", "get-url", "--all", "origin"),
            ("remote", "get-url", "--push", "--all", "origin"),
        }:
            stdout = "https://github.com/OpenRSI-Foundation/RSI-Task-State.git\n"
        elif args[1:] == (
            "config",
            "--local",
            "--get-all",
            "http.https://github.com/.extraheader",
        ):
            returncode = 1
        elif args[1:4] == ("ls-remote", "--exit-code", "--heads"):
            if self.remote_head is None:
                returncode = 2
            else:
                stdout = f"{self.remote_head}\trefs/heads/{SOURCE.state_branch(128)}\n"
        elif args[1:3] == ("rev-parse", "HEAD"):
            stdout = self.head + "\n"
        elif args[1] == "commit":
            self.head = chr(ord(self.head[0]) + 1) * 40
        elif args[1] == "push":
            self.pushes += 1
            self.remote_head = self.head
            if self.events is not None:
                self.events.append(
                    ("agent", "reservation", "final")[self.pushes - 1]
                    + "-state-push"
                )
        assert STATE_TOKEN not in stdout
        return CommandResult(returncode, stdout, "")

    def assert_done(self) -> None:
        assert len(self.calls) == len(self._expected)


class ScriptedPublisherHTTP:
    def __init__(
        self,
        provenance: bytes,
        events: list[str],
        *,
        description: str | None = None,
        discussion_number: int = 128,
    ) -> None:
        repository = {
            "id": 9001,
            "name": f"{SOURCE.task_prefix}metric-task-d{discussion_number}",
            "full_name": f"OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}",
            "private": True,
            "visibility": "private",
            "owner": {"login": "OpenRSI-Foundation"},
            "html_url": f"https://github.com/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}",
            "clone_url": f"https://github.com/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}.git",
            "default_branch": "main",
            "size": 0,
            "description": description,
        }
        populated = dict(repository, size=12)
        remote_provenance = {
            "type": "file",
            "name": "provenance.json",
            "path": ".rsi/provenance.json",
            "encoding": "base64",
            "content": base64.b64encode(provenance).decode(),
            "sha": "d" * 40,
        }
        self.events = events
        self.requests: list[dict[str, Any]] = []
        self._script = [
            (
                "GET",
                f"/repos/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}",
                None,
                "repository-missing",
                http_response({}, 404),
            ),
            (
                "POST",
                "/orgs/OpenRSI-Foundation/repos",
                {
                    "name": f"{SOURCE.task_prefix}metric-task-d{discussion_number}",
                    "private": True,
                    "auto_init": False,
                    **({} if description is None else {"description": description}),
                },
                "private-create",
                http_response(repository, 201),
            ),
            (
                "GET",
                f"/repos/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}",
                None,
                "repository-reserved",
                http_response(repository),
            ),
            (
                "GET",
                f"/repos/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}/contents/.rsi/provenance.json?ref=main",
                None,
                "remote-provenance-missing",
                http_response({}, 404),
            ),
            (
                "GET",
                f"/repos/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}/git/ref/heads/main",
                None,
                "main-ref-missing",
                http_response({}, 404),
            ),
            (
                "GET",
                f"/repos/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}/git/matching-refs/heads/",
                None,
                "heads-empty",
                http_response([]),
            ),
            (
                "GET",
                f"/repos/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}/git/matching-refs/tags/",
                None,
                "tags-empty",
                http_response([]),
            ),
            (
                "GET",
                f"/repos/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}",
                None,
                "repository-verified",
                http_response(populated),
            ),
            (
                "GET",
                f"/repos/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}/contents/.rsi/provenance.json?ref=main",
                None,
                "remote-provenance-verified",
                http_response(remote_provenance),
            ),
            (
                "PUT",
                f"/repos/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}/collaborators/task-author",
                {"permission": "push"},
                "author-push",
                http_response({"id": 42}, 201),
            ),
            (
                "PUT",
                f"/orgs/OpenRSI-Foundation/teams/all-crowdsourcing-write/repos/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}",
                {"permission": "push"},
                "team-push",
                http_response({}, 204),
            ),
        ]

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> HTTPResponse:
        index = len(self.requests)
        assert index < len(self._script), "unexpected publisher HTTP request"
        expected_method, path, expected_json, event, response = self._script[index]
        actual_json = None if body is None else json.loads(body)
        assert method == expected_method
        assert url == "https://api.github.test" + path
        assert actual_json == expected_json
        expected_headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + PUBLISH_TOKEN,
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "rsi-discussion-task-publisher",
        }
        if expected_json is not None:
            expected_headers["Content-Type"] = "application/json"
        assert headers == expected_headers
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "json": actual_json,
            }
        )
        self.events.append(event)
        return response

    def assert_done(self) -> None:
        assert len(self.requests) == len(self._script)


class ScriptedPublisherRunner:
    def __init__(self, source: Path, events: list[str], *, discussion_number: int = 128) -> None:
        self.source = source.resolve()
        self.events = events
        self.calls: list[tuple[tuple[str, ...], Path, dict[str, str]]] = []
        self.staging: Path | None = None
        self._expected = [
            ("git", "init", "--initial-branch=main"),
            ("git", "add", "--all"),
            ("git", "commit", "--message", "chore: publish generated task"),
            (
                "git",
                "push",
                "--porcelain",
                f"https://github.com/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d{discussion_number}.git",
                "HEAD:refs/heads/main",
            ),
        ]

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        args = tuple(argv)
        environment = dict(env or {})
        index = len(self.calls)
        assert index < len(self._expected), "unexpected publisher Git command"
        assert args == self._expected[index]
        if self.staging is None:
            self.staging = cwd.resolve()
            assert self.staging.is_absolute()
            assert self.staging != self.source
        assert cwd.resolve() == self.staging
        assert PUBLISH_TOKEN not in " ".join(args)
        assert not any(
            "force" in argument.casefold() or "delete" in argument.casefold()
            for argument in args
        )
        base_keys = {
            "PATH",
            "LANG",
            "LC_ALL",
            "GIT_CONFIG_NOSYSTEM",
            "GIT_CONFIG_GLOBAL",
            "GIT_CONFIG_COUNT",
            "GIT_CONFIG_KEY_0",
            "GIT_CONFIG_VALUE_0",
            "GIT_CONFIG_KEY_1",
            "GIT_CONFIG_VALUE_1",
            "GIT_CONFIG_KEY_2",
            "GIT_CONFIG_VALUE_2",
            "GIT_AUTHOR_NAME",
            "GIT_AUTHOR_EMAIL",
            "GIT_COMMITTER_NAME",
            "GIT_COMMITTER_EMAIL",
        }
        if args[1] == "push":
            assert set(environment) == base_keys | {
                "GIT_TERMINAL_PROMPT",
                "GIT_ASKPASS",
                "RSI_PUBLISH_GIT_USERNAME",
                "RSI_PUBLISH_GIT_PASSWORD",
            }
            assert environment["RSI_PUBLISH_GIT_PASSWORD"] == PUBLISH_TOKEN
            assert environment["RSI_PUBLISH_GIT_USERNAME"] == "x-access-token"
            assert environment["GIT_TERMINAL_PROMPT"] == "0"
            askpass = Path(environment["GIT_ASKPASS"])
            assert_askpass_contract(
                askpass,
                environment,
                expected_bytes=PUBLISH_ASKPASS,
                token=PUBLISH_TOKEN,
                username_variable="RSI_PUBLISH_GIT_USERNAME",
                password_variable="RSI_PUBLISH_GIT_PASSWORD",
                forbidden_secrets=(
                    PUBLISH_TOKEN,
                    STATE_TOKEN,
                    TOKEN,
                    OPENAI_TOKEN,
                    PRIVATE_KEY,
                ),
            )
        else:
            assert set(environment) == base_keys
            assert PUBLISH_TOKEN not in repr(environment)
        self.calls.append((args, cwd, environment))
        self.events.append(f"git-{args[1]}")
        result = CommandResult(0, "", "")
        assert PUBLISH_TOKEN not in result.stdout
        assert PUBLISH_TOKEN not in result.stderr
        return result

    def assert_done(self) -> None:
        assert len(self.calls) == len(self._expected)


def discussion_runtime(
    http: DiscussionHTTP,
    *,
    publisher_factory=None,
) -> Runtime:
    return Runtime(
        environ={
            "RSI_DISCUSSION_APP_TOKEN": TOKEN,
            "RSI_DISCUSSION_BOT_LOGIN": http.viewer,
            "RSI_PUBLISH_TOKEN": PUBLISH_TOKEN,
            "OPENAI_API_KEY": OPENAI_TOKEN,
            "RSI_GITHUB_APP_PRIVATE_KEY": PRIVATE_KEY,
        },
        github_client_factory=lambda token: GitHubClient(
            token,
            viewer_login=http.viewer,
            http=http,
            api_url="https://api.github.test",
        ),
        publisher_factory=publisher_factory,
        private_project_root=ROOT,
    )


def post_reply_args(paths: dict[str, Path], kind: str) -> list[str]:
    result = [
        "post-reply",
        "--state",
        str(paths["state"]),
        "--comments",
        str(paths["comments"]),
        "--kind",
        kind,
    ]
    if kind in {"assumption-review", "blocked", "stale-proposal"}:
        result.extend(
            [
                "--reply-artifact",
                str(paths["public_reply"]),
                "--expected-reply-artifact-sha256",
                sha256_file(paths["public_reply"]),
            ]
        )
    return result


def tree_manifest(root: Path) -> dict[str, tuple[str, int, str | None]]:
    entries: dict[str, tuple[str, int, str | None]] = {}
    for path in [root, *sorted(root.rglob("*"))]:
        relative = "." if path == root else path.relative_to(root).as_posix()
        metadata = path.lstat()
        mode = stat.S_IMODE(metadata.st_mode)
        if stat.S_ISDIR(metadata.st_mode):
            value = ("directory", mode, None)
        elif stat.S_ISREG(metadata.st_mode):
            value = ("regular", mode, hashlib.sha256(path.read_bytes()).hexdigest())
        elif stat.S_ISLNK(metadata.st_mode):
            value = ("symlink", mode, os.readlink(path))
        else:
            raise AssertionError(f"unsupported public entry type: {relative}")
        entries[relative] = value
    return entries


def assert_publication_privacy(repository: Path) -> None:
    cluster_relatives = [
        Path(".agents/skills") / name
        for name in (
            "cluster-harbor-task-validator",
            "cluster-rsi-task-runner",
        )
    ]
    validator_relative = Path(".agents/skills/harbor-task-validator")
    runner_relative = Path(".agents/skills/rsi-task-runner")
    source_validator = ROOT / validator_relative
    source_runner = ROOT / runner_relative
    published_validator = repository / validator_relative
    published_runner = repository / runner_relative
    assert tree_manifest(published_validator) == tree_manifest(source_validator), (
        "published validator must be an exact source-tree copy"
    )
    assert tree_manifest(published_runner) == tree_manifest(source_runner), (
        "published runner must be an exact source-tree copy"
    )
    for relative in cluster_relatives:
        assert tree_manifest(repository / relative) == tree_manifest(ROOT / relative)
    assert (repository / "RSI-Harness/pyproject.toml").is_file()
    assert (repository / "RSI-Harness/src/rsi_harness/__init__.py").is_file()
    assert {path.name for path in (repository / "RSI-Harness/logs/runs").iterdir()} == {
        ".gitkeep"
    }
    assert not (repository / "RSI-Harness/.venv").exists()

    forbidden = (
        "private_proposal_sentinel",
        "proposal-agent",
        "harbor-task-agent",
        "harbor-task-refiner",
        "automation/prompts",
        "automation/schemas",
        "rsi-skills",
        "rsi-task-state",
    )
    for path in repository.rglob("*"):
        relative = path.relative_to(repository)
        if (
            any(
                relative == root or root in relative.parents
                for root in cluster_relatives
            )
            or relative == validator_relative
            or validator_relative in relative.parents
            or relative == runner_relative
            or runner_relative in relative.parents
            or relative == Path("RSI-Harness")
            or Path("RSI-Harness") in relative.parents
        ):
            continue
        folded_path = relative.as_posix().casefold()
        assert not any(identifier in folded_path for identifier in forbidden)
        metadata = path.lstat()
        if stat.S_ISLNK(metadata.st_mode):
            assert relative == Path(".claude/skills")
            assert os.readlink(path) == "../.agents/skills"
            continue
        if not stat.S_ISREG(metadata.st_mode):
            continue
        text = path.read_bytes().decode("utf-8")
        folded = text.casefold()
        assert not any(identifier in folded for identifier in forbidden)


def assert_publication_reply(reply: DiscussionComment, state: TaskState) -> None:
    repository_url = state.publication.repository_url
    assert repository_url is not None
    assert repository_url in reply.body
    assert reply.body.endswith(
        task_reply_marker(
            state.source.discussion_node_id,
            "publication",
            state.confirmation.version,
            triggering_comment_node_id=state.confirmation.confirmed_by_comment_id,
        )
    )


def run_split_publication_lifecycle(
    paths: dict[str, Path],
    github_http: DiscussionHTTP,
    capsys: pytest.CaptureFixture[str],
    *,
    checkpoint: Callable[[str], None] | None = None,
    events: list[str] | None = None,
) -> dict[str, object]:
    """Exercise the exact split publication command sequence from the worker."""

    current_runtime = discussion_runtime(github_http)
    make_task_output(paths["output"])
    generated, _ = invoke(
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
    assert generated["result"] == "PASS"

    controller = paths["private"] / "controller"
    controller.mkdir(exist_ok=True)
    binding = controller / "publication-binding.json"
    reservation = paths["private"] / "reservation.json"
    attestation_sha256 = sha256_file(paths["attestation"])
    task_sha256 = json.loads(paths["attestation"].read_text())["task_tree_sha256"]
    bound, _ = invoke(
        capsys,
        [
            "build-publication-binding",
            "--state",
            str(paths["state"]),
            "--comments",
            str(paths["comments"]),
            "--viewer-login",
            github_http.viewer,
            "--validation-attestation-sha256",
            attestation_sha256,
            "--task-tree-sha256",
            task_sha256,
            "--output",
            str(binding),
        ],
        current_runtime,
    )
    binding_sha256 = sha256_file(binding)
    assert bound["binding_sha256"] == binding_sha256
    if checkpoint is not None:
        checkpoint("agent")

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
            binding_sha256,
            "--expected-public-commit",
            PUBLIC_COMMIT,
            "--reservation-out",
            str(reservation),
        ],
        current_runtime,
    )
    assert inspected["action"] == "RESUME"
    assert inspected["binding_sha256"] == binding_sha256
    assert inspected["reservation_present"] is False

    preflight, _ = invoke(
        capsys,
        [
            "publication-preflight",
            "--state",
            str(paths["state"]),
            "--binding",
            str(binding),
            "--expected-binding-sha256",
            binding_sha256,
            "--expected-public-commit",
            PUBLIC_COMMIT,
            "--expected-validation-attestation-sha256",
            attestation_sha256,
            "--expected-task-tree-sha256",
            task_sha256,
        ],
        current_runtime,
    )
    assert preflight["status"] == "AUTHORIZED"
    assert preflight["authorized"] is True

    assembled, _ = invoke(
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
    assert assembled["assembled"] is True

    publication_events: list[str] = [] if events is None else events
    publication_description = "RSI Task Factory reservation " + publication_key(
        TaskState.from_dict(json.loads(paths["state"].read_text())),
        "metric-task",
        task_sha256,
    )
    publish_http = ScriptedPublisherHTTP(
        (paths["repository"] / ".rsi/provenance.json").read_bytes(),
        publication_events,
        description=publication_description,
        discussion_number=github_http.discussion["number"],
    )
    publish_runner = ScriptedPublisherRunner(
        paths["repository"], publication_events,
        discussion_number=github_http.discussion["number"],
    )

    def publisher_factory(token: str, reserve_repository):
        def observe_reservation(
            name: str, repository_id: str, url: str, tree_hash: str
        ) -> None:
            publication_events.append("state-reservation")
            reserve_repository(name, repository_id, url, tree_hash)

        return Publisher(
            token,
            reserve_repository=observe_reservation,
            http=publish_http,
            runner=publish_runner,
            api_url="https://api.github.test",
        )

    publish_runtime = discussion_runtime(
        github_http, publisher_factory=publisher_factory
    )
    reserved, _ = invoke(
        capsys,
        [
            "reserve-publication",
            "--state",
            str(paths["state"]),
            "--manifest",
            str(paths["manifest"]),
            "--reservation-out",
            str(reservation),
        ],
        publish_runtime,
    )
    reservation_sha256 = sha256_file(reservation)
    assert reserved["reservation_sha256"] == reservation_sha256
    applied, _ = invoke(
        capsys,
        [
            "apply-publication-reservation",
            "--state",
            str(paths["state"]),
            "--reservation",
            str(reservation),
            "--expected-reservation-sha256",
            reservation_sha256,
            "--slug",
            "metric-task",
        ],
        current_runtime,
    )
    assert applied["changed"] is True
    reserved_state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert reserved_state.phase is Phase.PUBLISHING
    assert reserved_state.publication.repository_id == "9001"
    if checkpoint is not None:
        checkpoint("reservation")

    completed, _ = invoke(
        capsys,
        [
            "complete-publication",
            "--state",
            str(paths["state"]),
            "--manifest",
            str(paths["manifest"]),
            "--reservation",
            str(reservation),
            "--expected-reservation-sha256",
            reservation_sha256,
        ],
        publish_runtime,
    )
    assert completed["pushed"] is True
    finalized, _ = invoke(
        capsys,
        [
            "finalize-publication",
            "--state",
            str(paths["state"]),
            "--reservation",
            str(reservation),
            "--expected-reservation-sha256",
            reservation_sha256,
            "--slug",
            "metric-task",
        ],
        current_runtime,
    )
    assert finalized["changed"] is True
    if checkpoint is not None:
        checkpoint("final")
    reply, _ = invoke(capsys, post_reply_args(paths, "publication"), current_runtime)
    assert reply["posted"] is True

    return {
        "binding": binding,
        "binding_sha256": binding_sha256,
        "reservation": reservation,
        "reservation_sha256": reservation_sha256,
        "events": publication_events,
        "publish_http": publish_http,
        "publish_runner": publish_runner,
        "publish_runtime": publish_runtime,
    }


def test_actual_public_pass_composes_through_private_publication(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github_http = DiscussionHTTP()
    event, _live, marker_body, _proposal_sha256 = public_pass_inputs(github_http)
    _, dispatch_module = load_public_proposal_automation()
    payload = dispatch_module.build_proposal_pass_payload(event, "DC_pass")
    assert payload == {
        "source_repository": SOURCE.repository,
        "discussion_number": 128,
        "discussion_node_id": "D_kw128",
        "triggering_comment_node_id": "DC_pass",
        "trigger_kind": "proposal_pass",
    }
    marker = DiscussionComment(
        node_id="DC_pass",
        body=marker_body,
        author_login=github_http.viewer,
        author_id=100,
        created_at="2026-08-25T00:00:00Z",
        updated_at="2026-08-25T00:01:00Z",
    )
    github_http.set_source_comments([marker])
    paths = command_paths(tmp_path)
    write_json(paths["dispatch"], payload)
    current_runtime = discussion_runtime(github_http)

    prepared, _ = invoke(capsys, prepare_args(paths), current_runtime)
    preparation = json.loads(paths["preparation"].read_text())
    assert prepared["mode"] == "ASSUME"
    assert preparation["confirm_comment_id"] == marker.node_id
    assert preparation["candidate_state"]["schema"] == 1

    applied, _ = invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    assert applied["phase"] == "CONFIRMED"
    assert applied["auto_bound"] is True
    assert TaskState.from_dict(
        json.loads(paths["state"].read_text())
    ).confirmation.confirmed_by_comment_id == marker.node_id
    assert all("/task" not in comment.body for comment in github_http.source_comments)

    accepted_args = post_reply_args(paths, "accepted")
    accepted, _ = invoke(capsys, accepted_args, current_runtime)
    replayed, _ = invoke(capsys, accepted_args, current_runtime)
    assert accepted["posted"] is True
    assert replayed["replayed"] is True
    assert github_http.mutations == 1
    assert len(github_http.bot_comments) == 1
    assert "ACCEPTED" in github_http.bot_comments[0].body
    assert "/task" not in github_http.bot_comments[0].body

    run_split_publication_lifecycle(paths, github_http, capsys)
    final_state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert final_state.phase is Phase.PUBLISHED
    assert len(github_http.bot_comments) == 2
    assert_publication_reply(github_http.bot_comments[-1], final_state)
    assert_publication_privacy(paths["repository"])

    duplicate, _ = invoke(capsys, prepare_args(paths), current_runtime)
    assert duplicate["mode"] == "NOOP"
    assert duplicate["state_changed"] is False


def test_actual_public_pass_blocker_posts_one_consolidated_request_without_accepted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github_http = DiscussionHTTP()
    event, _live, marker_body, _ = public_pass_inputs(github_http)
    _, dispatch_module = load_public_proposal_automation()
    payload = dispatch_module.build_proposal_pass_payload(event, "DC_pass")
    assert payload is not None
    marker = DiscussionComment(
        node_id="DC_pass",
        body=marker_body,
        author_login=github_http.viewer,
        author_id=100,
        created_at="2026-08-25T00:00:00Z",
        updated_at="2026-08-25T00:01:00Z",
    )
    github_http.set_source_comments([marker])
    paths = command_paths(tmp_path)
    write_json(paths["dispatch"], payload)
    current_runtime = discussion_runtime(github_http)
    invoke(capsys, prepare_args(paths), current_runtime)

    blocked_path = paths["private"] / "blocked-assumptions.json"
    blocked = load_fixture("assumptions-result.json")
    blocked.update(
        contributor_assumption_blocker(
            question="Which exact integer metric should be used?"
        )
    )
    write_json(blocked_path, blocked)
    applied, _ = invoke(
        capsys,
        apply_assumptions_args(paths, blocked_path),
        current_runtime,
    )
    assert applied["phase"] == "ASSUMPTIONS"
    assert applied["status"] == "BLOCKED"
    assert applied["auto_bound"] is False

    posted, _ = invoke(capsys, post_reply_args(paths, "blocked"), current_runtime)
    replayed, _ = invoke(capsys, post_reply_args(paths, "blocked"), current_runtime)
    assert posted["posted"] is True
    assert replayed["replayed"] is True
    assert github_http.mutations == 1
    assert len(github_http.bot_comments) == 1
    assert "one consolidated contributor response" in github_http.bot_comments[0].body
    assert "`/task <answer or correction>`" in github_http.bot_comments[0].body
    assert "ACCEPTED" not in github_http.bot_comments[0].body
    assert not any(paths["output"].rglob("*"))


def test_accepted_discussion_composes_through_private_publication(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github_http = DiscussionHTTP()
    paths = command_paths(tmp_path)
    current_runtime = discussion_runtime(github_http)
    state_root = tmp_path / "state-repository"
    state_root.mkdir()
    publication_events: list[str] = []
    state_runner = ScriptedStateRunner(state_root, publication_events)
    state_repository = StateRepository(state_root, STATE_TOKEN, runner=state_runner)
    state_commit = state_repository.checkout_or_create(128)

    write_dispatch(paths["dispatch"], "DC_start")
    prepared, _ = invoke(capsys, prepare_args(paths), current_runtime)
    assert prepared["mode"] == "ASSUME"
    ready_result = paths["private"] / "ready-assumptions.json"
    ready = load_fixture("assumptions-result.json")
    private_handoff_sentinel = "PRIVATE_HANDOFF_SENTINEL_ONLY_IN_HANDOFF"
    ready["handoff_markdown"] = (
        "# Private handoff\n\nUse the shared Work snapshot.\n\n"
        f"{private_handoff_sentinel}"
    )
    write_json(ready_result, ready)
    invoke(
        capsys,
        apply_assumptions_args(paths, ready_result),
        current_runtime,
    )
    bound = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert bound.phase is Phase.CONFIRMED
    assert bound.confirmation.confirmed_by_comment_id == "DC_start"
    assert paths["handoff"].read_text() == ready["handoff_markdown"]
    assert not paths["public_reply"].exists()
    assert github_http.bot_comments == []

    def checkpoint(kind: str) -> None:
        nonlocal state_commit
        state_repository.write_text("state.json", paths["state"].read_text())
        if kind == "agent":
            state_repository.write_text(
                "agent/generation-result.json", paths["generation_ledger"].read_text()
            )
            state_repository.write_text(
                "agent/reviews.json", paths["review_ledger"].read_text()
            )
            state_repository.write_text("agent/handoff.md", paths["handoff"].read_text())
            state_repository.write_text(
                "controller/publication-binding.json",
                (paths["private"] / "controller/publication-binding.json").read_text(),
            )
            state_repository.write_text(
                "validation-attestation.json", paths["attestation"].read_text()
            )
        elif kind == "reservation":
            state_repository.write_text(
                "publication-reservation.json",
                (paths["private"] / "reservation.json").read_text(),
            )
        state_commit = state_repository.commit_and_push(
            state_commit, reconcile=lambda _remote, proposed: proposed
        )

    lifecycle = run_split_publication_lifecycle(
        paths,
        github_http,
        capsys,
        checkpoint=checkpoint,
        events=publication_events,
    )
    publish_http = lifecycle["publish_http"]
    publish_runner = lifecycle["publish_runner"]
    assert isinstance(publish_http, ScriptedPublisherHTTP)
    assert isinstance(publish_runner, ScriptedPublisherRunner)
    assert all(
        private_handoff_sentinel.encode() not in path.read_bytes()
        for path in paths["repository"].rglob("*")
        if path.is_file()
    )
    final_state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert final_state.phase is Phase.PUBLISHED
    publication_reply = github_http.bot_comments[-1]
    assert_publication_reply(publication_reply, final_state)
    wrong_safe_reply = DiscussionComment(
        node_id="DC_wrong_publication",
        body=publication_reply.body.replace(
            str(final_state.publication.repository_url),
            "https://github.com/OpenRSI-Foundation/wrong-task-d128",
        ),
        author_login=publication_reply.author_login,
        author_id=publication_reply.author_id,
        created_at=publication_reply.created_at,
        updated_at=publication_reply.updated_at,
    )
    with pytest.raises(AssertionError):
        assert_publication_reply(wrong_safe_reply, final_state)

    mutation_count = github_http.mutations
    publication_request_count = len(publish_http.requests)
    publication_git_count = len(publish_runner.calls)
    state_push_count = state_runner.pushes
    duplicate, _ = invoke(capsys, prepare_args(paths), current_runtime)
    assert duplicate["mode"] == "NOOP"
    assert duplicate["state_changed"] is False
    replayed_inspection, _ = invoke(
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
            str(lifecycle["binding"]),
            "--expected-binding-sha256",
            str(lifecycle["binding_sha256"]),
            "--expected-public-commit",
            PUBLIC_COMMIT,
            "--reservation-out",
            str(lifecycle["reservation"]),
        ],
        current_runtime,
    )
    assert replayed_inspection["action"] == "REPLY"
    assert replayed_inspection["reservation_present"] is True
    replayed_reply, _ = invoke(
        capsys, post_reply_args(paths, "publication"), current_runtime
    )
    assert replayed_reply["replayed"] is True
    assert github_http.mutations == mutation_count
    assert len(publish_http.requests) == publication_request_count
    assert len(publish_runner.calls) == publication_git_count
    assert state_runner.pushes == state_push_count == 3
    assert state_repository.branch == SOURCE.state_branch(128)
    state_runner.assert_done()
    publish_http.assert_done()
    publish_runner.assert_done()
    assert publication_events == [
        "agent-state-push",
        "repository-missing",
        "private-create",
        "reservation-state-push",
        "repository-reserved",
        "remote-provenance-missing",
        "main-ref-missing",
        "heads-empty",
        "tags-empty",
        "git-init",
        "git-add",
        "git-commit",
        "git-push",
        "repository-verified",
        "remote-provenance-verified",
        "author-push",
        "team-push",
        "final-state-push",
    ]

    create_request = next(
        request
        for request in publish_http.requests
        if request["method"] == "POST"
        and request["url"].endswith("/orgs/OpenRSI-Foundation/repos")
    )
    assert create_request["json"]["private"] is True
    assert create_request["json"]["auto_init"] is False
    collaborator_request = next(
        request
        for request in publish_http.requests
        if request["method"] == "PUT" and "/collaborators/task-author" in request["url"]
    )
    assert collaborator_request["json"] == {"permission": "push"}
    assert any("HEAD:refs/heads/main" in call[0] for call in publish_runner.calls)
    state_pushes = [call for call in state_runner.calls if call[0][1] == "push"]
    assert all("--force" not in call[0] for call in state_pushes)
    assert all(STATE_TOKEN not in " ".join(call[0]) for call in state_pushes)

    assert_publication_privacy(paths["repository"])


def test_edited_proposal_with_stale_accept_marker_fails_closed_before_state(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github_http = DiscussionHTTP()
    github_http.discussion = dict(
        github_http.discussion,
        title=github_http.discussion["title"] + " edited after acceptance",
    )
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], "DC_start")
    publisher_calls = 0

    def forbidden_publisher(*_: object) -> Publisher:
        nonlocal publisher_calls
        publisher_calls += 1
        raise AssertionError("stale approval must not reach publisher")

    payload, stderr = invoke(
        capsys,
        prepare_args(paths),
        discussion_runtime(github_http, publisher_factory=forbidden_publisher),
        expected_code=4,
    )

    assert payload == {"error": "authorization-failed", "ok": False}
    assert stderr == "discussion-task: authorization failed\n"
    assert not paths["state"].exists()
    assert not paths["public_reply"].exists()
    assert github_http.mutations == 0
    assert publisher_calls == 0
    assert not paths["repository"].exists()


def test_other_commenter_cannot_start_or_mutate_the_lifecycle(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github_http = DiscussionHTTP()
    other = DiscussionComment(
        node_id="DC_other",
        body="/task",
        author_login="other-commenter",
        author_id=999,
        created_at="2026-08-25T00:01:30Z",
        updated_at="2026-08-25T00:01:30Z",
    )
    github_http.set_source_comments([comments_from_fixture()[0], other])
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], other.node_id)

    payload, stderr = invoke(
        capsys,
        prepare_args(paths),
        discussion_runtime(github_http),
        expected_code=4,
    )

    assert payload == {"error": "authorization-failed", "ok": False}
    assert stderr == "discussion-task: authorization failed\n"
    assert not paths["state"].exists()
    assert github_http.mutations == 0
    assert not paths["repository"].exists()


def test_current_org_owner_can_start_the_lifecycle_without_becoming_task_author(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github_http = DiscussionHTTP()
    github_http.owners = [{"login": "org-owner", "id": 99}]
    owner = DiscussionComment(
        node_id="DC_owner",
        body="/task",
        author_login="org-owner",
        author_id=99,
        created_at="2026-08-25T00:01:30Z",
        updated_at="2026-08-25T00:01:30Z",
    )
    github_http.set_source_comments([comments_from_fixture()[0], owner])
    paths = command_paths(tmp_path)
    write_dispatch(paths["dispatch"], owner.node_id)

    payload, _ = invoke(
        capsys,
        prepare_args(paths),
        discussion_runtime(github_http),
    )

    assert payload["mode"] == "ASSUME"
    preparation = json.loads(paths["preparation"].read_text())
    assert preparation["candidate_state"]["source"]["author_login"] == "task-author"
    assert preparation["plan"]["processed_comment_ids"] == [owner.node_id]
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        discussion_runtime(github_http),
    )
    state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert state.phase is Phase.CONFIRMED
    assert state.confirmation.confirmed_by_comment_id == owner.node_id
    assert state.source.author_login == "task-author"

    lifecycle = run_split_publication_lifecycle(paths, github_http, capsys)
    publish_http = lifecycle["publish_http"]
    assert isinstance(publish_http, ScriptedPublisherHTTP)
    collaborator_requests = [
        request
        for request in publish_http.requests
        if request["method"] == "PUT" and "/collaborators/" in request["url"]
    ]
    assert [request["url"].rsplit("/", 1)[-1] for request in collaborator_requests] == [
        "task-author"
    ]
    assert collaborator_requests[0]["json"] == {"permission": "push"}
    assert (
        TaskState.from_dict(json.loads(paths["state"].read_text())).phase
        is Phase.PUBLISHED
    )


def test_queued_feedback_rebinds_generation_without_a_fresh_confirmation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github_http = DiscussionHTTP()
    paths = command_paths(tmp_path)
    current_runtime = discussion_runtime(github_http)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )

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
        current_runtime,
    )
    controller = paths["private"] / "controller"
    controller.mkdir()
    stale_binding = controller / "stale-publication-binding.json"
    attestation_sha256 = sha256_file(paths["attestation"])
    task_sha256 = json.loads(paths["attestation"].read_text())["task_tree_sha256"]
    old_binding, _ = invoke(
        capsys,
        [
            "build-publication-binding",
            "--state",
            str(paths["state"]),
            "--comments",
            str(paths["comments"]),
            "--viewer-login",
            github_http.viewer,
            "--validation-attestation-sha256",
            attestation_sha256,
            "--task-tree-sha256",
            task_sha256,
            "--output",
            str(stale_binding),
        ],
        current_runtime,
    )
    stale_binding_sha256 = str(old_binding["binding_sha256"])

    comments = comments_from_fixture()
    github_http.set_source_comments(comments[:3])
    write_dispatch(paths["dispatch"], "DC_feedback")
    prepared, _ = invoke(capsys, prepare_args(paths), current_runtime)
    preparation = json.loads(paths["preparation"].read_text())
    assert prepared["mode"] == "REVISE"
    assert preparation["plan"]["feedback"] == ["score exact integer output"]
    assert preparation["plan"]["rejected_command_ids"] == []
    assert preparation["confirm_comment_id"] == "DC_feedback"

    shutil.rmtree(paths["output"])
    paths["output"].mkdir()
    revised_result = paths["private"] / "revised-assumptions.json"
    revised_assumptions = load_fixture("assumptions-result.json")
    revised_assumptions["confirmation_markdown"] = (
        "Use the feedback to score exact integer output."
    )
    write_json(revised_result, revised_assumptions)
    invoke(
        capsys,
        apply_assumptions_args(paths, revised_result),
        current_runtime,
    )
    state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert state.confirmation.version == 2
    assert state.confirmation.confirmed_by_comment_id == "DC_feedback"
    assert "score exact integer output" in paths["confirmation"].read_text()

    lifecycle = run_split_publication_lifecycle(paths, github_http, capsys)
    assert lifecycle["binding_sha256"] != stale_binding_sha256
    revised = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert revised.phase is Phase.PUBLISHED
    assert revised.confirmation.confirmed_by_comment_id == "DC_feedback"


def test_deleted_bound_start_rebinds_fresh_start_and_publishes_in_same_dispatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github_http = DiscussionHTTP()
    paths = command_paths(tmp_path)
    current_runtime = discussion_runtime(github_http)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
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
        current_runtime,
    )

    review = comments_from_fixture()[0]
    fresh_start = DiscussionComment(
        node_id="DC_fresh_start",
        body="/task",
        author_login="task-author",
        author_id=42,
        created_at="2026-08-25T00:03:00Z",
        updated_at="2026-08-25T00:03:00Z",
    )
    github_http.set_source_comments([review, fresh_start])
    write_dispatch(paths["dispatch"], fresh_start.node_id)
    prepared, _ = invoke(capsys, prepare_args(paths), current_runtime)
    preparation = json.loads(paths["preparation"].read_text())

    assert prepared["mode"] == "REVISE"
    assert preparation["plan"]["feedback"] == []
    assert preparation["confirm_comment_id"] == fresh_start.node_id

    shutil.rmtree(paths["output"])
    paths["output"].mkdir()
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    rebound = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert rebound.confirmation.version == 2
    assert rebound.confirmation.confirmed_by_comment_id == fresh_start.node_id

    run_split_publication_lifecycle(paths, github_http, capsys)
    published = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert published.phase is Phase.PUBLISHED
    assert published.confirmation.confirmed_by_comment_id == fresh_start.node_id


def test_reserved_publication_treats_later_feedback_as_status_but_revalidates_binding(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github_http = DiscussionHTTP()
    paths = command_paths(tmp_path)
    current_runtime = discussion_runtime(github_http)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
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
        current_runtime,
    )
    controller = paths["private"] / "controller"
    controller.mkdir()
    binding = controller / "publication-binding.json"
    attestation_sha256 = sha256_file(paths["attestation"])
    task_sha256 = str(json.loads(paths["attestation"].read_text())["task_tree_sha256"])
    bound, _ = invoke(
        capsys,
        [
            "build-publication-binding",
            "--state",
            str(paths["state"]),
            "--comments",
            str(paths["comments"]),
            "--viewer-login",
            github_http.viewer,
            "--validation-attestation-sha256",
            attestation_sha256,
            "--task-tree-sha256",
            task_sha256,
            "--output",
            str(binding),
        ],
        current_runtime,
    )
    binding_sha256 = str(bound["binding_sha256"])
    publishing = TaskState.from_dict(json.loads(paths["state"].read_text()))
    reserved = replace(
        publishing,
        publication=publishing.publication.__class__(
            f"{SOURCE.task_prefix}metric-task-d128",
            "9001",
            f"https://github.com/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d128",
            task_sha256,
        ),
    )
    write_json(paths["state"], reserved.to_dict())
    github_http.set_source_comments(comments_from_fixture()[:3])
    write_dispatch(paths["dispatch"], "DC_feedback")

    prepared, _ = invoke(capsys, prepare_args(paths), current_runtime)
    assert prepared["mode"] == "STATUS"
    preflight, _ = invoke(
        capsys,
        [
            "publication-preflight",
            "--proposal-out",
            str(controller / "approved-proposal.md"),
            "--state",
            str(paths["state"]),
            "--binding",
            str(binding),
            "--expected-binding-sha256",
            binding_sha256,
            "--expected-public-commit",
            PUBLIC_COMMIT,
            "--expected-validation-attestation-sha256",
            attestation_sha256,
            "--expected-task-tree-sha256",
            task_sha256,
        ],
        current_runtime,
    )
    assert preflight["status"] == "AUTHORIZED"
    approved = controller / "approved-proposal.md"
    assert approved.read_text() == github_http.discussion["body"]
    assert approved.stat().st_mode & 0o222 == 0

    github_http.set_source_comments(
        [comments_from_fixture()[0], comments_from_fixture()[2]]
    )
    missing_bound, _ = invoke(
        capsys,
        [
            "publication-preflight",
            "--proposal-out",
            str(controller / "unauthorized-proposal.md"),
            "--state",
            str(paths["state"]),
            "--binding",
            str(binding),
            "--expected-binding-sha256",
            binding_sha256,
            "--expected-public-commit",
            PUBLIC_COMMIT,
            "--expected-validation-attestation-sha256",
            attestation_sha256,
            "--expected-task-tree-sha256",
            task_sha256,
        ],
        current_runtime,
    )
    assert missing_bound["status"] == "RECONFIRM_REQUIRED"
    assert not (controller / "unauthorized-proposal.md").exists()


def test_blocked_assumptions_resume_only_after_new_author_feedback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github_http = DiscussionHTTP()
    paths = command_paths(tmp_path)
    current_runtime = discussion_runtime(github_http)
    write_dispatch(paths["dispatch"], "DC_start")
    invoke(capsys, prepare_args(paths), current_runtime)

    blocked_result = paths["private"] / "blocked-result.json"
    blocked = load_fixture("assumptions-result.json")
    blocked.update(
        contributor_assumption_blocker(
            question="Which exact integer metric should be used?"
        )
    )
    write_json(blocked_result, blocked)
    invoke(capsys, apply_assumptions_args(paths, blocked_result), current_runtime)
    state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert state.phase is Phase.ASSUMPTIONS
    assert state.result is FinalStatus.BLOCKED

    posted, _ = invoke(capsys, post_reply_args(paths, "blocked"), current_runtime)
    assert posted["posted"] is True
    assert len(github_http.bot_comments) == 1
    assert "Which exact integer metric should be used?" in github_http.bot_comments[0].body

    github_http.set_source_comments(comments_from_fixture()[:3])
    write_dispatch(paths["dispatch"], "DC_feedback")
    resumed, _ = invoke(capsys, prepare_args(paths), current_runtime)
    assert resumed["mode"] == "REVISE"
    invoke(
        capsys,
        apply_assumptions_args(paths, FIXTURES / "assumptions-result.json"),
        current_runtime,
    )
    state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert state.phase is Phase.CONFIRMED
    assert state.result is None
    assert state.confirmation.sha256 is not None
    assert state.confirmation.confirmed_by_comment_id == "DC_feedback"
    assert "DC_feedback" in state.processed_comment_ids
    assert not paths["public_reply"].exists()

    run_split_publication_lifecycle(paths, github_http, capsys)
    final_state = TaskState.from_dict(json.loads(paths["state"].read_text()))
    assert final_state.phase is Phase.PUBLISHED
    assert len(github_http.bot_comments) == 2
    assert_publication_reply(github_http.bot_comments[-1], final_state)


def test_external_git_boundaries_reject_destructive_or_wrong_ref_pushes(
    tmp_path: Path,
) -> None:
    with pytest.raises(AssertionError):
        ScriptedStateRunner(tmp_path)(
            (
                "git",
                "push",
                "--force-with-lease",
                "https://github.com/OpenRSI-Foundation/RSI-Task-State.git",
                "HEAD:refs/heads/main",
            ),
            cwd=tmp_path,
        )
    with pytest.raises(AssertionError):
        ScriptedPublisherRunner(tmp_path, [])(
            (
                "git",
                "push",
                "--delete",
                f"https://github.com/OpenRSI-Foundation/{SOURCE.task_prefix}metric-task-d128.git",
                "main",
            ),
            cwd=tmp_path,
        )
    with pytest.raises(AssertionError):
        ScriptedPublisherHTTP(b"{}\n", []).request(
            method="POST",
            url="https://api.github.test/repos/OpenRSI-Foundation/wrong",
            headers={},
            body=b'{"private":false}',
        )


@pytest.mark.parametrize(
    ("expected_bytes", "malicious_bytes", "token", "username", "password"),
    [
        (
            STATE_ASKPASS,
            STATE_ASKPASS.replace(b'"$RSI_STATE_GIT_PASSWORD"', STATE_TOKEN.encode()),
            STATE_TOKEN,
            "RSI_STATE_GIT_USERNAME",
            "RSI_STATE_GIT_PASSWORD",
        ),
        (
            STATE_ASKPASS,
            STATE_ASKPASS.replace(
                b"$RSI_STATE_GIT_PASSWORD", b"$RSI_PUBLISH_GIT_PASSWORD"
            ),
            STATE_TOKEN,
            "RSI_STATE_GIT_USERNAME",
            "RSI_STATE_GIT_PASSWORD",
        ),
        (
            PUBLISH_ASKPASS,
            PUBLISH_ASKPASS.replace(
                b"$RSI_PUBLISH_GIT_USERNAME", b"$RSI_PUBLISH_GIT_PASSWORD", 1
            ),
            PUBLISH_TOKEN,
            "RSI_PUBLISH_GIT_USERNAME",
            "RSI_PUBLISH_GIT_PASSWORD",
        ),
    ],
    ids=("hardcoded-token", "wrong-password-environment", "wrong-username-branch"),
)
def test_askpass_contract_rejects_executable_credential_leaks(
    tmp_path: Path,
    expected_bytes: bytes,
    malicious_bytes: bytes,
    token: str,
    username: str,
    password: str,
) -> None:
    askpass = tmp_path / "askpass.sh"
    askpass.write_bytes(malicious_bytes)
    askpass.chmod(0o700)
    environment = {
        "GIT_ASKPASS": str(askpass),
        username: "x-access-token",
        password: token,
    }

    with pytest.raises(AssertionError):
        assert_askpass_contract(
            askpass,
            environment,
            expected_bytes=expected_bytes,
            token=token,
            username_variable=username,
            password_variable=password,
            forbidden_secrets=(
                STATE_TOKEN,
                PUBLISH_TOKEN,
                TOKEN,
                OPENAI_TOKEN,
                PRIVATE_KEY,
            ),
        )


def test_publication_privacy_rejects_extra_private_file_under_validator(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "repository"
    published_validator = repository / ".agents/skills/harbor-task-validator"
    published_validator.parent.mkdir(parents=True)
    shutil.copytree(
        ROOT / ".agents/skills/harbor-task-validator",
        published_validator,
        symlinks=True,
    )
    injected = published_validator / "scripts/private-assumptions-prompt.md"
    injected.write_bytes((ROOT / "automation/prompts/assumptions.md").read_bytes())

    with pytest.raises(AssertionError):
        assert_publication_privacy(repository)
