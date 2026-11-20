from __future__ import annotations

import base64
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from automation.discussion_task.state_git import (
    CommandResult,
    StateGitError,
    StateRepository,
    make_tree_owner_writable,
)

from automation.github_retry import GitHubTransientError

TOKEN = "state-token-never-log"
DISCUSSION_BODY = "complete Discussion body never log"
OLD = "a" * 40
REMOTE = "b" * 40
FINAL = "c" * 40


@pytest.mark.parametrize("operation", ["fetch", "ls-remote", "push"])
def test_state_recovers_transient_git_transport_without_repeating_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    delays = []
    monkeypatch.setattr("time.sleep", delays.append)
    delegate = FakeRunner(tmp_path, reject_first_push=False)
    failed = False
    credentials = []

    def runner(argv, *, cwd, env=None):
        nonlocal failed
        if argv[1] == operation:
            credentials.append((env["GIT_ASKPASS"], env["RSI_STATE_GIT_PASSWORD"]))
            assert Path(env["GIT_ASKPASS"]).is_file()
            if not failed:
                failed = True
                return CommandResult(128, "", "remote: HTTP 503\n")
        return delegate(argv, cwd=cwd, env=env)

    repository = StateRepository(tmp_path, TOKEN, runner=runner)
    previous = repository.checkout_or_create(128)
    repository.write_json("state.json", {"counter": 1})
    result = repository.commit_and_push(
        previous, reconcile=lambda *_: pytest.fail("not a State conflict"),
    )

    assert result == FINAL
    assert len(delegate.committed_snapshots) == 1
    assert len(delays) == 1
    assert credentials[0] == credentials[1]
    assert not Path(credentials[0][0]).exists()


@pytest.mark.parametrize("command", ["fetch", "push", "commit"])
def test_failed_git_commands_log_original_details_without_credentials(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, command: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)
    basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()

    def runner(argv, *, cwd, env=None):
        if argv[1] == "remote":
            return CommandResult(0, "https://github.com/OpenRSI-Foundation/RSI-Task-State.git\n", "")
        assert argv[1] == command
        return CommandResult(
            128,
            "remote diagnostic details\n",
            f"fatal: unable to access remote: HTTP 502\ntrace-id: abc123\n{TOKEN}\n{basic}\n",
        )

    repository = StateRepository(tmp_path, TOKEN, runner=runner)
    with pytest.raises(StateGitError if command == "commit" else GitHubTransientError):
        if command == "commit":
            repository._git("commit", "--message", "save state")
        else:
            repository._authenticated_git(command, "origin")

    assert command in caplog.text
    assert "128" in caplog.text
    assert "fatal: unable to access remote: HTTP 502\ntrace-id: abc123" in caplog.text
    assert "remote diagnostic details" in caplog.text
    assert TOKEN not in caplog.text
    assert basic not in caplog.text


@pytest.mark.parametrize("operation,code,details,attempts", [
    # Briefly retried for a fresh App token (#297), then returned as a permanent failure.
    ("fetch", 128, "remote: Repository not found.", 4),
    ("ls-remote", 128, "fatal: Authentication failed", 1),
    ("push", 128, "fatal: unable to access remote: HTTP 502", 6),
    ("fetch", 128, "fatal: Could not resolve host: github.com", 6),
    ("push", 1, "error: RPC failed; curl 56 Recv failure: Connection reset by peer", 6),
    ("ls-remote", 2, "", 1),
    ("fetch", 128, "fatal: couldn't find remote ref refs/heads/missing", 1),
    ("push", 1, "[rejected] (fetch first)", 1),
    ("push", 1, "[rejected] (stale info)", 1),
    ("push", 1, "[remote rejected] (protected branch hook declined)", 1),
])
def test_state_git_retries_only_transport_failures_with_a_fixed_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    operation: str, code: int, details: str, attempts: int,
) -> None:
    delays = []
    calls = []
    monkeypatch.setattr("time.sleep", delays.append)
    failure = CommandResult(code, "", details)

    def runner(argv, *, cwd, env=None):
        if argv[1] == "remote":
            return CommandResult(0, "https://github.com/OpenRSI-Foundation/RSI-Task-State.git\n", "")
        calls.append(tuple(argv))
        return failure

    repository = StateRepository(tmp_path, TOKEN, runner=runner)
    if attempts == 6:
        with pytest.raises(GitHubTransientError):
            repository._authenticated_remote(("git", operation, "origin"))
    else:
        assert repository._authenticated_remote(("git", operation, "origin")) == failure
    assert len(calls) == attempts
    assert delays == ([1, 5, 10, 30, 60] if attempts == 6 else [1.0, 2.0, 4.0] if attempts == 4 else [])


