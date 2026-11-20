"""Minimal Skills-owned intake transport and durable Discussion journal.

Private bodies never enter subprocess arguments or exception messages. Uses the
same retry and proposal authority primitives as the existing Skills controller.
"""
from __future__ import annotations
import json
import re
import subprocess
import time
from automation.github_retry import REQUEST_TIMEOUT_SECONDS, GitHubTransientError, retry_call, transient_http_error
from .proposal import canonical_proposal_hash, parse_review_marker

_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,200}\Z")
_OPERATION = re.compile(r"[a-z][a-z0-9_.-]{1,80}\Z")
_COMMENTS_QUERY = """query($discussionId: ID!, $cursor: String) {
  node(id: $discussionId) { ... on Discussion { id comments(first: 100, after: $cursor) {
    nodes { id url body author { login __typename } createdAt updatedAt }
    pageInfo { hasNextPage endCursor }
  } } }
}"""
_ADD_COMMENT = """mutation($discussionId: ID!, $body: String!) {
  addDiscussionComment(input: {discussionId: $discussionId, body: $body}) {
    comment { id url }
  }
}"""


class GitHubRequestError(RuntimeError):
    def __init__(self, status=None):
        self.status = status
        super().__init__(f"GitHub request failed (status={status or 'unknown'})")


def _gh_once(args, *, runner=None, clock=None):
    """Capture headers for classification; never include arguments/body in errors."""
    runner = runner or subprocess.run
    try:
        result = runner(
            ["gh", *args, "--include"],
            capture_output=True,
            text=True,
            timeout=REQUEST_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise GitHubTransientError(operation="discussion.github") from None
    # A missing gh executable is a setup/configuration error, not a network outage.
    raw = result.stdout.replace("\r\n", "\n")
    status, headers = None, {}
    if raw.startswith("HTTP/"):
        header, separator, raw = raw.partition("\n\n")
        match = re.match(r"HTTP/\S+\s+(\d{3})", header)
        if match:
            status = int(match.group(1))
        for line in header.splitlines()[1:]:
            key, separator, value = line.partition(":")
            if separator:
                headers[key.strip()] = value.strip()
    if status is None:
        match = re.search(r"\(HTTP (\d{3})\)", result.stderr)
        if match:
            status = int(match.group(1))
    error = transient_http_error(
        status or 200, headers, raw, operation="discussion.github", clock=clock
    )
    if error is not None:
        raise error
    if result.returncode:
        transport_terms = (
            "dial tcp",
            "no such host",
            "connection reset",
            "connection refused",
            "i/o timeout",
            "context deadline exceeded",
            "tls handshake timeout",
            "unexpected eof",
            "temporary failure in name resolution",
            "network is unreachable",
            "http2: stream closed",
            "stream error",
        )
        if any(term in result.stderr.casefold() for term in transport_terms):
            raise GitHubTransientError(operation="discussion.github")
        raise GitHubRequestError(status)
    return raw


class GitHubClient:
    def __init__(self, *, call=None, sleep=None, clock=None):
        self.call = call or _gh_once
        self.sleep, self.clock = sleep, clock

    def read(self, args):
        return retry_call(lambda: self.call(args), sleep=self.sleep, clock=self.clock)

    def graphql(self, query, **fields):
        raise NotImplementedError("use the private-file transport")

    def comments(self, discussion_id):
        result, cursor, seen = [], None, set()
        while True:
            node = self.graphql(
                _COMMENTS_QUERY, discussionId=discussion_id, cursor=cursor
            )["node"]
            if not node or node["id"] != discussion_id:
                raise GitHubRequestError(404)
            connection = node["comments"]
            result.extend(connection["nodes"])
            page = connection["pageInfo"]
            if not page["hasNextPage"]:
                return result
            cursor = page["endCursor"]
            if not cursor or cursor in seen:
                raise ValueError("invalid Discussion pagination")
            seen.add(cursor)


def _bot_login(login):
    return login if login.endswith("[bot]") else login + "[bot]"


def _is_bot_author(comment, bot_login):
    author = comment.get("author") or {}
    login = author.get("login") or ""
    return login == _bot_login(bot_login) or (
        author.get("__typename") == "Bot" and _bot_login(login) == _bot_login(bot_login)
    )


def operation_marker(operation, run_id, episode_id):
    if not _OPERATION.fullmatch(operation) or not all(
        _IDENTIFIER.fullmatch(str(value)) for value in (run_id, episode_id)
    ):
        raise ValueError("invalid operation identity")
    return (
        "<!-- rsi-github-operation:"
        + json.dumps(
            {"episode": str(episode_id), "operation": operation, "run": str(run_id)},
            sort_keys=True,
            separators=(",", ":"),
        )
        + " -->"
    )


def ensure_comment(
    client, discussion_id, body, *, operation, run_id, episode_id, bot_login
):
    marker = operation_marker(operation, run_id, episode_id)
    rendered = body.rstrip() + "\n\n" + marker

    def attempt():
        for comment in client.comments(discussion_id):
            if _is_bot_author(comment, bot_login) and comment.get("body", "").endswith(marker):
                return {"id": comment["id"], "url": comment.get("url", "")}
        return client.graphql(_ADD_COMMENT, discussionId=discussion_id, body=rendered)[
            "addDiscussionComment"
        ]["comment"]

    return retry_call(attempt, sleep=client.sleep, clock=client.clock)


def owner_lookup(client, login):
    if (
        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}", login)
        is None
    ):
        raise ValueError("invalid GitHub login")
    try:
        membership = json.loads(
            client.read(["api", f"/orgs/OpenRSI-Foundation/memberships/{login}"])
        )
    except GitHubRequestError as error:
        if error.status == 404:
            return False
        raise
    return (isinstance(membership, dict) and membership.get("state") == "active"
            and membership.get("role") == "admin"
            and isinstance(membership.get("user"), dict)
            and isinstance(membership["user"].get("login"), str)
            and membership["user"]["login"].casefold() == login.casefold())


