from __future__ import annotations

from .source import SOURCE

import json
import re
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from automation.github_retry import (
    GitHubTransientError, REQUEST_TIMEOUT_SECONDS, retry_call,
    transient_http_error, transport_error,
)

from .models import Approval, DiscussionComment
from .proposal import select_current_approval

API_VERSION = "2026-03-10"
SOURCE_REPOSITORY = SOURCE.repository
SOURCE_CATEGORY = SOURCE.category
_NODE_ID = re.compile(r"[A-Za-z0-9_-]+\Z")
_KIND = re.compile(r"[a-z][a-z0-9_-]*\Z")
_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")
_MAX_DISCUSSION_COMMENT_CHARS = 60_000
_DISCUSSION_COMMENT_PAYLOAD_CHARS = 58_000


class GitHubAPIError(RuntimeError):
    """A GitHub failure containing no response, request, token, or content."""

    def __init__(self, status: int | None, safe_message: str) -> None:
        self.status = status
        self.safe_message = safe_message
        super().__init__(safe_message)


@dataclass(frozen=True)
class HTTPResponse:
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)


class HTTPTransport(Protocol):
    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> HTTPResponse: ...


class _UrllibTransport:
    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> HTTPResponse:
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                return HTTPResponse(response.status, response.read(), dict(response.headers))
        except urllib.error.HTTPError as error:
            return HTTPResponse(error.code, error.read(), dict(error.headers))


@dataclass(frozen=True)
class Discussion:
    repository_id: str
    repository: str
    repository_name: str
    number: int
    node_id: str
    category_id: str
    category_name: str
    title: str
    body: str
    url: str
    author_login: str
    author_id: int


_DISCUSSION_QUERY = """
query DiscussionTaskSource($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    id name nameWithOwner
    discussion(number: $number) {
      id number title body url
      author { login ... on User { databaseId } ... on Bot { databaseId } }
      category { id name }
    }
  }
}
"""