def test_reset_recovers_when_delete_succeeded_but_git_response_was_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)
    delegate = FakeRunner(tmp_path, branch_exists=True, reject_first_push=False)
    pushes = []

    def runner(argv, *, cwd, env=None):
        if argv[1] == "push":
            pushes.append(tuple(argv))
            if len(pushes) == 1:
                delegate(argv, cwd=cwd, env=env)
                return CommandResult(128, "", "fatal: the remote end hung up unexpectedly")
            return CommandResult(1, "", "[rejected] (stale info)")
        return delegate(argv, cwd=cwd, env=env)

    repository = StateRepository(tmp_path, TOKEN, runner=runner)
    assert repository.delete_remote_branch(128, expected_head=REMOTE) is True
    assert delegate.branch_deleted
    assert len(pushes) == 2
    assert pushes[0] == pushes[1]


def test_make_tree_owner_writable_allows_read_only_staging_tree_cleanup(
    tmp_path: Path,
) -> None:
    staging = tmp_path / "agent" / "output"
    output = staging / "tmax-rl-mechanics"
    solution = output / "solution"
    solution.mkdir(parents=True)
    solve = solution / "solve.sh"
    solve.write_text("#!/bin/sh\nexit 0\n")
    readme = output / "README.md"
    readme.write_text("task\n")
    solve.chmod(0o500)
    readme.chmod(0o400)
    solution.chmod(0o500)
    output.chmod(0o500)
    staging.chmod(0o500)

    make_tree_owner_writable(staging)

    assert solve.stat().st_mode & 0o777 == 0o700
    assert readme.stat().st_mode & 0o777 == 0o600
    assert solution.stat().st_mode & 0o777 == 0o700
    assert output.stat().st_mode & 0o777 == 0o700
    assert staging.stat().st_mode & 0o777 == 0o700
    solve.unlink()


def test_make_tree_owner_writable_rejects_symlinks(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "outside").symlink_to(tmp_path / "outside")

    with pytest.raises(StateGitError, match="symlink"):
        make_tree_owner_writable(tree)