def find_completed_review(comments, title, body, discussion_id, bot_login):
    reviews = []
    for comment in comments:
        if not _is_bot_author(comment, bot_login):
            continue
        text = comment.get("body", "")
        marker = parse_review_marker(text, discussion_id)
        if (
            marker is not None
            and marker.schema == 2
            and "<!-- rubric-review-status:completed -->" in text
        ):
            reviews.append(
                (
                    comment.get("updatedAt", ""),
                    comment.get("createdAt", ""),
                    comment["id"],
                    marker,
                )
            )
    if not reviews:
        return None
    _, _, comment_id, marker = max(reviews)
    if marker.proposal_sha256 != canonical_proposal_hash(title, body):
        return None
    return {"decision": marker.decision, "review_comment_id": comment_id}


def find_published_repository(comments, discussion_id, bot_login):
    marker = re.compile(
        rf"<!-- rsi-task-bot:discussion={re.escape(discussion_id)};"
        r"kind=publication;version=\d+(?:;trigger=[A-Za-z0-9_-]+)? -->\Z"
    )
    for comment in reversed(comments):
        body = comment.get("body", "").strip()
        if (
            not _is_bot_author(comment, bot_login)
            or body.count("<!-- rsi-task-bot:") != 1
            or marker.search(body) is None
        ):
            continue
        # Publication replies put the repository URL on its own line. Older
        # replies retain the organization's previous name.
        match = re.search(
            r"^https://github\.com/(?:OpenRSI-Foundation|RSI-Index)/"
            r"([A-Za-z0-9_.-]+)$", body, re.MULTILINE
        )
        if match:
            return "https://github.com/OpenRSI-Foundation/" + match.group(1)
    return ""


def dispatch_exists(client, request):
    kind = {"discussion_task_command": "task", "discussion_task_reset": "reset", "discussion_proposal_review": "review"}[
        request["event_type"]
    ]
    payload = request["client_payload"]
    trigger = payload["review_episode"] if kind == "review" else payload["triggering_comment_node_id"]
    suffix = f"#{payload['discussion_number']} {kind}:{trigger}"
    expected = {f"Discussion {suffix}"}
    source = payload.get("source_repository", "OpenRSI-Foundation/OpenRSI-Index")
    if source == "OpenRSI-Foundation/OpenRSI-X":
        # Reconcile both historical X runs and the legacy-host-safe run title.
        expected = {
            f"{prefix} {suffix} origin:OpenRSI-Foundation/OpenRSI-X"
            for prefix in ("Science", "Discussion")
        }
    elif source != "OpenRSI-Foundation/OpenRSI-Index":
        raise ValueError("invalid dispatch source repository")
    workflow = (
        "discussion-task-worker.yml" if kind in {"task", "review"} else "discussion-task-reset.yml"
    )

    page = 1
    while True:
        response = json.loads(
            client.read(
                [
                    "api",
                    f"/repos/OpenRSI-Foundation/RSI-Skills/actions/workflows/{workflow}/runs?event=repository_dispatch&per_page=100&page={page}",
                ]
            )
        )
        runs = response["workflow_runs"]
        if any(
            run.get("display_title") in expected
            and run.get("event") == "repository_dispatch"
            for run in runs
        ):
            return True
        if len(runs) < 100:
            return False
        page += 1



def dispatch_request(client, request):
    payload = request["client_payload"]

    def existing():
        return dispatch_exists(client, request)

    if existing():
        return
    args = [
        "api",
        "--method",
        "POST",
        "/repos/OpenRSI-Foundation/RSI-Skills/dispatches",
        "-f",
        "event_type=" + request["event_type"],
    ]
    for name, value in payload.items():
        args.extend(
            ["-F" if type(value) is int else "-f", f"client_payload[{name}]={value}"]
        )
    try:
        client.call(args)
    except GitHubTransientError as error:
        if error.first_failure_at is None:
            error.first_failure_at = (client.clock or time.time)()
        if error.refresh_credentials or (error.retry_after or 0) > 60:
            raise

        # An accepted dispatch can take time to appear. Poll its stable title,
        # never repeat this uncertain POST inside the same hosted run attempt.
        def observe():
            if not existing():
                raise error

        retry_call(observe, sleep=client.sleep, clock=client.clock)