_COMMENTS_QUERY = """
query DiscussionTaskComments($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on Discussion {
      id
      comments(first: 100, after: $cursor) {
        nodes {
          id body createdAt updatedAt viewerCanDelete replyTo { id }
          author { login ... on User { databaseId } ... on Bot { databaseId } }
          replies(first: 100) {
            nodes { id body createdAt updatedAt viewerCanDelete replyTo { id } author { login ... on User { databaseId } ... on Bot { databaseId } } }
            pageInfo { hasNextPage endCursor }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""

_REPLIES_QUERY = """
query DiscussionTaskReplies($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on DiscussionComment {
      id
      replies(first: 100, after: $cursor) {
        nodes { id body createdAt updatedAt viewerCanDelete replyTo { id } author { login ... on User { databaseId } ... on Bot { databaseId } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""

_ADD_REPLY_MUTATION = """
mutation AddDiscussionTaskReply($discussionId: ID!, $body: String!) {
  addDiscussionComment(input: {discussionId: $discussionId, body: $body}) { comment { id } }
}
"""

_UPDATE_REPLY_MUTATION = """
mutation UpdateDiscussionTaskReply($commentId: ID!, $body: String!) {
  updateDiscussionComment(input: {commentId: $commentId, body: $body}) { comment { id } }
}
"""

_DELETE_REPLY_MUTATION = """
mutation DeleteDiscussionTaskReply($commentId: ID!) {
  deleteDiscussionComment(input: {id: $commentId}) { comment { id } }
}
"""

_COMMENT_EXISTS_QUERY = """
query DiscussionTaskCommentExists($commentId: ID!) {
  node(id: $commentId) { ... on DiscussionComment { id viewerCanDelete } }
}
"""


class GitHubClient:
    def __init__(
        self,
        token: str,
        *,
        viewer_login: str | None = None,
        http: HTTPTransport | None = None,
        api_url: str = "https://api.github.com",
    ) -> None:
        if not isinstance(token, str) or not token:
            raise ValueError("a GitHub token is required")
        self._token = token
        self._http = http or _UrllibTransport()
        self._api_url = api_url.rstrip("/")
        if viewer_login is not None and not _valid_nonempty(viewer_login):
            raise ValueError("GitHub viewer login was invalid")
        self._viewer_login = viewer_login
        self._complete_comments: dict[str, tuple[DiscussionComment, ...]] = {}

    @property
    def viewer_login(self) -> str:
        if self._viewer_login is None:
            value = self._request_json("GET", "/user")
            login = value.get("login") if isinstance(value, dict) else None
            if not isinstance(login, str) or not login:
                raise GitHubAPIError(200, "GitHub viewer identity was malformed")
            self._viewer_login = login
        return self._viewer_login

    def fetch_discussion(
        self,
        number: int,
        *,
        expected_node_id: str,
    ) -> Discussion:
        owner, name = SOURCE_REPOSITORY.split("/", 1)
        if type(number) is not int or number <= 0:
            raise ValueError("discussion number must be a positive integer")
        if not _valid_nonempty(expected_node_id):
            raise ValueError("expected Discussion metadata is required")
        result = self._graphql(
            _DISCUSSION_QUERY,
            {"owner": owner, "name": name, "number": number},
        )
        try:
            fetched_repository = result["repository"]
            discussion = fetched_repository["discussion"]
            category = discussion["category"]
            author = discussion["author"]
            fetched = Discussion(
                repository_id=_string(fetched_repository["id"]),
                repository=_string(fetched_repository["nameWithOwner"]),
                repository_name=_string(fetched_repository["name"]),
                number=_integer(discussion["number"]),
                node_id=_string(discussion["id"]),
                category_id=_string(category["id"]),
                category_name=_string(category["name"]),
                title=_string_allow_empty(discussion["title"]),
                body=_string_allow_empty(discussion["body"]),
                url=_string(discussion["url"]),
                author_login=_string(author["login"]),
                author_id=_integer(author["databaseId"]),
            )
        except (KeyError, TypeError, ValueError):
            raise GitHubAPIError(200, "GitHub Discussion metadata was malformed") from None
        if (
            fetched.repository != SOURCE_REPOSITORY
            or fetched.repository_name != name
            or fetched.number != number
            or fetched.node_id != expected_node_id
            or fetched.category_name != SOURCE_CATEGORY
            or fetched.url != f"https://github.com/{SOURCE_REPOSITORY}/discussions/{number}"
        ):
            raise GitHubAPIError(200, "GitHub Discussion metadata did not match dispatch")
        return fetched

    def fetch_all_comments(
        self,
        discussion: Discussion,
        *,
        triggering_node_id: str,
        allow_missing_trigger: bool = False,
    ) -> tuple[DiscussionComment, ...]:
        if (
            not _valid_nonempty(triggering_node_id)
            or type(allow_missing_trigger) is not bool
        ):
            raise ValueError("triggering node ID is required")
        comments: list[DiscussionComment] = []
        seen: set[str] = set()
        top_cursors: set[str] = set()
        cursor: str | None = None
        while True:
            result = self._graphql(_COMMENTS_QUERY, {"id": discussion.node_id, "cursor": cursor})
            node = _mapping(result.get("node"), "GitHub Discussion comments were malformed")
            if node.get("id") != discussion.node_id:
                raise GitHubAPIError(200, "GitHub Discussion comments did not match the Discussion")
            connection = _connection(node.get("comments"))
            for raw_top in connection[0]:
                top = _mapping(raw_top, "GitHub Discussion comments were malformed")
                _append_comment(comments, seen, top)
                replies = _connection(top.get("replies"))
                for raw_reply in replies[0]:
                    _append_comment(comments, seen, _mapping(raw_reply, "GitHub Discussion replies were malformed"))
                reply_cursor = replies[2]
                reply_cursors: set[str] = set()
                while replies[1]:
                    assert reply_cursor is not None
                    if reply_cursor in reply_cursors:
                        raise GitHubAPIError(200, "GitHub pagination cursor did not advance")
                    reply_cursors.add(reply_cursor)
                    reply_result = self._graphql(
                        _REPLIES_QUERY,
                        {"id": _string(top.get("id")), "cursor": reply_cursor},
                    )
                    reply_node = _mapping(reply_result.get("node"), "GitHub Discussion replies were malformed")
                    if reply_node.get("id") != top.get("id"):
                        raise GitHubAPIError(200, "GitHub Discussion replies did not match their comment")
                    replies = _connection(reply_node.get("replies"))
                    for raw_reply in replies[0]:
                        _append_comment(
                            comments,
                            seen,
                            _mapping(raw_reply, "GitHub Discussion replies were malformed"),
                        )
                    reply_cursor = replies[2]
            if not connection[1]:
                break
            cursor = connection[2]
            assert cursor is not None
            if cursor in top_cursors:
                raise GitHubAPIError(200, "GitHub pagination cursor did not advance")
            top_cursors.add(cursor)
        comments.sort(key=lambda item: (item.created_at, item.node_id))
        trigger = next((item for item in comments if item.node_id == triggering_node_id), None)
        if trigger is None and not allow_missing_trigger:
            raise GitHubAPIError(200, "triggering comment was not found in the Discussion")
        completed = tuple(comments)
        self._complete_comments[discussion.node_id] = completed
        return completed

    def fetch_organization_owners(
        self, organization: str
    ) -> frozenset[tuple[str, int]]:
        if not isinstance(organization, str) or _OWNER.fullmatch(organization) is None:
            raise ValueError("organization login was invalid")
        owners: set[tuple[str, int]] = set()
        seen_logins: set[str] = set()
        seen_ids: set[int] = set()
        for page in range(1, 1001):
            value = self._request_json(
                "GET",
                f"/orgs/{organization}/members?role=admin&per_page=100&page={page}",
            )
            if not isinstance(value, list):
                raise GitHubAPIError(200, "GitHub organization owners were malformed")
            for raw_actor in value:
                try:
                    actor = _mapping(
                        raw_actor, "GitHub organization owners were malformed"
                    )
                    login = _string(actor["login"])
                    database_id = _integer(actor["id"])
                except (KeyError, TypeError, ValueError):
                    raise GitHubAPIError(
                        200, "GitHub organization owners were malformed"
                    ) from None
                normalized = login.casefold()
                if normalized in seen_logins or database_id in seen_ids:
                    raise GitHubAPIError(
                        200, "GitHub organization owners were malformed"
                    )
                seen_logins.add(normalized)
                seen_ids.add(database_id)
                owners.add((login, database_id))
            if len(value) < 100:
                return frozenset(owners)
        raise GitHubAPIError(200, "GitHub organization owners pagination was invalid")

    def find_current_approval(
        self,
        discussion: Discussion,
        comments: Sequence[DiscussionComment],
    ) -> Approval | None:
        complete = self._complete_comments.get(discussion.node_id)
        if complete is None or tuple(comments) != complete:
            raise GitHubAPIError(200, "approval selection requires the complete fetched comment history")
        return select_current_approval(
            comments,
            self.viewer_login,
            discussion.title,
            discussion.body,
            discussion.node_id,
        )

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
        current = comments
        uncertain = False

        def attempt() -> str:
            nonlocal current, uncertain
            if uncertain:
                current = self._fetch_reply_comments(discussion_node_id)
            try:
                return self._upsert_task_reply_once(
                    discussion_node_id, current, kind=kind, version=version,
                    triggering_comment_node_id=triggering_comment_node_id, body=body,
                )
            except GitHubTransientError:
                uncertain = True
                raise

        return retry_call(attempt)

    def _fetch_reply_comments(self, discussion_node_id: str) -> tuple[DiscussionComment, ...]:
        comments: list[DiscussionComment] = []
        seen: set[str] = set()
        cursors: set[str] = set()
        cursor = None
        while True:
            value = self._graphql(_COMMENTS_QUERY, {"id": discussion_node_id, "cursor": cursor})
            node = _mapping(value.get("node"), "GitHub reply lookup was malformed")
            if node.get("id") != discussion_node_id:
                raise GitHubAPIError(200, "GitHub reply lookup did not match Discussion")
            nodes, has_next, next_cursor = _connection(node.get("comments"))
            for raw in nodes:
                _append_comment(comments, seen, _mapping(raw, "GitHub reply lookup was malformed"))
            if not has_next:
                return tuple(comments)
            cursor = next_cursor
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise GitHubAPIError(200, "GitHub reply pagination was invalid")
            cursors.add(cursor)

    def _upsert_task_reply_once(
        self,
        discussion_node_id: str,
        comments: Sequence[DiscussionComment],
        *,
        kind: str,
        version: int,
        triggering_comment_node_id: str | None,
        body: str,
    ) -> str:
        marker = task_reply_marker(
            discussion_node_id,
            kind,
            version,
            triggering_comment_node_id=triggering_comment_node_id,
        )
        if not isinstance(body, str) or not body.strip():
            raise ValueError("reply body must be nonempty")
        marker_count = body.count("<!-- rsi-task-bot:")
        if marker_count == 1 and body.rstrip().endswith(marker):
            rendered = body.rstrip()
        else:
            raise ValueError("reply body must contain the exact scoped marker")
        viewer = self.viewer_login
        trigger = (
            ""
            if triggering_comment_node_id is None
            else f";trigger={re.escape(triggering_comment_node_id)}"
        )
        part_marker = re.compile(
            rf"<!-- rsi-task-bot:discussion={re.escape(discussion_node_id)};"
            rf"kind={re.escape(kind)}_part_[1-9][0-9]*_of_[1-9][0-9]*;"
            rf"version={version}{trigger} -->\Z"
        )
        old_parts = [
            item
            for item in comments
            if item.author_login == viewer
            and item.body.count("<!-- rsi-task-bot:") == 1
            and part_marker.search(item.body.rstrip()) is not None
        ]
        if len(rendered) > _MAX_DISCUSSION_COMMENT_CHARS:
            message = rendered[: -len(marker)].rstrip()
            parts = tuple(
                message[offset : offset + _DISCUSSION_COMMENT_PAYLOAD_CHARS]
                for offset in range(0, len(message), _DISCUSSION_COMMENT_PAYLOAD_CHARS)
            )
            if not parts:
                raise ValueError("reply body must be nonempty")
            reply_id = ""
            total = len(parts)
            desired_markers: set[str] = set()
            for index, part in enumerate(parts, start=1):
                part_kind = f"{kind}_part_{index}_of_{total}"
                part_marker = task_reply_marker(
                    discussion_node_id,
                    part_kind,
                    version,
                    triggering_comment_node_id=triggering_comment_node_id,
                )
                desired_markers.add(part_marker)
                reply_id = self._upsert_task_reply_once(
                    discussion_node_id,
                    comments,
                    kind=part_kind,
                    version=version,
                    triggering_comment_node_id=triggering_comment_node_id,
                    body=f"Part {index}/{total}\n\n{part}\n\n{part_marker}",
                )
            stale = [
                item
                for item in old_parts
                if not any(item.body.rstrip().endswith(item_marker) for item_marker in desired_markers)
            ]
            stale.extend(
                item
                for item in comments
                if item.author_login == viewer
                and item.body.count(marker) == 1
                and item.body.count("<!-- rsi-task-bot:") == 1
            )
            self._delete_replies(stale)
            return reply_id
        eligible = [
            item
            for item in comments
            if item.author_login == viewer
            and item.body.count(marker) == 1
            and item.body.count("<!-- rsi-task-bot:") == 1
        ]
        identical = [item for item in eligible if item.body.rstrip() == rendered]
        if identical:
            self._delete_replies(old_parts)
            return max(identical, key=lambda item: (item.created_at, item.node_id)).node_id
        if kind == "progress":
            result = self._graphql(
                _ADD_REPLY_MUTATION,
                {"discussionId": discussion_node_id, "body": rendered},
            )
            mutation = "addDiscussionComment"
        elif eligible:
            target = max(eligible, key=lambda item: (item.created_at, item.node_id))
            result = self._graphql(
                _UPDATE_REPLY_MUTATION,
                {"commentId": target.node_id, "body": rendered},
            )
            mutation = "updateDiscussionComment"
        else:
            result = self._graphql(
                _ADD_REPLY_MUTATION,
                {"discussionId": discussion_node_id, "body": rendered},
            )
            mutation = "addDiscussionComment"
        try:
            node_id = result[mutation]["comment"]["id"]
        except (KeyError, TypeError):
            raise GitHubAPIError(200, "GitHub Discussion reply response was malformed") from None
        self._delete_replies(old_parts)
        return _string(node_id)

    def _delete_replies(self, comments: Sequence[DiscussionComment]) -> None:
        for target in sorted(comments, key=lambda item: (item.created_at, item.node_id)):
            self._delete_comment(target.node_id)

    def _delete_comment(self, node_id: str) -> None:
        uncertain = False

        def attempt() -> None:
            nonlocal uncertain
            if uncertain:
                observed = self._graphql(_COMMENT_EXISTS_QUERY, {"commentId": node_id})
                if "node" not in observed:
                    raise GitHubAPIError(200, "GitHub Discussion lookup was malformed")
                if observed["node"] is None:
                    return
                node = observed["node"]
                if not isinstance(node, dict) or node.get("id") != node_id or node.get("viewerCanDelete") is not True:
                    raise GitHubAPIError(403, "GitHub App cannot delete Discussion reply")
            try:
                deleted = self._graphql(_DELETE_REPLY_MUTATION, {"commentId": node_id})
            except GitHubTransientError:
                uncertain = True
                raise
            try:
                deleted_id = deleted["deleteDiscussionComment"]["comment"]["id"]
            except (KeyError, TypeError):
                raise GitHubAPIError(200, "GitHub Discussion delete response was malformed") from None
            if _string(deleted_id) != node_id:
                raise GitHubAPIError(200, "GitHub Discussion delete response did not match")

        retry_call(attempt)

    def delete_discussion_comments(
        self,
        comments: Sequence[DiscussionComment],
    ) -> tuple[str, ...]:
        targets = tuple(comments)
        node_ids = tuple(item.node_id for item in targets)
        if len(set(node_ids)) != len(node_ids):
            raise ValueError("reset comments must be unique")
        if any(not item.viewer_can_delete for item in targets):
            raise GitHubAPIError(
                403,
                "GitHub App cannot delete every reset comment",
            )
        for target in targets:
            self._delete_comment(target.node_id)
        return node_ids

    def _graphql(self, query: str, variables: dict[str, object]) -> dict[str, Any]:
        value = self._request_json(
            "POST",
            "/graphql",
            {"query": query, "variables": variables},
            retry=query.lstrip().startswith("query") or query == _UPDATE_REPLY_MUTATION,
        )
        if not isinstance(value, dict):
            raise GitHubAPIError(200, "GitHub GraphQL response was malformed")
        if value.get("errors"):
            raise GitHubAPIError(200, "GitHub GraphQL request failed")
        data = value.get("data")
        if not isinstance(data, dict):
            raise GitHubAPIError(200, "GitHub GraphQL response was malformed")
        return data

    def _request_json(
        self,
        method: str,
        path: str,
        value: dict[str, object] | None = None,
        *,
        retry: bool = True,
    ) -> Any:
        operation = "github.graphql.read" if path == "/graphql" and value and str(value.get("query", "")).lstrip().startswith("query") else (
            "github.graphql.write" if path == "/graphql" else "github.rest." + method.lower()
        )

        def request() -> Any:
            return self._request_json_once(method, path, value, operation=operation)

        return retry_call(request) if retry else request()

    def _request_json_once(
        self, method: str, path: str, value: dict[str, object] | None, *, operation: str,
    ) -> Any:
        body = None if value is None else json.dumps(value, separators=(",", ":")).encode()
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + self._token,
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "rsi-discussion-task-worker",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = self._http.request(
                method=method,
                url=self._api_url + path,
                headers=headers,
                body=body,
            )
        except Exception as error:  # noqa: BLE001 - sanitize every injected transport failure
            transient = transport_error(error, operation=operation)
            if transient is not None:
                raise transient from None
            raise GitHubAPIError(None, "GitHub request could not be completed") from None
        if not isinstance(response, HTTPResponse):
            raise GitHubAPIError(None, "GitHub transport returned an invalid response")
        if type(response.status) is not int:
            raise GitHubAPIError(None, "GitHub transport returned an invalid status")
        transient = transient_http_error(response.status, response.headers, response.body, operation=operation)
        if transient is not None:
            raise transient
        if response.status < 200 or response.status >= 300:
            raise GitHubAPIError(response.status, "GitHub API request failed")
        try:
            return json.loads(response.body)
        except (TypeError, UnicodeDecodeError, json.JSONDecodeError):
            raise GitHubAPIError(response.status, "GitHub API response was malformed") from None


def task_reply_marker(
    discussion_node_id: str,
    kind: str,
    version: int,
    *,
    triggering_comment_node_id: str | None = None,
) -> str:
    if not isinstance(discussion_node_id, str) or _NODE_ID.fullmatch(discussion_node_id) is None:
        raise ValueError("invalid Discussion node ID")
    if not isinstance(kind, str) or _KIND.fullmatch(kind) is None:
        raise ValueError("invalid reply kind")
    if type(version) is not int or version < 0:
        raise ValueError("reply version must be a nonnegative integer")
    trigger = ""
    if triggering_comment_node_id is not None:
        if (
            not isinstance(triggering_comment_node_id, str)
            or _NODE_ID.fullmatch(triggering_comment_node_id) is None
        ):
            raise ValueError("invalid triggering comment node ID")
        trigger = f";trigger={triggering_comment_node_id}"
    return (
        f"<!-- rsi-task-bot:discussion={discussion_node_id};kind={kind};"
        f"version={version}{trigger} -->"
    )


def _valid_nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _string(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("expected nonempty string")
    return value


def _string_allow_empty(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("expected string")
    return value


def _integer(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("expected positive integer")
    return value


def _mapping(value: object, message: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise GitHubAPIError(200, message)
    return value


def _connection(value: object) -> tuple[list[object], bool, str | None]:
    item = _mapping(value, "GitHub pagination response was malformed")
    nodes = item.get("nodes")
    page_info = item.get("pageInfo")
    if not isinstance(nodes, list) or not isinstance(page_info, dict):
        raise GitHubAPIError(200, "GitHub pagination response was malformed")
    has_next = page_info.get("hasNextPage")
    cursor = page_info.get("endCursor")
    if type(has_next) is not bool or (cursor is not None and not isinstance(cursor, str)):
        raise GitHubAPIError(200, "GitHub pagination response was malformed")
    if has_next and not cursor:
        raise GitHubAPIError(200, "GitHub pagination response was malformed")
    return nodes, has_next, cursor


def _append_comment(
    result: list[DiscussionComment],
    seen: set[str],
    value: dict[str, Any],
) -> None:
    try:
        author = value["author"]
        reply_to = value["replyTo"]
        if reply_to is not None:
            reply_to = _string(_mapping(reply_to, "GitHub Discussion comment was malformed")["id"])
        viewer_can_delete = value["viewerCanDelete"]
        if type(viewer_can_delete) is not bool:
            raise TypeError("invalid delete authority")
        item = DiscussionComment(
            node_id=_string(value["id"]),
            body=_string_allow_empty(value["body"]),
            author_login=_string(author["login"]),
            author_id=_integer(author["databaseId"]),
            created_at=_string(value["createdAt"]),
            updated_at=_string(value["updatedAt"]),
            reply_to_node_id=reply_to,
            viewer_can_delete=viewer_can_delete,
        )
    except (KeyError, TypeError, ValueError):
        raise GitHubAPIError(200, "GitHub Discussion comment was malformed") from None
    if item.node_id in seen:
        raise GitHubAPIError(200, "GitHub Discussion comment pagination contained a duplicate")
    seen.add(item.node_id)
    result.append(item)
