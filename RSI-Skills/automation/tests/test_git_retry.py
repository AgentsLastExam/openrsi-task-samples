from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from automation.discussion_task.git_retry import main, run_git_with_retry
from automation.discussion_task.state_git import CommandResult
from automation.github_retry import GitHubTransientError


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, check=True,
    )


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Retry Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "retry@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Retry Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "retry@example.invalid")
    repository = tmp_path / "remote.git"
    git("init", "--bare", "--initial-branch=main", str(repository))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.chdir(checkout)
    git("init", "--initial-branch=main")
    git("commit", "--allow-empty", "-m", "task package")
    git("remote", "add", "origin", str(repository))
    return repository


@pytest.mark.parametrize("concurrent_update", [False, True])
def test_real_push_lost_response_is_idempotent_and_never_overwrites_new_commit(
    remote: Path, monkeypatch: pytest.MonkeyPatch, concurrent_update: bool,
) -> None:
    delays = []
    monkeypatch.setattr("time.sleep", delays.append)
    local_head = git("rev-parse", "HEAD").stdout.strip()
    expected_remote = local_head
    attempts = 0

    def push():
        nonlocal attempts, expected_remote
        attempts += 1
        result = subprocess.run(
            ["git", "push", "--porcelain", "origin", "HEAD:refs/heads/main"],
            capture_output=True, text=True, check=False,
        )
        if attempts == 1:
            assert result.returncode == 0
            if concurrent_update:
                expected_remote = git(
                    "-C", str(remote), "commit-tree", "main^{tree}",
                    "-p", local_head, "-m", "concurrent update",
                ).stdout.strip()
                git("-C", str(remote), "update-ref", "refs/heads/main", expected_remote)
            return CommandResult(128, "", "fatal: the remote end hung up unexpectedly")
        return result

    result = run_git_with_retry("push", push)

    assert result.returncode == (1 if concurrent_update else 0)
    assert git("-C", str(remote), "rev-parse", "main").stdout.strip() == expected_remote
    assert git("rev-list", "--count", "HEAD").stdout.strip() == "1"
    assert attempts == 2
    assert delays == [1]


def test_shell_entrypoint_preserves_ref_lookup_exit_codes_and_git_output(
    remote: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["push", "--porcelain", "origin", "HEAD:refs/heads/main"]) == 0
    capsys.readouterr()
    assert main(["ls-remote", "--exit-code", "--heads", "origin", "refs/heads/main"]) == 0
    assert capsys.readouterr().out == git("rev-parse", "HEAD").stdout.strip() + "\trefs/heads/main\n"
    assert main(["ls-remote", "--exit-code", "--heads", "origin", "refs/heads/missing"]) == 2
    assert capsys.readouterr().out == ""
    assert main(["fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main"]) == 0
    assert git("rev-parse", "origin/main").stdout == git("rev-parse", "HEAD").stdout


@pytest.mark.parametrize('status', [401, 403, 404, 422])
def test_rpc_failed_does_not_turn_permanent_http_errors_into_retries(status, monkeypatch):
    waits = []
    monkeypatch.setattr('time.sleep', waits.append)
    failure = CommandResult(128, '', f'error: RPC failed; HTTP {status} curl 22 The requested URL returned error')
    assert run_git_with_retry('push', lambda: failure) is failure
    assert waits == []


def test_git_expired_credentials_require_refresh_without_same_token_retry(monkeypatch, capsys):
    waits = []
    monkeypatch.setattr('time.sleep', waits.append)
    failure = CommandResult(128, '', 'remote: Token has expired. HTTP 401')
    with pytest.raises(GitHubTransientError) as caught:
        run_git_with_retry('fetch', lambda: failure)
    assert caught.value.refresh_credentials
    assert waits == []
    assert 'RSI_GITHUB_RETRYABLE' in capsys.readouterr().err


NOT_FOUND = CommandResult(
    128, '', "remote: Repository not found.\nfatal: repository 'https://github.com/OpenRSI-Foundation/RSI-Task-State/' not found\n")


@pytest.mark.parametrize('operation', ['fetch', 'ls-remote', 'push'])
def test_repository_not_found_right_after_token_issue_is_retried(operation, monkeypatch):
    """Discussion #297: a fresh App token briefly saw RSI-Task-State as missing."""
    waits = []
    monkeypatch.setattr('time.sleep', waits.append)
    ok = CommandResult(0, 'done', '')
    answers = iter([NOT_FOUND, NOT_FOUND, ok])
    assert run_git_with_retry(operation, lambda: next(answers)) is ok
    assert waits == [1.0, 2.0]


def test_a_repository_that_stays_missing_still_fails_without_a_transient_signal(monkeypatch, capsys):
    waits, calls = [], []
    monkeypatch.setattr('time.sleep', waits.append)
    def run():
        calls.append(1)
        return NOT_FOUND
    assert run_git_with_retry('fetch', run) is NOT_FOUND
    assert len(calls) == 4 and waits == [1.0, 2.0, 4.0]
    assert 'RSI_GITHUB_RETRYABLE' not in capsys.readouterr().err  # recovery must not rerun a missing repository


def test_local_commands_and_other_permanent_errors_are_not_retried(monkeypatch):
    waits = []
    monkeypatch.setattr('time.sleep', waits.append)
    assert run_git_with_retry('commit', lambda: NOT_FOUND) is NOT_FOUND
    denied = CommandResult(128, '', 'remote: Permission to x denied. fatal: unable to access: The requested URL returned error: 403')
    assert run_git_with_retry('push', lambda: denied) is denied
    assert waits == []
