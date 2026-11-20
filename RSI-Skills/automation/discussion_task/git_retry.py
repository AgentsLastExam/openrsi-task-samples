"""Short retries for Git transport failures, not local edits or ref conflicts."""

from __future__ import annotations

import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from typing import Protocol, TypeVar

from automation.github_retry import (
    GitHubTransientError, REQUEST_TIMEOUT_SECONDS, emit_retry_diagnostic, retry_call,
)

_REMOTE_OPERATIONS = frozenset({"fetch", "ls-remote", "push"})
_REF_REJECTION = re.compile(
    r"non-fast-forward|fetch first|stale info|\[remote rejected\]|hook declined",
    re.IGNORECASE,
)
_TRANSIENT = re.compile(
    r"(?:HTTP(?:/\S+)? |returned error: )(?:408|429|5\d\d)\b|"
    r"rate limit exceeded|secondary rate limit|"
    r"could not resolve (?:host|proxy)|failed to connect|couldn't connect|"
    r"connection (?:reset|refused|timed out|closed)|network is unreachable|"
    r"operation timed out|timeout was reached|empty reply from server|"
    r"RPC failed|remote end hung up|early EOF|unexpected disconnect|"
    r"SSL_ERROR_SYSCALL|SSL connection timeout|TLS connection was non-properly terminated",
    re.IGNORECASE,
)


# GitHub can answer "Repository not found" for a short time after a new App
# installation token is issued (Discussion #297 failed its State push 0.6 s after
# minting the token that had read the same repository an hour earlier). The same
# command is repeated a few times; a repository that is really missing or not
# granted still fails, now about seven seconds later, and is never reported as a
# transient failure that recovery would rerun.
_NOT_FOUND = re.compile(r"Repository not found|repository '[^']*' not found", re.IGNORECASE)
NOT_FOUND_DELAYS = (1.0, 2.0, 4.0)


class GitResult(Protocol):
    @property
    def returncode(self) -> int: ...

    @property
    def stdout(self) -> str: ...

    @property
    def stderr(self) -> str: ...


Result = TypeVar("Result", bound=GitResult)


def run_git_with_retry(operation: str, run: Callable[[], Result]) -> Result:
    """Repeat only the same network command; callers retain commits and credentials.

    Normal pushes stay normal pushes: Git checks the advertised remote ref on
    each attempt. A lost successful response becomes an up-to-date push, while
    a competing update is left to the caller's existing reconciliation flow.
    """
    if operation not in _REMOTE_OPERATIONS:
        return run()

    def attempt() -> Result:
        try:
            result = run()
        except subprocess.TimeoutExpired:
            raise GitHubTransientError(operation="git." + operation) from None
        details = result.stdout + "\n" + result.stderr
        status_match = re.search(r"(?:HTTP(?:/\S+)? |returned error: )(\d{3})\b", details, re.IGNORECASE)
        status = int(status_match.group(1)) if status_match else None
        rate_limited = re.search(r"rate limit exceeded|secondary rate limit", details, re.IGNORECASE)
        if (
            result.returncode == 0
            or (operation == "ls-remote" and result.returncode == 2)
            or _REF_REJECTION.search(details)
        ):
            return result
        if re.search(r"token (?:has )?expired|expired token", details, re.IGNORECASE):
            raise GitHubTransientError(status, operation="git." + operation, refresh_credentials=True)
        if (status is not None and 400 <= status < 500 and status not in {408, 429} and not (status == 403 and rate_limited)) or not _TRANSIENT.search(details):
            return result
        raise GitHubTransientError(
            status,
            operation="git." + operation,
        )

    def call() -> Result:
        try:
            return retry_call(attempt)
        except GitHubTransientError as error:
            # StateRepository is also invoked by inline workflow Python, outside
            # the controller CLI. Keep that failure discoverable before rethrowing.
            emit_retry_diagnostic(error)
            raise

    result = call()
    for delay in NOT_FOUND_DELAYS:
        if result.returncode == 0 or not _NOT_FOUND.search(result.stdout + "\n" + result.stderr):
            break
        time.sleep(delay)
        result = call()
    return result


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or arguments[0] not in _REMOTE_OPERATIONS:
        raise SystemExit("usage: python3 -m automation.discussion_task.git_retry {fetch|ls-remote|push} ...")

    def run() -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["git", *arguments], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=False,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        return result

    try:
        return run_git_with_retry(arguments[0], run).returncode
    except GitHubTransientError:
        return 75


if __name__ == "__main__":
    raise SystemExit(main())
