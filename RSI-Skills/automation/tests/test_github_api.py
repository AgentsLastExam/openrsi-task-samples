from __future__ import annotations

import json
from typing import Any

import pytest

import automation.discussion_task.render as render_module
from automation.discussion_task.github_api import (
    GitHubAPIError,
    GitHubClient,
    HTTPResponse,
    task_reply_marker,
)
from automation.discussion_task.models import Approval, DiscussionComment
from automation.discussion_task.proposal import canonical_proposal_hash
from automation.discussion_task.render import (
    PublicReplyError,
    render_assumption_review,
    render_blocked,
    render_internal_blocked,
    render_progress,
    render_publication,
    render_reconfirm_required,
    render_stale_proposal,
    render_status,
)

TOKEN = "github_pat_never-log-this"
DISCUSSION_BODY = "full private-looking Discussion body that must never reach an error"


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
            {"method": method, "url": url, "headers": headers, "json": json.loads(body) if body else None}
        )
        return self.responses.pop(0)


class RaisingHTTP:
    def request(self, **_: object) -> HTTPResponse:
        raise RuntimeError(TOKEN + DISCUSSION_BODY)


class RaisingGitHubErrorHTTP:
    def request(self, **_: object) -> HTTPResponse:
        raise GitHubAPIError(599, TOKEN + DISCUSSION_BODY)


def response(value: object, status: int = 200) -> HTTPResponse:
    return HTTPResponse(status=status, body=json.dumps(value).encode())


def author(login: str, database_id: int) -> dict[str, object]:
    return {"login": login, "databaseId": database_id}


def comment(
    node_id: str,
    body: str,
    *,
    login: str = "author",
    database_id: int = 42,
    created_at: str = "2026-08-25T00:00:00Z",
) -> dict[str, object]:
    return {
        "id": node_id,
        "body": body,
        "author": author(login, database_id),
        "createdAt": created_at,
        "updatedAt": created_at,
        "replyTo": None,
        "viewerCanDelete": True,
    }


def discussion_payload(**changes: object) -> dict[str, object]:
    discussion: dict[str, object] = {
        "id": "D_kw128",
        "number": 128,
        "title": "Current title",
        "body": DISCUSSION_BODY,
        "url": "https://github.com/OpenRSI-Foundation/OpenRSI-Index/discussions/128",
        "author": author("author", 42),
        "category": {"id": "DIC_task", "name": "Task Ideas"},
    }
    discussion.update(changes)
    return {
        "data": {
            "repository": {
                "id": "R_public",
                "name": "OpenRSI-Index",
                "nameWithOwner": "OpenRSI-Foundation/OpenRSI-Index",
                "discussion": discussion,
            }
        }
    }


def review_marker(*, discussion_id: str = "D_kw128") -> str:
    return (
        '<!-- rsi-proposal-review:{"schema":1,"decision":"Strong Accept",'
        '"proposal_sha256":"'
        + canonical_proposal_hash("Current title", DISCUSSION_BODY)
        + '","discussion_node_id":"'
        + discussion_id
        + '"} -->'
    )


