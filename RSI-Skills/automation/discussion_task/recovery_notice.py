"""Reconciled X recovery notices, using only existing Skills/App credentials.

The host sends identifiers, not a comment body. Independently verify the actual
Skills run and its X origin before choosing the destination Discussion. No
proposal contents, tokens, exception details, or comment URLs are logged.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys

from automation.github_retry import GitHubTransientError, emit_retry_diagnostic, retry_call
from .github_api import GitHubAPIError, GitHubClient

SKILLS = "OpenRSI-Foundation/RSI-Skills"
SOURCE = "OpenRSI-Foundation/OpenRSI-X"
_TITLE = re.compile(
    r"(?:Science|Discussion) #([1-9][0-9]{0,9}) (task|reset|review):([A-Za-z0-9_-]{1,200})"
    r" origin:OpenRSI-Foundation/OpenRSI-X\Z"
)
_NODE = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")
_BODIES = {
    "retrying": "⏳ GitHub is temporarily unavailable. We are retrying automatically for up to 24 hours. No action is needed.",
    "exhausted": "⚠️ Automatic GitHub recovery reached its 24-hour limit. Your saved progress is kept. Retry the failed workflow run once GitHub is available.",
}
_DISCUSSION = '''query($number:Int!) {
  repository(owner:"OpenRSI-Foundation", name:"OpenRSI-X") {
    nameWithOwner discussion(number:$number) { id number }
  }
}'''
_COMMENTS = '''query($id:ID!, $cursor:String) {
  node(id:$id) { ... on Discussion { id comments(first:100, after:$cursor) {
    nodes { id body author { login __typename } }
    pageInfo { hasNextPage endCursor }
  } } }
}'''
_ADD = '''mutation($id:ID!, $body:String!) {
  addDiscussionComment(input:{discussionId:$id, body:$body}) { comment { id } }
}'''


def _integer(value: str, maximum: int) -> int:
    if not isinstance(value, str) or re.fullmatch(r"[1-9][0-9]{0,18}", value) is None:
        raise ValueError("invalid recovery identifier")
    result = int(value)
    if result > maximum:
        raise ValueError("invalid recovery identifier")
    return result


def verify_run(client, *, source_repository, source_run_id, discussion_number, episode_id, status):
    if source_repository != SKILLS or status not in _BODIES:
        raise ValueError("invalid recovery source or status")
    run_id = _integer(source_run_id, 2**63 - 1)
    number = _integer(discussion_number, 2**31 - 1)
    expected_episode = hashlib.sha256(f"{SKILLS}/{run_id}".encode()).hexdigest()[:24]
    if episode_id != expected_episode:
        raise ValueError("invalid recovery episode")
    run = client._request_json("GET", f"/repos/{SKILLS}/actions/runs/{run_id}")
    if not isinstance(run, dict):
        raise ValueError("invalid recovery run")
    match = _TITLE.fullmatch(str(run.get("display_title", "")))
    if (run.get("id") != run_id or (run.get("repository") or {}).get("full_name") != SKILLS
            or run.get("event") not in {"repository_dispatch", "workflow_dispatch"}
            or match is None or int(match[1]) != number):
        raise ValueError("recovery run does not match X source")
    kind, trigger = match[2], match[3]
    if kind == "review" and re.fullmatch(r"[0-9a-f]{64}", trigger) is None:
        raise ValueError("invalid review episode")
    workflow = "discussion-task-reset.yml" if kind == "reset" else "discussion-task-worker.yml"
    if run.get("path", "").split("@", 1)[0] != ".github/workflows/" + workflow:
        raise ValueError("invalid recovery workflow")
    return number, run_id


def post_notice(run_client, discussion_client, *, bot_login, **request):
    number, run_id = verify_run(run_client, **request)
    if bot_login != "rsi-index-task-dispatcher":
        raise ValueError("unexpected recovery App identity")
    result = discussion_client._graphql(_DISCUSSION, {"number": number})
    repository = result.get("repository") or {}
    discussion = repository.get("discussion") or {}
    node = discussion.get("id")
    if (repository.get("nameWithOwner") != SOURCE or discussion.get("number") != number
            or not isinstance(node, str) or _NODE.fullmatch(node) is None):
        raise ValueError("recovery Discussion was not found")
    marker = "<!-- rsi-github-operation:" + json.dumps({
        "episode": request["episode_id"], "operation": "recovery." + request["status"], "run": str(run_id),
    }, sort_keys=True, separators=(",", ":")) + " -->"

    def reconcile():
        cursor, seen = None, set()
        while True:
            result = discussion_client._graphql(_COMMENTS, {"id": node, "cursor": cursor})
            current = result.get("node") or {}
            if current.get("id") != node:
                raise ValueError("recovery Discussion changed")
            connection = current["comments"]
            for comment in connection["nodes"]:
                author = comment.get("author") or {}
                if (author.get("__typename") == "Bot"
                        and author.get("login", "").removesuffix("[bot]") == bot_login
                        and comment.get("body", "").endswith(marker)):
                    return
            page = connection["pageInfo"]
            if not page["hasNextPage"]:
                break
            cursor = page["endCursor"]
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise ValueError("invalid recovery pagination")
            seen.add(cursor)
        # Mutations have no transport retry: a lost response retries this entire
        # reconciliation, finding the persistent bot marker before posting again.
        discussion_client._graphql(_ADD, {"id": node, "body": _BODIES[request["status"]] + "\n\n" + marker})

    retry_call(reconcile)


def main():
    if os.environ.get("RSI_X_BOT_ENABLED") != "true" or os.environ.get("GITHUB_REPOSITORY") != SKILLS:
        raise ValueError("X recovery notices are disabled")
    post_notice(
        GitHubClient(os.environ["RSI_RECOVERY_RUN_TOKEN"]),
        GitHubClient(os.environ["RSI_RECOVERY_DISCUSSION_TOKEN"]),
        bot_login=os.environ["BOT_LOGIN"],
        source_repository=os.environ["SOURCE_REPOSITORY"],
        source_run_id=os.environ["SOURCE_RUN_ID"],
        discussion_number=os.environ["DISCUSSION_NUMBER"],
        episode_id=os.environ["EPISODE_ID"],
        status=os.environ["RECOVERY_STATUS"],
    )
    print("Recovery notice processed.")


if __name__ == "__main__":
    try:
        main()
    except GitHubTransientError as failure:
        emit_retry_diagnostic(failure)
        raise SystemExit(75) from None
    except (GitHubAPIError, ValueError, KeyError, TypeError):
        print("Recovery notice failed; check configuration or source identity.", file=sys.stderr)
        raise SystemExit(1) from None
