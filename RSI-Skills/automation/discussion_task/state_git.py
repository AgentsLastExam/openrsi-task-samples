from __future__ import annotations

from .source import SOURCE

import base64
import json
import logging
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol

from .git_retry import run_git_with_retry
from automation.github_retry import GitHubTransientError, REQUEST_TIMEOUT_SECONDS

_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
_NON_FAST_FORWARD = re.compile(r"non-fast-forward|fetch first", re.IGNORECASE)
_STATE_URLS = frozenset(
    {
        "https://github.com/OpenRSI-Foundation/RSI-Task-State",
        "https://github.com/OpenRSI-Foundation/RSI-Task-State.git",
    }
)
_STATE_PUSH_URL = "https://github.com/OpenRSI-Foundation/RSI-Task-State.git"
_MAX_STATE_BYTES = 2_000_000
_LOGGER = logging.getLogger(__name__)


class StateGitError(RuntimeError):
    """A public-safe failure; Git details are retained in private workflow logs."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class RemoteStateSnapshot:
    commit: str
    body: bytes


class Runner(Protocol):
    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult: ...


ReconcileCallback = Callable[
    [Mapping[str, bytes], Mapping[str, bytes]],
    Mapping[str, bytes | str],
]


def make_tree_owner_writable(root: str | Path) -> None:
    """Make a trusted staging tree mutable without following links."""
    target = Path(root)
    if target.is_symlink() or not target.is_dir():
        raise StateGitError("State staging tree is not a directory")
    entries = list(target.rglob("*"))
    if any(entry.is_symlink() for entry in entries):
        raise StateGitError("State staging tree contains a symlink")
    if any(not entry.is_dir() and not entry.is_file() for entry in entries):
        raise StateGitError("State staging tree contains an invalid entry")
    for entry in entries:
        mode = stat.S_IMODE(entry.stat(follow_symlinks=False).st_mode)
        required = 0o700 if entry.is_dir() else 0o600
        entry.chmod(mode | required, follow_symlinks=False)
    mode = stat.S_IMODE(target.stat(follow_symlinks=False).st_mode)
    target.chmod(mode | 0o700, follow_symlinks=False)


def _subprocess_runner(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
) -> CommandResult:
    try:
        completed = subprocess.run(
            list(argv),
            cwd=cwd,
            env=None if env is None else dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=REQUEST_TIMEOUT_SECONDS if len(argv) > 1 and argv[1] in {"fetch", "ls-remote", "push"} else None,
        )
    except OSError:
        raise StateGitError("State Git command could not be started") from None
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


class StateRepository:
    def __init__(self, root: str | Path, token: str, *, runner: Runner | None = None) -> None:
        if not isinstance(token, str) or not token:
            raise ValueError("a State write token is required")
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ValueError("State repository directory does not exist")
        self._token = token
        self._runner = runner or _subprocess_runner
        self.branch: str | None = None
        self._branch_existed = False
        self._checked_out_commit: str | None = None
        self._checked_out_snapshot: dict[str, bytes] | None = None
        self._checkout_was_clean: bool | None = None

    def checkout_or_create(self, discussion_number: int) -> str:
        if type(discussion_number) is not int or discussion_number <= 0:
            raise ValueError("discussion number must be a positive integer")
        self.branch = SOURCE.state_branch(discussion_number)
        self._validate_remote_urls()
        credentials = self._run(
            ("git", "config", "--local", "--get-all", "http.https://github.com/.extraheader")
        )
        if credentials.returncode not in {0, 1}:
            raise StateGitError("State credential configuration could not be inspected")
        if credentials.stdout.strip():
            raise StateGitError("State checkout contains persisted credentials")
        self._authenticated_git(
            "fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main"
        )
        remote = self._remote_head(allow_missing=True)
        self._branch_existed = remote is not None
        if remote is not None:
            self._authenticated_git(
                "fetch",
                "--no-tags",
                "origin",
                f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}",
            )
            start = f"refs/remotes/origin/{self.branch}"
        else:
            start = "refs/remotes/origin/main"
        self._git("checkout", "-B", self.branch, start)
        self._checked_out_commit = self._head()
        status = self._git("status", "--porcelain=v1", "--untracked-files=all")
        self._checkout_was_clean = not status.stdout
        self._checked_out_snapshot = self._snapshot()
        return self._checked_out_commit

    def write_json(self, relative_path: str, value: object) -> None:
        payload = json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
        self._atomic_write(relative_path, payload)

    def write_text(self, relative_path: str, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError("text value must be a string")
        self._atomic_write(relative_path, value.encode("utf-8"))

    def read_remote_state(self, discussion_number: int) -> RemoteStateSnapshot | None:
        """Read one existing Discussion State without changing the checkout."""
        if type(discussion_number) is not int or discussion_number <= 0:
            raise ValueError("discussion number must be a positive integer")
        self.branch = SOURCE.state_branch(discussion_number)
        self._validate_remote_urls()
        credentials = self._run(
            (
                "git",
                "config",
                "--local",
                "--get-all",
                "http.https://github.com/.extraheader",
            )
        )
        if credentials.returncode not in {0, 1}:
            raise StateGitError("State credential configuration could not be inspected")
        if credentials.stdout.strip():
            raise StateGitError("State checkout contains persisted credentials")
        if self._remote_head(allow_missing=True) is None:
            return None
        self._authenticated_git(
            "fetch",
            "--no-tags",
            "origin",
            f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}",
        )
        remote_ref = f"refs/remotes/origin/{self.branch}"
        commit = self._git("rev-parse", remote_ref).stdout.strip()
        if _COMMIT.fullmatch(commit) is None:
            raise StateGitError("State branch commit was invalid")
        object_name = f"{commit}:state.json"
        size_value = self._git("cat-file", "-s", object_name).stdout.strip()
        if not size_value.isascii() or not size_value.isdigit():
            raise StateGitError("State file size was invalid")
        size = int(size_value)
        if size < 1 or size > _MAX_STATE_BYTES:
            raise StateGitError("State file size was invalid")
        result = self._git(
            "show",
            object_name,
        )
        body = result.stdout.encode("utf-8")
        if len(body) != size:
            raise StateGitError("State file was invalid")
        return RemoteStateSnapshot(commit, body)

    def delete_remote_branch(
        self,
        discussion_number: int,
        *,
        expected_head: str | None,
    ) -> bool:
        if type(discussion_number) is not int or discussion_number <= 0:
            raise ValueError("discussion number must be a positive integer")
        if expected_head is not None and (
            not isinstance(expected_head, str)
            or _COMMIT.fullmatch(expected_head) is None
        ):
            raise ValueError("expected State head must be a lowercase Git commit")
        self.branch = SOURCE.state_branch(discussion_number)
        self._validate_remote_urls()
        credentials = self._run(
            (
                "git",
                "config",
                "--local",
                "--get-all",
                "http.https://github.com/.extraheader",
            )
        )
        if credentials.returncode not in {0, 1}:
            raise StateGitError("State credential configuration could not be inspected")
        if credentials.stdout.strip():
            raise StateGitError("State checkout contains persisted credentials")
        observed = self._remote_head(allow_missing=True)
        if observed is None:
            if expected_head is None:
                return False
            raise StateGitError("State branch changed before delete")
        if expected_head is None or observed != expected_head:
            raise StateGitError("State branch changed before delete")
        result = self._authenticated_remote(
            (
                "git",
                "push",
                "--porcelain",
                f"--force-with-lease=refs/heads/{self.branch}:{expected_head}",
                _STATE_PUSH_URL,
                f":refs/heads/{self.branch}",
            )
        )
        # The deletion may have landed even if its response was lost. Keep the
        # original lease on every attempt, then check the desired remote state.
        if self._remote_head(allow_missing=True) is not None:
            if result.returncode != 0:
                raise StateGitError("State branch delete failed")
            raise StateGitError("State branch remained after delete")
        return True

    def commit_and_push(
        self,
        expected_old_commit: str,
        *,
        reconcile: ReconcileCallback,
    ) -> str:
        if self.branch is None:
            raise StateGitError("State branch has not been checked out")
        if not isinstance(expected_old_commit, str) or _COMMIT.fullmatch(expected_old_commit) is None:
            raise ValueError("expected old commit must be a lowercase Git commit")
        if not callable(reconcile):
            raise TypeError("reconcile callback is required")
        proposed = self._snapshot()
        if (
            self._branch_existed
            and self._checkout_was_clean
            and self._checked_out_commit is not None
            and self._checked_out_snapshot is not None
            and proposed == self._checked_out_snapshot
        ):
            observed = self._remote_head(allow_missing=False)
            if observed == self._checked_out_commit:
                return observed
            return self._retry_once(proposed, reconcile)
        new_commit = self._commit()
        observed = self._remote_head(allow_missing=True)
        if self._branch_existed and observed != expected_old_commit:
            return self._retry_once(proposed, reconcile)
        push = self._push()
        if push.returncode == 0:
            return new_commit
        if not _NON_FAST_FORWARD.search(push.stdout + "\n" + push.stderr):
            raise StateGitError("State branch push failed")
        return self._retry_once(proposed, reconcile)

    def _retry_once(
        self,
        proposed: Mapping[str, bytes],
        reconcile: ReconcileCallback,
    ) -> str:
        assert self.branch is not None
        self._validate_remote_urls()
        self._authenticated_git(
            "fetch",
            "--no-tags",
            "origin",
            f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}",
        )
        remote_commit = self._remote_head(allow_missing=False)
        if remote_commit is None:
            raise StateGitError("State branch disappeared during reconciliation")
        self._git("checkout", "-B", self.branch, f"refs/remotes/origin/{self.branch}")
        remote = self._snapshot()
        try:
            result = reconcile(dict(remote), dict(proposed))
            if not isinstance(result, Mapping):
                raise TypeError("invalid reconciliation result")
            updates = list(result.items())
            if any(
                not isinstance(path, str) or not isinstance(value, (bytes, str))
                for path, value in updates
            ):
                raise TypeError("invalid reconciliation update")
            for path, value in updates:
                self._atomic_write(path, value.encode("utf-8") if isinstance(value, str) else value)
        except Exception:  # noqa: BLE001 - sanitize callback, iteration, validation, and writes
            raise StateGitError("State reconciliation failed") from None
        if self._snapshot() == remote:
            return remote_commit
        new_commit = self._commit()
        push = self._push()
        if push.returncode != 0:
            raise StateGitError("State branch push failed after one reconciliation retry")
        return new_commit

    def _commit(self) -> str:
        assert self.branch is not None
        number = self.branch.removeprefix("discussion/")
        self._git("add", "--all")
        result = self._run(("git", "commit", "--message", f"chore: update Discussion {number} state"))
        if result.returncode != 0:
            raise StateGitError("State commit failed")
        return self._head()

    def _head(self) -> str:
        value = self._git("rev-parse", "HEAD").stdout.strip()
        if _COMMIT.fullmatch(value) is None:
            raise StateGitError("State Git returned an invalid commit")
        return value

    def _remote_head(self, *, allow_missing: bool) -> str | None:
        assert self.branch is not None
        result = self._authenticated_remote(
            ("git", "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{self.branch}")
        )
        if result.returncode == 2 and allow_missing:
            return None
        if result.returncode != 0:
            raise StateGitError("State branch lookup failed")
        fields = result.stdout.split()
        if len(fields) != 2 or _COMMIT.fullmatch(fields[0]) is None or fields[1] != f"refs/heads/{self.branch}":
            raise StateGitError("State branch lookup returned an invalid ref")
        return fields[0]

    def _push(self) -> CommandResult:
        assert self.branch is not None
        return self._push_ref(f"HEAD:refs/heads/{self.branch}")

    def _push_ref(self, refspec: str) -> CommandResult:
        return self._authenticated_remote(
            ("git", "push", "--porcelain", _STATE_PUSH_URL, refspec)
        )

    def _authenticated_remote(self, argv: Sequence[str]) -> CommandResult:
        self._validate_remote_urls()
        descriptor, askpass_name = tempfile.mkstemp(prefix="rsi-state-askpass-")
        askpass = Path(askpass_name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "  *Username*) printf '%s\\n' \"$RSI_STATE_GIT_USERNAME\" ;;\n"
                "  *) printf '%s\\n' \"$RSI_STATE_GIT_PASSWORD\" ;;\n"
                "esac\n"
            )
        askpass.chmod(0o700)
        environment = dict(os.environ)
        environment.update(
            {
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_ASKPASS": str(askpass),
                "RSI_STATE_GIT_USERNAME": "x-access-token",
                "RSI_STATE_GIT_PASSWORD": self._token,
            }
        )
        try:
            return run_git_with_retry(argv[1], lambda: self._run(argv, env=environment))
        finally:
            askpass.unlink(missing_ok=True)

    def _authenticated_git(self, *arguments: str) -> CommandResult:
        result = self._authenticated_remote(("git", *arguments))
        if result.returncode != 0:
            raise StateGitError("State Git command failed")
        return result

    def _git(self, *arguments: str) -> CommandResult:
        result = self._run(("git", *arguments))
        if result.returncode != 0:
            raise StateGitError("State Git command failed")
        return result

    def _validate_remote_urls(self) -> None:
        fetch = self._git("remote", "get-url", "--all", "origin")
        push = self._git("remote", "get-url", "--push", "--all", "origin")
        for result in (fetch, push):
            urls = result.stdout.splitlines()
            if not urls or any(url not in _STATE_URLS for url in urls):
                raise StateGitError("State repository has an unexpected remote")

    def _run(self, argv: Sequence[str], *, env: Mapping[str, str] | None = None) -> CommandResult:
        try:
            result = self._runner(argv, cwd=self.root, env=env)
        except subprocess.TimeoutExpired:
            raise GitHubTransientError(operation="git." + argv[1]) from None
        except GitHubTransientError:
            raise
        except Exception:  # noqa: BLE001 - sanitize every injected runner failure
            raise StateGitError("State Git runner failed") from None
        if not isinstance(result, CommandResult):
            raise StateGitError("State Git runner returned an invalid result")
        # Missing config values and absent remote branches are normal lookups.
        expected_codes = {"config": {0, 1}, "ls-remote": {0, 2}}.get(argv[1], {0})
        if result.returncode not in expected_codes:
            details = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            basic_token = base64.b64encode(f"x-access-token:{self._token}".encode()).decode()
            for credential in (self._token, basic_token):
                details = details.replace(credential, "[REDACTED]")
            _LOGGER.error(
                "State Git %s exited with code %s\n%s",
                argv[1], result.returncode, details,
            )
        return result

    def _atomic_write(self, relative_path: str, payload: bytes) -> None:
        target = self._target(relative_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".rsi-state-", dir=target.parent)
        temporary_path = Path(temporary)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, target)
        except BaseException:
            temporary_path.unlink(missing_ok=True)
            raise

    def _target(self, relative_path: str) -> Path:
        if not isinstance(relative_path, str):
            raise TypeError("State path must be relative")
        pure = PurePosixPath(relative_path)
        if pure.is_absolute() or not pure.parts or any(part in {"", ".", "..", ".git"} for part in pure.parts):
            raise ValueError("State path must stay within the repository")
        target = self.root.joinpath(*pure.parts)
        current = self.root
        for part in pure.parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise ValueError("State path cannot traverse a symlink")
        if target.is_symlink():
            raise ValueError("State path cannot replace a symlink")
        return target

    def _snapshot(self) -> dict[str, bytes]:
        result: dict[str, bytes] = {}
        for path in sorted(self.root.rglob("*")):
            relative = path.relative_to(self.root)
            if relative.parts and relative.parts[0] == ".git":
                continue
            if path.is_symlink():
                raise StateGitError("State snapshot contains a symlink")
            if path.is_file():
                result[relative.as_posix()] = path.read_bytes()
        return result