def test_make_tree_owner_writable_rejects_special_files_before_mutation(
    tmp_path: Path,
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    sibling = tree / "state.json"
    sibling.write_text("{}\n")
    sibling.chmod(0o400)
    os.mkfifo(tree / "control.fifo", 0o600)

    with pytest.raises(StateGitError, match="invalid entry"):
        make_tree_owner_writable(tree)

    assert sibling.stat().st_mode & 0o777 == 0o400


class FakeRunner:
    def __init__(
        self,
        root: Path,
        *,
        fail_all_pushes: bool = False,
        origin_url: str = "https://github.com/OpenRSI-Foundation/RSI-Task-State.git",
        push_url: str = "https://github.com/OpenRSI-Foundation/RSI-Task-State.git",
        persisted_credential: str = "",
        raise_on_push: bool = False,
        realistic_nff: bool = True,
        branch_exists: bool = False,
        preserve_dirty_checkout: bool = False,
        require_remote_auth: bool = False,
        reject_first_push: bool = True,
        remote_state: str = '{"schema":1}\n',
        remote_commit: str = REMOTE,
    ) -> None:
        self.root = root
        self.calls: list[tuple[tuple[str, ...], Path, dict[str, str]]] = []
        self.pushes = 0
        self.committed_snapshots: list[dict[str, bytes]] = []
        self.rev_parses = 0
        self.remote_checks = 0
        self.fail_all_pushes = fail_all_pushes
        self.origin_url = origin_url
        self.push_url = push_url
        self.persisted_credential = persisted_credential
        self.raise_on_push = raise_on_push
        self.realistic_nff = realistic_nff
        self.branch_exists = branch_exists
        self.preserve_dirty_checkout = preserve_dirty_checkout
        self.require_remote_auth = require_remote_auth
        self.branch_deleted = False
        self.reject_first_push = reject_first_push
        self.remote_state = remote_state
        self.remote_commit = remote_commit

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        args = tuple(argv)
        self.calls.append((args, cwd, dict(env or {})))
        if self.require_remote_auth and args[1] in {"fetch", "ls-remote", "push"}:
            environment = dict(env or {})
            if (
                environment.get("RSI_STATE_GIT_PASSWORD") != TOKEN
                or not environment.get("GIT_ASKPASS")
                or environment.get("GIT_TERMINAL_PROMPT") != "0"
            ):
                return CommandResult(128, "", "authentication required")
        if args[1:4] == ("remote", "get-url", "origin"):
            return CommandResult(0, self.origin_url + "\n", "")
        if args[1:] == ("remote", "get-url", "--all", "origin"):
            return CommandResult(0, self.origin_url + "\n", "")
        if args[1:] == ("remote", "get-url", "--push", "--all", "origin"):
            return CommandResult(0, self.push_url + "\n", "")
        if args[1:5] == ("config", "--local", "--get-all", "http.https://github.com/.extraheader"):
            return CommandResult(0 if self.persisted_credential else 1, self.persisted_credential, "")
        if args[1:4] == ("ls-remote", "--exit-code", "--heads"):
            self.remote_checks += 1
            if self.branch_deleted:
                return CommandResult(2, "", "")
            if self.branch_exists:
                return CommandResult(
                    0, f"{self.remote_commit}\trefs/heads/discussion/128\n", ""
                )
            if self.remote_checks == 1:
                return CommandResult(2, "", "")
            remote = OLD if self.remote_checks == 2 else REMOTE
            return CommandResult(0, f"{remote}\trefs/heads/discussion/128\n", "")
        if args[1:] == (
            "rev-parse",
            "refs/remotes/origin/discussion/128",
        ):
            return CommandResult(0, self.remote_commit + "\n", "")
        if args[1:3] == ("rev-parse", "HEAD"):
            self.rev_parses += 1
            if self.branch_exists:
                return CommandResult(0, self.remote_commit + "\n", "")
            return CommandResult(0, (OLD if self.rev_parses == 1 else FINAL) + "\n", "")
        if args[1] == "show" and args[2].endswith(":state.json"):
            return CommandResult(0, self.remote_state, "")
        if args[1:3] == ("cat-file", "-s") and args[3].endswith(":state.json"):
            return CommandResult(0, str(len(self.remote_state.encode())) + "\n", "")
        if (
            args[1:3] == ("checkout", "-B")
            and args[-1] == "refs/remotes/origin/discussion/128"
            and not self.preserve_dirty_checkout
        ):
            (self.root / "state.json").write_text(json.dumps({"counter": 2}))
        if args[1:] == ("status", "--porcelain=v1", "--untracked-files=all"):
            return CommandResult(
                0,
                " M state.json\n" if self.preserve_dirty_checkout else "",
                "",
            )
        if args[1] == "push":
            if self.raise_on_push:
                raise StateGitError(TOKEN + DISCUSSION_BODY)
            self.pushes += 1
            if args[-1] == ":refs/heads/discussion/128" and not self.fail_all_pushes:
                self.branch_exists = False
                self.branch_deleted = True
                return CommandResult(0, "", "")
            if self.fail_all_pushes or self.reject_first_push and self.pushes == 1:
                if not self.realistic_nff:
                    return CommandResult(1, "", "non-fast-forward " + TOKEN + DISCUSSION_BODY)
                return CommandResult(
                    1,
                    "!\tHEAD:refs/heads/discussion/128\t[rejected] (fetch first)\nDone\n",
                    "error: failed to push some refs " + TOKEN + DISCUSSION_BODY,
                )
        if args[1] == "commit":
            self.committed_snapshots.append(
                {
                    path.relative_to(self.root).as_posix(): path.read_bytes()
                    for path in sorted(self.root.rglob("*"))
                    if path.is_file()
                    and path.relative_to(self.root).parts[0] != ".git"
                }
            )
        return CommandResult(0, "", "")


def test_delete_remote_branch_is_exact_authenticated_and_leased(tmp_path: Path) -> None:
    existing_runner = FakeRunner(
        tmp_path,
        branch_exists=True,
        reject_first_push=False,
    )
    existing = StateRepository(tmp_path, TOKEN, runner=existing_runner)

    assert existing.delete_remote_branch(128, expected_head=REMOTE) is True
    pushes = [call for call in existing_runner.calls if call[0][1] == "push"]
    assert len(pushes) == 1
    assert pushes[0][0][-1] == ":refs/heads/discussion/128"
    assert (
        f"--force-with-lease=refs/heads/discussion/128:{REMOTE}"
        in pushes[0][0]
    )
    assert TOKEN not in " ".join(pushes[0][0])
    assert pushes[0][2]["RSI_STATE_GIT_PASSWORD"] == TOKEN
    assert existing_runner.branch_exists is False

    missing_runner = FakeRunner(tmp_path, reject_first_push=False)
    missing = StateRepository(tmp_path, TOKEN, runner=missing_runner)
    assert missing.delete_remote_branch(128, expected_head=None) is False
    assert not [call for call in missing_runner.calls if call[0][1] == "push"]

    for invalid in (0, -1, True, "128", "../../main"):
        with pytest.raises(ValueError):
            StateRepository(tmp_path, TOKEN, runner=FakeRunner(tmp_path)).delete_remote_branch(invalid, expected_head=None)  # type: ignore[arg-type]
    for invalid_head in ("", True, "a" * 39, "A" * 40):
        with pytest.raises(ValueError):
            StateRepository(tmp_path, TOKEN, runner=FakeRunner(tmp_path)).delete_remote_branch(128, expected_head=invalid_head)  # type: ignore[arg-type]


def test_read_remote_state_is_authenticated_exact_and_non_mutating(tmp_path: Path) -> None:
    body = '{"phase":"PUBLISHED"}\n'
    runner = FakeRunner(
        tmp_path,
        branch_exists=True,
        require_remote_auth=True,
        remote_state=body,
    )
    repository = StateRepository(tmp_path, TOKEN, runner=runner)

    snapshot = repository.read_remote_state(128)
    assert snapshot is not None
    assert snapshot.commit == REMOTE
    assert snapshot.body == body.encode()
    assert any(
        call[0][1:]
        == (
            "fetch",
            "--no-tags",
            "origin",
            "+refs/heads/discussion/128:refs/remotes/origin/discussion/128",
        )
        and call[0][1] == "fetch"
        and call[2]["RSI_STATE_GIT_PASSWORD"] == TOKEN
        for call in runner.calls
    )
    assert not [call for call in runner.calls if call[0][1] in {"checkout", "push"}]

    missing = StateRepository(tmp_path, TOKEN, runner=FakeRunner(tmp_path))
    assert missing.read_remote_state(128) is None


def test_delete_remote_branch_rejects_changed_or_new_state(tmp_path: Path) -> None:
    changed_runner = FakeRunner(
        tmp_path,
        branch_exists=True,
        reject_first_push=False,
    )
    changed = StateRepository(tmp_path, TOKEN, runner=changed_runner)
    snapshot = changed.read_remote_state(128)
    assert snapshot is not None
    changed_runner.remote_commit = FINAL

    with pytest.raises(StateGitError, match="changed before delete"):
        changed.delete_remote_branch(128, expected_head=snapshot.commit)
    assert not [call for call in changed_runner.calls if call[0][1] == "push"]

    appeared_runner = FakeRunner(tmp_path, reject_first_push=False)
    appeared = StateRepository(tmp_path, TOKEN, runner=appeared_runner)
    assert appeared.read_remote_state(128) is None
    appeared_runner.branch_exists = True

    with pytest.raises(StateGitError, match="changed before delete"):
        appeared.delete_remote_branch(128, expected_head=None)
    assert not [call for call in appeared_runner.calls if call[0][1] == "push"]


def test_delete_remote_branch_fails_closed_on_push_error(tmp_path: Path) -> None:
    runner = FakeRunner(
        tmp_path,
        branch_exists=True,
        fail_all_pushes=True,
        reject_first_push=False,
    )
    repository = StateRepository(tmp_path, TOKEN, runner=runner)

    with pytest.raises(StateGitError, match="delete failed") as caught:
        repository.delete_remote_branch(128, expected_head=REMOTE)

    assert TOKEN not in repr(caught.value) + str(caught.value)
    assert DISCUSSION_BODY not in repr(caught.value) + str(caught.value)


def test_branch_is_exact_positive_discussion_number_and_missing_branch_starts_at_main(tmp_path: Path) -> None:
    runner = FakeRunner(tmp_path)
    repository = StateRepository(tmp_path, TOKEN, runner=runner)
    assert repository.checkout_or_create(128) == OLD
    assert repository.branch == "discussion/128"
    assert any(
        call[0][1:] == ("checkout", "-B", "discussion/128", "refs/remotes/origin/main")
        for call in runner.calls
    )
    assert all(call[1] == tmp_path for call in runner.calls)
    for invalid in (0, -1, True, "128", "../../main"):
        with pytest.raises(ValueError):
            StateRepository(tmp_path, TOKEN, runner=FakeRunner(tmp_path)).checkout_or_create(invalid)  # type: ignore[arg-type]


def test_private_remote_reads_use_ephemeral_authentication_without_persisting_token(
    tmp_path: Path,
) -> None:
    runner = FakeRunner(tmp_path, branch_exists=True, require_remote_auth=True)
    repository = StateRepository(tmp_path, TOKEN, runner=runner)

    assert repository.checkout_or_create(128) == REMOTE

    remote_calls = [
        call for call in runner.calls if call[0][1] in {"fetch", "ls-remote", "push"}
    ]
    assert remote_calls
    assert all(call[2].get("RSI_STATE_GIT_PASSWORD") == TOKEN for call in remote_calls)
    assert all(call[2].get("GIT_ASKPASS") for call in remote_calls)
    assert all(TOKEN not in " ".join(call[0]) for call in remote_calls)
    local_calls = [
        call for call in runner.calls if call[0][1] not in {"fetch", "ls-remote", "push"}
    ]
    assert all(TOKEN not in repr(call[2]) for call in local_calls)
    assert not (tmp_path / ".git-credentials").exists()


def test_checkout_rejects_an_unexpected_push_remote_before_any_token_can_be_used(tmp_path: Path) -> None:
    runner = FakeRunner(tmp_path, origin_url="https://attacker.invalid/RSI-Task-State.git")
    repository = StateRepository(tmp_path, TOKEN, runner=runner)
    with pytest.raises(StateGitError, match="unexpected remote"):
        repository.checkout_or_create(128)
    assert not any(call[0][1] == "push" for call in runner.calls)

    credential_runner = FakeRunner(tmp_path, persisted_credential="AUTHORIZATION: basic persisted-secret\n")
    with pytest.raises(StateGitError, match="persisted credentials"):
        StateRepository(tmp_path, TOKEN, runner=credential_runner).checkout_or_create(128)


def test_push_revalidates_every_effective_url_and_cannot_follow_a_late_pushurl(tmp_path: Path) -> None:
    runner = FakeRunner(tmp_path)
    repository = StateRepository(tmp_path, TOKEN, runner=runner)
    repository.checkout_or_create(128)
    repository.write_text("state.json", "{}\n")
    runner.push_url = "https://attacker.invalid/capture.git"

    with pytest.raises(StateGitError, match="unexpected remote"):
        repository.commit_and_push(OLD, reconcile=lambda remote, proposed: proposed)
    assert not any(call[0][1] == "push" for call in runner.calls)


def test_atomic_writes_and_non_fast_forward_retry_reconcile_latest_remote_once(tmp_path: Path) -> None:
    runner = FakeRunner(tmp_path)
    repository = StateRepository(tmp_path, TOKEN, runner=runner)
    assert repository.checkout_or_create(128) == OLD
    repository.write_json("state.json", {"counter": 1})
    repository.write_text("agent/confirmation.md", "confirmed assumptions\n")
    reconciliations: list[tuple[dict[str, bytes], dict[str, bytes]]] = []

    def reconcile(remote: Mapping[str, bytes], proposed: Mapping[str, bytes]) -> Mapping[str, bytes]:
        reconciliations.append((dict(remote), dict(proposed)))
        latest = json.loads(remote["state.json"])
        return {"state.json": json.dumps({"counter": latest["counter"] + 1}).encode() + b"\n"}

    assert repository.commit_and_push(OLD, reconcile=reconcile) == FINAL
    assert json.loads((tmp_path / "state.json").read_text()) == {"counter": 3}
    assert len(reconciliations) == 1
    assert json.loads(reconciliations[0][1]["state.json"]) == {"counter": 1}
    push_calls = [call for call in runner.calls if call[0][1] == "push"]
    assert len(push_calls) == 2
    assert all("--force" not in " ".join(call[0]) and TOKEN not in " ".join(call[0]) for call in push_calls)
    assert all(call[2].get("RSI_STATE_GIT_PASSWORD") == TOKEN for call in push_calls)
    assert all(call[2].get("GIT_ASKPASS") for call in push_calls)
    remote_read_calls = [
        call for call in runner.calls if call[0][1] in {"fetch", "ls-remote"}
    ]
    assert remote_read_calls
    assert all(call[2].get("RSI_STATE_GIT_PASSWORD") == TOKEN for call in remote_read_calls)
    assert all(call[2].get("GIT_ASKPASS") for call in remote_read_calls)
    local_calls = [
        call for call in runner.calls if call[0][1] not in {"fetch", "ls-remote", "push"}
    ]
    assert all(TOKEN not in repr(call[2]) for call in local_calls)
    commit_calls = [call for call in runner.calls if call[0][1] == "commit"]
    assert all(DISCUSSION_BODY not in " ".join(call[0]) and TOKEN not in " ".join(call[0]) for call in commit_calls)
    assert runner.remote_checks == 3


def test_reconcile_remote_already_equal_to_proposed_is_a_noop_success(tmp_path: Path) -> None:
    runner = FakeRunner(tmp_path)
    repository = StateRepository(tmp_path, TOKEN, runner=runner)
    assert repository.checkout_or_create(128) == OLD
    repository.write_json("state.json", {"counter": 1})

    def already_applied(
        remote: Mapping[str, bytes], proposed: Mapping[str, bytes]
    ) -> Mapping[str, bytes]:
        del proposed
        return remote

    assert repository.commit_and_push(OLD, reconcile=already_applied) == REMOTE
    assert runner.pushes == 1
    assert len([call for call in runner.calls if call[0][1] == "commit"]) == 1


def test_checkout_observes_exact_proposed_remote_as_noop_without_commit_or_push(
    tmp_path: Path,
) -> None:
    runner = FakeRunner(tmp_path, branch_exists=True)
    repository = StateRepository(tmp_path, TOKEN, runner=runner)

    assert repository.checkout_or_create(128) == REMOTE
    assert json.loads((tmp_path / "state.json").read_text()) == {"counter": 2}
    assert repository.commit_and_push(OLD, reconcile=lambda remote, proposed: {}) == REMOTE
    assert not [call for call in runner.calls if call[0][1] in {"commit", "push"}]


def test_dirty_existing_checkout_is_never_mistaken_for_the_remote_snapshot(
    tmp_path: Path,
) -> None:
    (tmp_path / "state.json").write_text(json.dumps({"counter": 3}))
    runner = FakeRunner(
        tmp_path,
        branch_exists=True,
        preserve_dirty_checkout=True,
        reject_first_push=False,
    )
    repository = StateRepository(tmp_path, TOKEN, runner=runner)

    assert repository.checkout_or_create(128) == REMOTE
    assert repository.commit_and_push(
        REMOTE,
        reconcile=lambda _remote, proposed: proposed,
    ) == REMOTE

    assert len([call for call in runner.calls if call[0][1] == "commit"]) == 1
    assert len([call for call in runner.calls if call[0][1] == "push"]) == 1
    assert runner.committed_snapshots == [
        {"state.json": json.dumps({"counter": 3}).encode()}
    ]


class ExplodingMapping(Mapping[str, bytes]):
    def __getitem__(self, key: str) -> bytes:
        raise KeyError(key)

    def __iter__(self):
        raise RuntimeError(TOKEN + DISCUSSION_BODY)

    def __len__(self) -> int:
        return 1


def test_lazy_reconciliation_mapping_failures_are_sanitized(tmp_path: Path) -> None:
    runner = FakeRunner(tmp_path, realistic_nff=False)
    repository = StateRepository(tmp_path, TOKEN, runner=runner)
    repository.checkout_or_create(128)
    repository.write_text("state.json", "{}\n")

    with pytest.raises(StateGitError) as caught:
        repository.commit_and_push(OLD, reconcile=lambda remote, proposed: ExplodingMapping())
    assert TOKEN not in repr(caught.value) + str(caught.value)
    assert DISCUSSION_BODY not in repr(caught.value) + str(caught.value)
    assert caught.value.__cause__ is None


def test_second_push_failure_has_safe_error_and_never_logs_secrets_in_argv(tmp_path: Path) -> None:
    runner = FakeRunner(tmp_path, fail_all_pushes=True)
    repository = StateRepository(tmp_path, TOKEN, runner=runner)
    repository.checkout_or_create(128)
    repository.write_text("state.json", "{}\n")

    with pytest.raises(StateGitError) as caught:
        repository.commit_and_push(
            OLD,
            reconcile=lambda remote, proposed: proposed,
        )
    error = repr(caught.value) + str(caught.value)
    assert TOKEN not in error
    assert DISCUSSION_BODY not in error
    assert all(TOKEN not in " ".join(call[0]) and DISCUSSION_BODY not in " ".join(call[0]) for call in runner.calls)

    raising_runner = FakeRunner(tmp_path, raise_on_push=True)
    raising_repository = StateRepository(tmp_path, TOKEN, runner=raising_runner)
    raising_repository.checkout_or_create(128)
    raising_repository.write_text("state.json", "{}\n")
    with pytest.raises(StateGitError) as raised:
        raising_repository.commit_and_push(OLD, reconcile=lambda remote, proposed: proposed)
    assert TOKEN not in repr(raised.value) + str(raised.value)
    assert DISCUSSION_BODY not in repr(raised.value) + str(raised.value)
    assert raised.value.__cause__ is None


def test_state_checkout_survives_a_fresh_token_briefly_seeing_the_repository_as_missing(tmp_path, monkeypatch):
    from automation.discussion_task.state_git import CommandResult, StateRepository
    monkeypatch.setattr('time.sleep', lambda seconds: None)
    root = tmp_path / "state"
    root.mkdir()
    fetches = []

    def runner(argv, *, cwd, env=None):
        if argv[:2] == ("git", "remote") or list(argv[:3]) == ["git", "remote", "get-url"]:
            return CommandResult(0, "https://github.com/OpenRSI-Foundation/RSI-Task-State\n", "")
        if argv[1] == "fetch":
            fetches.append(argv)
            if len(fetches) == 1:
                return CommandResult(128, "", "remote: Repository not found.\nfatal: repository 'https://github.com/OpenRSI-Foundation/RSI-Task-State/' not found\n")
            return CommandResult(0, "", "")
        if argv[1] == "ls-remote":
            return CommandResult(2, "", "")
        if argv[1] == "rev-parse":
            return CommandResult(0, "a" * 40 + "\n", "")
        return CommandResult(1 if argv[1] == "config" else 0, "", "")

    repository = StateRepository(root, "token", runner=runner)
    monkeypatch.setattr(repository, "_validate_remote_urls", lambda: None)
    monkeypatch.setattr(repository, "_snapshot", lambda: {})
    assert repository.checkout_or_create(297) == "a" * 40
    assert len(fetches) == 2