def render_review_marker(decision, proposal_sha256, discussion_node_id):
    if (decision not in {"Pass", "Reject"}
            or not isinstance(proposal_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", proposal_sha256) is None
            or not isinstance(discussion_node_id, str) or not discussion_node_id):
        raise ValueError("invalid review marker")
    return "<!-- rsi-proposal-review:" + json.dumps({
        "decision": decision, "discussion_node_id": discussion_node_id,
        "proposal_sha256": proposal_sha256, "schema": 2,
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + " -->"


def parse_dispatch_command(body):
    if not isinstance(body, str):
        return None
    text = body.strip()
    if text == "/reset":
        return "reset"
    if text == "/task" or (text.startswith("/task") and len(text) > 5 and text[5].isspace()):
        return "task"
    return None


_UPDATE_COMMENT = """mutation($commentId: ID!, $body: String!) {
  updateDiscussionComment(input: {commentId: $commentId, body: $body}) {
    comment { id url }
  }
}"""


def review_progress(client, discussion_id, body, *, operation, episode_id,
                    bot_login, run_id="x-intake-v1", attempt_id=None):
    """Keep each worker attempt separate; retain episode dispatch/approval markers."""
    stable = operation_marker("intake.review-progress", attempt_id or "x-intake-v1", episode_id)
    marker = operation_marker(operation, run_id, episode_id)

    def attempt():
        comments = client.comments(discussion_id)
        # A retried startup must not retire a newer attempt's running comment.
        if attempt_id:
            for comment in comments:
                old = comment.get("body", "")
                if (_is_bot_author(comment, bot_login) and stable in old.splitlines()
                        and (marker in old.splitlines() or "<!-- rubric-review-status:superseded -->" in old)):
                    return {"id": comment["id"], "url": comment.get("url", "")}
        if attempt_id and operation == "intake.review-running":
            for comment in comments:
                old = comment.get("body", "")
                if not _is_bot_author(comment, bot_login) or stable in old.splitlines():
                    continue
                old_markers = []
                for line in old.splitlines():
                    if not line.startswith("<!-- rsi-github-operation:") or not line.endswith(" -->"):
                        continue
                    try:
                        identity = json.loads(line[len("<!-- rsi-github-operation:"):-len(" -->")])
                    except ValueError:
                        continue
                    if isinstance(identity, dict) and identity.get("operation") == "intake.review-progress":
                        old_markers.append(line)
                # Match General: only an older running review is superseded.
                # Dispatch acknowledgements are historical receipts, not reviews.
                if (not old_markers or "<!-- rubric-review-status:running -->" not in old
                        or any(f"<!-- rubric-review-status:{state} -->" in old
                               for state in ("completed", "failed", "cancelled", "superseded"))):
                    continue
                journals = [line for line in old.splitlines() if line.startswith("<!-- rsi-github-operation:")]
                client.graphql(_UPDATE_COMMENT, commentId=comment["id"], body=
                    "<!-- rubric-review-status:superseded -->\n"
                    "This proposal review was superseded by a newer review request. No decision was recorded.\n\n"
                    + "\n".join(journals))
        for comment in comments:
            old = comment.get("body", "")
            if not _is_bot_author(comment, bot_login) or stable not in old.splitlines():
                continue
            if marker in old.splitlines():
                return {"id": comment["id"], "url": comment.get("url", "")}
            if attempt_id and "<!-- rubric-review-status:superseded -->" in old:
                return {"id": comment["id"], "url": comment.get("url", "")}
            journals = [line for line in old.splitlines()
                        if line.startswith("<!-- rsi-github-operation:")]
            # Worker startup may win the race with dispatch acknowledgement.
            # Preserve its newer visible state, but still record acknowledgement.
            if operation in {"intake.review-accepted", "intake.review-delivery-uncertain"} and (
                    "<!-- rubric-review-status:running -->" in old
                    or "<!-- rubric-review-status:completed -->" in old
                    or "<!-- rubric-review-status:failed -->" in old):
                rendered = marker + "\n" + old
            else:
                rendered = body.rstrip() + "\n\n" + "\n".join(dict.fromkeys([stable, *journals, marker]))
            return client.graphql(_UPDATE_COMMENT, commentId=comment["id"], body=rendered)["updateDiscussionComment"]["comment"]
        rendered = body.rstrip() + "\n\n" + stable + "\n" + marker
        return client.graphql(_ADD_COMMENT, discussionId=discussion_id, body=rendered)["addDiscussionComment"]["comment"]

    return retry_call(attempt, sleep=client.sleep, clock=client.clock)
