"""Small workflow GitHub operations with the common bounded retry signal."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

from automation.github_retry import (
    GitHubTransientError, emit_retry_diagnostic, retry_call,
    transient_http_error, transport_error,
)
from .github_api import API_VERSION, HTTPResponse, _UrllibTransport


def _request(method: str, path: str, token: str, *, http=None) -> bytes:
    if not token:
        raise RuntimeError("GitHub operation token was unavailable")
    transport = http or _UrllibTransport()
    operation = "github.token.revoke" if method == "DELETE" else "github.public.commit"

    def request():
        try:
            response = transport.request(
                method=method, url="https://api.github.com" + path,
                headers={"Accept": "application/vnd.github+json", "Authorization": "Bearer " + token, "X-GitHub-Api-Version": API_VERSION},
                body=None,
            )
        except Exception as error:
            transient = transport_error(error, operation=operation)
            if transient is not None:
                raise transient from None
            raise RuntimeError("GitHub operation failed") from None
        if not isinstance(response, HTTPResponse):
            raise RuntimeError("GitHub operation response was invalid")
        # A previously minted token can expire or be revoked before a lost
        # DELETE response is reconciled. It no longer needs cleanup.
        if method == "DELETE" and response.status in {204, 401}:
            return b""
        transient = transient_http_error(response.status, response.headers, response.body, operation=operation)
        if transient is not None:
            raise transient
        if response.status != 200:
            raise RuntimeError("GitHub operation failed")
        return response.body

    return retry_call(request)


def public_commit(token: str, *, http=None) -> str:
    value = json.loads(_request("GET", "/repos/OpenRSI-Foundation/OpenRSI-Index/git/ref/heads/main", token, http=http))
    commit = value.get("object", {}).get("sha") if isinstance(value, dict) else None
    if not isinstance(commit, str) or re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise RuntimeError("GitHub Public revision response was invalid")
    return commit


def revoke_token(token: str, *, http=None) -> None:
    _request("DELETE", "/installation/token", token, http=http)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("public-commit", "revoke-token"))
    parser.add_argument("--token-env", default="GH_TOKEN")
    args = parser.parse_args()
    try:
        token = os.environ[args.token_env]
        if args.command == "public-commit":
            print(public_commit(token))
        else:
            revoke_token(token)
        return 0
    except GitHubTransientError as error:
        emit_retry_diagnostic(error)
        return 75
    except (KeyError, RuntimeError, ValueError, TypeError):
        print("github-operation: operation failed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