def graphql_comments_page(
    nodes: list[dict[str, object]], *, has_next: bool, cursor: str | None
) -> dict[str, object]:
    return {
        "data": {
            "node": {
                "id": "D_kw128",
                "comments": {
                    "nodes": nodes,
                    "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                },
            }
        }
    }


def with_replies(
    value: dict[str, object], nodes: list[dict[str, object]], *, has_next: bool, cursor: str | None
) -> dict[str, object]:
    return value | {
        "replies": {
            "nodes": nodes,
            "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
        }
    }


def test_fetches_authoritative_discussion_and_every_comment_and_reply_page() -> None:
    top_one = with_replies(
        comment("DC_top", "/task", created_at="2026-08-25T00:02:00Z"),
        [comment("DC_reply_1", "ordinary", created_at="2026-08-25T00:03:00Z")],
        has_next=True,
        cursor="reply-cursor-1",
    )
    bot_review = with_replies(
        comment(
            "DC_review",
            review_marker(),
            login="review-bot",
            database_id=100,
            created_at="2026-08-25T00:01:00Z",
        ),
        [],
        has_next=False,
        cursor=None,
    )
    trigger = comment("DC_trigger", "/task use meters", created_at="2026-08-25T00:04:00Z")
    http = FakeHTTP(
        [
            response(discussion_payload()),
            response(graphql_comments_page([top_one], has_next=True, cursor="top-cursor-1")),
            response(
                {
                    "data": {
                        "node": {
                            "id": "DC_top",
                            "replies": {
                                "nodes": [trigger],
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                            },
                        }
                    }
                }
            ),
            response(graphql_comments_page([bot_review], has_next=False, cursor=None)),
        ]
    )
    client = GitHubClient(
        TOKEN,
        viewer_login="review-bot",
        http=http,
        api_url="https://api.github.test",
    )

    assert client.viewer_login == "review-bot"
    discussion = client.fetch_discussion(128, expected_node_id="D_kw128")
    comments = client.fetch_all_comments(discussion, triggering_node_id="DC_trigger")

    assert discussion.repository == "OpenRSI-Foundation/OpenRSI-Index"
    assert discussion.repository_name == "OpenRSI-Index"
    assert discussion.number == 128
    assert discussion.node_id == "D_kw128"
    assert discussion.category_id == "DIC_task"
    assert [item.node_id for item in comments] == ["DC_review", "DC_top", "DC_reply_1", "DC_trigger"]
    assert client.find_current_approval(discussion, comments) == Approval(
        canonical_proposal_hash("Current title", DISCUSSION_BODY), "Strong Accept", "DC_review"
    )
    assert all(
        request["headers"]["X-GitHub-Api-Version"] == "2026-03-10" for request in http.requests
    )
    graphql_requests = [request for request in http.requests if request["url"].endswith("/graphql")]
    assert graphql_requests[0]["json"]["variables"] == {
        "owner": "OpenRSI-Foundation",
        "name": "OpenRSI-Index",
        "number": 128,
    }
    assert [request["json"]["variables"].get("cursor") for request in graphql_requests[1:]] == [
        None,
        "reply-cursor-1",
        "top-cursor-1",
    ]


def test_fetched_comments_include_reply_parent_and_app_delete_authority() -> None:
    reply = comment(
        "DC_reset",
        "/reset",
        created_at="2026-08-25T00:01:00Z",
    ) | {"replyTo": {"id": "DC_top"}}
    top = with_replies(
        comment("DC_top", "/task"),
        [reply],
        has_next=False,
        cursor=None,
    )
    http = FakeHTTP(
        [
            response(discussion_payload()),
            response(graphql_comments_page([top], has_next=False, cursor=None)),
        ]
    )
    client = GitHubClient(TOKEN, http=http)
    discussion = client.fetch_discussion(128, expected_node_id="D_kw128")

    comments = client.fetch_all_comments(
        discussion,
        triggering_node_id="DC_reset",
    )

    by_id = {item.node_id: item for item in comments}
    assert by_id["DC_top"].reply_to_node_id is None
    assert by_id["DC_reset"].reply_to_node_id == "DC_top"
    assert all(item.viewer_can_delete is True for item in comments)
    query = http.requests[1]["json"]["query"]
    assert "replyTo { id }" in query
    assert "viewerCanDelete" in query


@pytest.mark.parametrize(
    "payload",
    [
        discussion_payload(),
        discussion_payload(number=129),
        discussion_payload(id="D_other"),
        discussion_payload(category={"id": "DIC_other", "name": "General"}),
        discussion_payload(url="https://github.com/OpenRSI-Foundation/other/discussions/128"),
    ],
)
def test_dispatch_identifiers_are_only_hints_and_mismatches_fail_closed(payload: dict[str, object]) -> None:
    if payload == discussion_payload():
        payload = {
            "data": {
                "repository": dict(
                    payload["data"]["repository"], name="other", nameWithOwner="OpenRSI-Foundation/other"
                )
            }
        }
    client = GitHubClient(TOKEN, http=FakeHTTP([response(payload)]))
    with pytest.raises(GitHubAPIError, match="metadata did not match dispatch"):
        client.fetch_discussion(128, expected_node_id="D_kw128")


def test_trigger_must_exist_but_owner_authorization_is_left_to_the_controller() -> None:
    page = graphql_comments_page(
        [
            with_replies(
                comment("DC_trigger", "/task", login="author", database_id=99),
                [],
                has_next=False,
                cursor=None,
            )
        ],
        has_next=False,
        cursor=None,
    )
    client = GitHubClient(TOKEN, http=FakeHTTP([response(discussion_payload()), response(page)]))
    discussion = client.fetch_discussion(128, expected_node_id="D_kw128")
    comments = client.fetch_all_comments(discussion, triggering_node_id="DC_trigger")

    assert comments[0].author_login == "author"
    assert comments[0].author_id == 99


def test_publication_history_fetch_can_allow_only_its_old_trigger_to_be_absent() -> None:
    page = graphql_comments_page(
        [
            with_replies(
                comment("DC_fresh", "/task", login="author", database_id=99),
                [],
                has_next=False,
                cursor=None,
            )
        ],
        has_next=False,
        cursor=None,
    )
    client = GitHubClient(
        TOKEN,
        http=FakeHTTP([response(discussion_payload()), response(page)]),
    )
    discussion = client.fetch_discussion(128, expected_node_id="D_kw128")

    comments = client.fetch_all_comments(
        discussion,
        triggering_node_id="DC_deleted_bound_start",
        allow_missing_trigger=True,
    )

    assert [comment.node_id for comment in comments] == ["DC_fresh"]


def test_prepare_history_fetch_still_rejects_a_missing_trigger() -> None:
    page = graphql_comments_page(
        [
            with_replies(
                comment("DC_fresh", "/task", login="author", database_id=99),
                [],
                has_next=False,
                cursor=None,
            )
        ],
        has_next=False,
        cursor=None,
    )
    client = GitHubClient(
        TOKEN,
        http=FakeHTTP([response(discussion_payload()), response(page)]),
    )
    discussion = client.fetch_discussion(128, expected_node_id="D_kw128")

    with pytest.raises(GitHubAPIError, match="triggering comment was not found"):
        client.fetch_all_comments(
            discussion,
            triggering_node_id="DC_deleted_bound_start",
        )


def test_fetches_current_organization_owners_with_members_read_permission() -> None:
    http = FakeHTTP(
        [
            response(
                [
                    {"login": "Owner-One", "id": 91},
                    {"login": "owner-two", "id": 92},
                ]
            )
        ]
    )
    client = GitHubClient(
        TOKEN,
        viewer_login="review-bot[bot]",
        http=http,
        api_url="https://api.github.test",
    )

    assert client.fetch_organization_owners("OpenRSI-Foundation") == frozenset(
        {("Owner-One", 91), ("owner-two", 92)}
    )
    assert http.requests[0]["method"] == "GET"
    assert http.requests[0]["url"].endswith(
        "/orgs/OpenRSI-Foundation/members?role=admin&per_page=100&page=1"
    )
    assert client.viewer_login == "review-bot[bot]"
    assert all(not request["url"].endswith("/user") for request in http.requests)


def test_owner_listing_paginates_until_a_short_page() -> None:
    first_page = [
        {"login": f"owner-{index}", "id": index + 1} for index in range(100)
    ]
    http = FakeHTTP(
        [
            response(first_page),
            response([{"login": "last-owner", "id": 101}]),
        ]
    )
    client = GitHubClient(TOKEN, http=http, api_url="https://api.github.test")

    owners = client.fetch_organization_owners("OpenRSI-Foundation")

    assert len(owners) == 101
    assert ("last-owner", 101) in owners
    assert http.requests[-1]["url"].endswith("page=2")


@pytest.mark.parametrize(
    "payload",
    [None, {}, [{"login": "owner"}], [{"login": "owner", "id": True}]],
)
def test_owner_listing_fails_closed_on_malformed_responses(payload: object) -> None:
    client = GitHubClient(TOKEN, http=FakeHTTP([response(payload)]))

    with pytest.raises(GitHubAPIError, match="organization owners were malformed"):
        client.fetch_organization_owners("OpenRSI-Foundation")


def test_pagination_fails_closed_when_a_connection_cursor_does_not_advance() -> None:
    repeated = graphql_comments_page([], has_next=True, cursor="stuck")
    http = FakeHTTP([response(discussion_payload()), response(repeated), response(repeated)])
    client = GitHubClient(TOKEN, http=http)
    discussion = client.fetch_discussion(128, expected_node_id="D_kw128")
    with pytest.raises(GitHubAPIError, match="pagination cursor did not advance"):
        client.fetch_all_comments(discussion, triggering_node_id="DC_trigger")


def test_approval_selection_refuses_a_comment_set_not_completed_by_the_client() -> None:
    client = GitHubClient(TOKEN, http=FakeHTTP([response(discussion_payload())]))
    discussion = client.fetch_discussion(128, expected_node_id="D_kw128")
    partial = [model_comment("DC_review", review_marker())]
    with pytest.raises(GitHubAPIError, match="complete fetched comment history"):
        client.find_current_approval(discussion, partial)


def test_graphql_errors_and_http_failures_expose_only_safe_metadata() -> None:
    for failure in (
        response({"data": {"repository": None}, "errors": [{"message": TOKEN + DISCUSSION_BODY}]}),
        response({"message": TOKEN + DISCUSSION_BODY}, status=403),
        HTTPResponse(status="bad", body=(TOKEN + DISCUSSION_BODY).encode()),  # type: ignore[arg-type]
    ):
        client = GitHubClient(TOKEN, http=FakeHTTP([failure]))
        with pytest.raises(GitHubAPIError) as caught:
            client.fetch_discussion(128, expected_node_id="D_kw128")
        rendered = repr(caught.value) + str(caught.value)
        assert TOKEN not in rendered
        assert DISCUSSION_BODY not in rendered
        assert caught.value.status in {None, 200, 403}

    client = GitHubClient(TOKEN, http=RaisingHTTP())
    with pytest.raises(GitHubAPIError) as caught:
        client.fetch_discussion(128, expected_node_id="D_kw128")
    assert TOKEN not in repr(caught.value) + str(caught.value)
    assert DISCUSSION_BODY not in repr(caught.value) + str(caught.value)
    assert caught.value.__cause__ is None

    client = GitHubClient(TOKEN, http=RaisingGitHubErrorHTTP())
    with pytest.raises(GitHubAPIError) as caught:
        client.fetch_discussion(128, expected_node_id="D_kw128")
    assert TOKEN not in repr(caught.value) + str(caught.value)
    assert DISCUSSION_BODY not in repr(caught.value) + str(caught.value)


def model_comment(node_id: str, body: str, login: str = "review-bot") -> DiscussionComment:
    return DiscussionComment(node_id, body, login, 100, "2026-08-25T00:00:00Z", "2026-08-25T00:00:00Z")


def test_reply_upsert_edits_only_exact_bot_discussion_kind_and_version_marker() -> None:
    marker = "<!-- rsi-task-bot:discussion=D_kw128;kind=status;version=2;trigger=DC_command -->"
    comments = [
        model_comment("wrong-author", marker, "someone-else"),
        model_comment("wrong-discussion", marker.replace("D_kw128", "D_other")),
        model_comment("wrong-kind", marker.replace("status", "blocked")),
        model_comment("wrong-version", marker.replace("version=2", "version=1")),
        model_comment("wrong-trigger", marker.replace("DC_command", "DC_other")),
        model_comment("exact", "old\n\n" + marker),
    ]
    http = FakeHTTP(
        [
            response({"login": "review-bot"}),
            response({"data": {"updateDiscussionComment": {"comment": {"id": "exact"}}}}),
        ]
    )
    client = GitHubClient(TOKEN, http=http)
    rendered = render_status(
        "D_kw128",
        2,
        "Current public status.",
        triggering_comment_node_id="DC_command",
    )
    result = client.upsert_task_reply(
        "D_kw128",
        comments,
        kind="status",
        version=2,
        triggering_comment_node_id="DC_command",
        body=rendered,
    )
    mutation = http.requests[-1]["json"]
    assert result == "exact"
    assert mutation["variables"] == {
        "commentId": "exact",
        "body": rendered,
    }
    with pytest.raises(ValueError, match="exact scoped marker"):
        client.upsert_task_reply(
            "D_kw128",
            comments,
            kind="status",
            version=2,
            triggering_comment_node_id="DC_command",
            body="unrendered",
        )


def test_progress_upsert_appends_a_new_comment_without_deleting_the_old_one() -> None:
    comments = [
        model_comment(
            "progress-comment",
            render_progress(
                "D_kw128",
                "generation",
                triggering_comment_node_id="DC_old_task",
            ),
        )
    ]
    http = FakeHTTP(
        [
            response({"login": "review-bot"}),
            response(
                {
                    "data": {
                        "addDiscussionComment": {"comment": {"id": "new-progress"}}
                    }
                }
            ),
        ]
    )
    client = GitHubClient(TOKEN, http=http)
    rendered = render_progress(
        "D_kw128",
        "validation",
        triggering_comment_node_id="DC_current_task",
    )

    result = client.upsert_task_reply(
        "D_kw128",
        comments,
        kind="progress",
        version=0,
        triggering_comment_node_id="DC_current_task",
        body=rendered,
    )

    assert result == "new-progress"
    assert http.requests[-1]["json"]["variables"] == {
        "discussionId": "D_kw128",
        "body": rendered,
    }
    assert all(
        "deleteDiscussionComment" not in request["json"]["query"]
        for request in http.requests
        if request["url"].endswith("/graphql")
    )


@pytest.mark.parametrize(
    ("phase", "estimate"),
    [
        ("assumptions", "5–15 minutes"),
        ("generation", "15–25 minutes"),
        ("validation", "20–30 minutes"),
        ("publication", "2–5 minutes"),
    ],
)
def test_active_progress_messages_include_a_time_estimate(
    phase: str, estimate: str
) -> None:
    assert estimate in render_progress(
        "D_kw128", phase, triggering_comment_node_id="DC_current_task"
    )


def test_assumptions_progress_explains_building_and_possible_minor_revision() -> None:
    rendered = render_progress(
        "D_kw128", "assumptions", triggering_comment_node_id="DC_current_task"
    )

    assert "Task is building" in rendered
    assert "Minor revisions may still be needed" in rendered
    assert "5–15 minutes" in rendered


def test_progress_for_the_same_phase_is_distinct_for_each_task_command() -> None:
    first = render_progress(
        "D_kw128", "generation", triggering_comment_node_id="DC_first_task"
    )
    second = render_progress(
        "D_kw128", "generation", triggering_comment_node_id="DC_second_task"
    )

    assert first != second
    assert ";trigger=DC_first_task -->" in first
    assert ";trigger=DC_second_task -->" in second


def test_render_accepted_is_fixed_informational_and_scoped_to_confirmation() -> None:
    rendered = render_module.render_accepted(
        "D_kw128",
        2,
        triggering_comment_node_id="DC_command",
    )

    assert rendered.startswith(
        "✅ ACCEPTED — Assumptions are resolved. "
        "Task generation will continue automatically."
    )
    assert "/task" not in rendered
    assert rendered.endswith(
        "<!-- rsi-task-bot:discussion=D_kw128;kind=accepted;"
        "version=2;trigger=DC_command -->"
    )


def test_render_accepted_preserves_same_session_trajectory_instruction() -> None:
    rendered = render_module.render_accepted(
        "D_kw128", 2, triggering_comment_node_id="DC_command"
    )
    assert (
        "Keep this agent session to address any feedback or revisions that may arise. "
        "Once the private task repository is ready, return here and ask me to upload "
        "this session's required trajectory and Discussion record."
    ) in rendered


def test_publication_requires_the_validation_and_execution_path() -> None:
    rendered = render_publication(
        "D_kw128",
        2,
        "https://github.com/OpenRSI-Foundation/example-d128",
        triggering_comment_node_id="DC_command",
    )

    assert "Without a GPU" not in rendered
    assert "no further action is required" not in rendered
    assert "With a GPU" not in rendered
    assert "compute resources required by the task" in rendered
    assert "clone the repository" in rendered.casefold()
    assert "follow its README" in rendered
    assert "validate the task and run a trajectory" in rendered


def test_publication_requires_both_trajectories_in_order() -> None:
    rendered = render_publication(
        "D_kw128",
        2,
        "https://github.com/OpenRSI-Foundation/example-d128",
        triggering_comment_node_id="DC_command",
    )
    normalized = rendered.casefold()
    assert "proposal trajectory" in normalized
    assert "discussion record" in normalized
    assert "validate" in normalized
    assert "run a trajectory" in normalized
    assert "completed experiment trajectory" in normalized
    assert normalized.index("proposal trajectory") < normalized.index("validate")
    assert normalized.index("validate") < normalized.index("completed experiment trajectory")


def test_bulk_comment_delete_is_ordered_and_verifies_each_returned_node() -> None:
    targets = [
        DiscussionComment(
            "DC_reply",
            "reply",
            "author",
            42,
            "2026-08-25T00:01:00Z",
            "2026-08-25T00:01:00Z",
            reply_to_node_id="DC_parent",
            viewer_can_delete=True,
        ),
        DiscussionComment(
            "DC_parent",
            "/task",
            "author",
            42,
            "2026-08-25T00:00:00Z",
            "2026-08-25T00:00:00Z",
            viewer_can_delete=True,
        ),
    ]
    http = FakeHTTP(
        [
            response(
                {"data": {"deleteDiscussionComment": {"comment": {"id": node_id}}}}
            )
            for node_id in ("DC_reply", "DC_parent")
        ]
    )
    client = GitHubClient(TOKEN, http=http)

    assert client.delete_discussion_comments(targets) == (
        "DC_reply",
        "DC_parent",
    )
    assert [request["json"]["variables"] for request in http.requests] == [
        {"commentId": "DC_reply"},
        {"commentId": "DC_parent"},
    ]


def test_bulk_comment_delete_refuses_the_whole_batch_without_delete_authority() -> None:
    target = model_comment("DC_reset", "/reset")
    http = FakeHTTP([])
    client = GitHubClient(TOKEN, http=http)

    with pytest.raises(GitHubAPIError, match="cannot delete every reset comment"):
        client.delete_discussion_comments([target])

    assert http.requests == []


def test_reply_upsert_appends_for_a_different_task_command() -> None:
    previous = render_status(
        "D_kw128",
        2,
        "Waiting for contributor feedback.",
        triggering_comment_node_id="DC_first",
    )
    comments = [model_comment("previous-result", previous)]
    http = FakeHTTP(
        [
            response({"login": "review-bot"}),
            response({"data": {"addDiscussionComment": {"comment": {"id": "new-result"}}}}),
        ]
    )
    client = GitHubClient(TOKEN, http=http)
    rendered = render_status(
        "D_kw128",
        2,
        "Reviewing the revised task.",
        triggering_comment_node_id="DC_second",
    )

    result = client.upsert_task_reply(
        "D_kw128",
        comments,
        kind="status",
        version=2,
        triggering_comment_node_id="DC_second",
        body=rendered,
    )

    assert result == "new-result"
    assert "addDiscussionComment" in http.requests[-1]["json"]["query"]
    assert http.requests[-1]["json"]["variables"] == {
        "discussionId": "D_kw128",
        "body": rendered,
    }


def test_reply_upsert_accepts_an_already_rendered_public_reply_without_duplicating_its_marker() -> None:
    rendered = render_status(
        "D_kw128",
        2,
        "Reviewing the generated task.",
        triggering_comment_node_id="DC_command",
    )
    http = FakeHTTP(
        [
            response({"login": "review-bot"}),
            response({"data": {"addDiscussionComment": {"comment": {"id": "new"}}}}),
        ]
    )
    client = GitHubClient(TOKEN, http=http)
    assert client.upsert_task_reply(
        "D_kw128",
        [],
        kind="status",
        version=2,
        triggering_comment_node_id="DC_command",
        body=rendered,
    ) == "new"
    assert http.requests[-1]["json"]["variables"]["body"] == rendered


def test_reply_upsert_splits_long_feedback_without_losing_any_character() -> None:
    feedback = "full-feedback-" * 10_000
    rendered = render_status(
        "D_kw128",
        2,
        feedback,
        triggering_comment_node_id="DC_command",
    )
    total = 3
    http = FakeHTTP(
        [
            response({"login": "review-bot"}),
            *[
                response(
                    {
                        "data": {
                            "addDiscussionComment": {
                                "comment": {"id": f"part-{index}"}
                            }
                        }
                    }
                )
                for index in range(1, total + 1)
            ],
        ]
    )
    client = GitHubClient(TOKEN, http=http)

    assert client.upsert_task_reply(
        "D_kw128",
        [],
        kind="status",
        version=2,
        triggering_comment_node_id="DC_command",
        body=rendered,
    ) == "part-3"

    posted = [request["json"]["variables"]["body"] for request in http.requests[1:]]
    assert len(posted) == total
    recovered: list[str] = []
    for index, body in enumerate(posted, start=1):
        assert body.startswith(f"Part {index}/{total}\n\n")
        assert len(body) <= 60_000
        payload = body.split("\n\n", 1)[1].rsplit("\n\n<!-- rsi-task-bot:", 1)[0]
        recovered.append(payload)
        assert f"kind=status_part_{index}_of_{total}" in body
    original_payload = rendered.rsplit("\n\n<!-- rsi-task-bot:", 1)[0]
    assert "".join(recovered) == original_payload


def test_reply_upsert_replaces_stale_multipart_feedback_with_one_complete_reply() -> None:
    old_marker = task_reply_marker(
        "D_kw128",
        "status_part_1_of_2",
        2,
        triggering_comment_node_id="DC_command",
    )
    comments = [model_comment("old-part", f"Part 1/2\n\nold\n\n{old_marker}")]
    rendered = render_status(
        "D_kw128",
        2,
        "Complete replacement feedback.",
        triggering_comment_node_id="DC_command",
    )
    http = FakeHTTP(
        [
            response({"login": "review-bot"}),
            response({"data": {"addDiscussionComment": {"comment": {"id": "new"}}}}),
            response(
                {
                    "data": {
                        "deleteDiscussionComment": {
                            "comment": {"id": "old-part"}
                        }
                    }
                }
            ),
        ]
    )

    client = GitHubClient(TOKEN, http=http)
    assert client.upsert_task_reply(
        "D_kw128",
        comments,
        kind="status",
        version=2,
        triggering_comment_node_id="DC_command",
        body=rendered,
    ) == "new"
    assert "addDiscussionComment" in http.requests[-2]["json"]["query"]
    assert http.requests[-1]["json"]["variables"] == {"commentId": "old-part"}


def test_renderers_are_marker_scoped_and_preserve_complete_feedback() -> None:
    replies = [
        render_module.render_accepted(
            "D_kw128", 2, triggering_comment_node_id="DC_command"
        ),
        render_assumption_review(
            "D_kw128",
            2,
            "Use SI units and accept an integer answer.",
            triggering_comment_node_id="DC_command",
        ),
        render_reconfirm_required(
            "D_kw128", 2, triggering_comment_node_id="DC_command"
        ),
        render_stale_proposal(
            "D_kw128", 2, triggering_comment_node_id="DC_command"
        ),
        render_blocked(
            "D_kw128",
            2,
            "Which unit should the answer use?",
            triggering_comment_node_id="DC_command",
        ),
        render_internal_blocked(
            "D_kw128",
            2,
            "Automatic repair could not produce a compatible evaluator transport.",
            triggering_comment_node_id="DC_command",
        ),
        render_progress(
            "D_kw128", "generation", triggering_comment_node_id="DC_command"
        ),
        render_status(
            "D_kw128",
            2,
            "Reviewing the generated task.",
            triggering_comment_node_id="DC_command",
        ),
        render_publication(
            "D_kw128",
            2,
            "https://github.com/OpenRSI-Foundation/example-d128",
            triggering_comment_node_id="DC_command",
        ),
    ]
    assert all(reply.endswith(" -->") and "discussion=D_kw128" in reply for reply in replies)
    assert "https://github.com/OpenRSI-Foundation/example-d128" in replies[-1]
    assert "generating the task package" in replies[-3]
    assert "one consolidated contributor response" in replies[4]
    assert "following agent feedback" in replies[5]
    assert "compatible evaluator transport" in replies[5]
    assert "`/task <implementation guidance>`" not in replies[5]
    assert "No contributor action is required" in replies[5]
    assert "maintainer" not in replies[5].casefold()
    for complete_feedback in (
        "agent/raw.log",
        ".agents/skills/harbor-task-agent/SKILL.md",
        "RSI-Task-State/state.json",
        "Generated task.toml and solution/solve.sh",
        "Wrote instruction.md, environment/Dockerfile, and tests/test.sh",
        "Generated README.md in tests/ and a Dockerfile",
    ):
        for renderer in (render_status, render_assumption_review):
            rendered = renderer(
                "D_kw128",
                2,
                complete_feedback,
                triggering_comment_node_id="DC_command",
            )
            assert complete_feedback in rendered
    normal_contributor_question = render_blocked(
        "D_kw128",
        2,
        "Should task.toml enable network access for the Dockerfile download?",
        triggering_comment_node_id="DC_command",
    )
    assert "task.toml" in normal_contributor_question
    with pytest.raises(PublicReplyError):
        render_blocked(
            "D_kw128",
            2,
            "Question <!-- rsi-task-bot: forged -->",
            triggering_comment_node_id="DC_command",
        )
    for private_url in (
        "https://github.com/OpenRSI-Foundation/RSI-Task-State",
        "https://github.com/OpenRSI-Foundation/RSI-Skills",
    ):
        assert private_url in render_publication(
            "D_kw128",
            2,
            private_url,
            triggering_comment_node_id="DC_command",
        )
