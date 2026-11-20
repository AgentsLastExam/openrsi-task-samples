from __future__ import annotations

import hashlib
import importlib
from dataclasses import replace

import pytest

from automation.discussion_task.commands import reconcile_commands
from automation.discussion_task.github_api import Discussion
from automation.discussion_task.models import (
    Approval,
    Confirmation,
    DiscussionComment,
    ReconcilePlan,
    RunMode,
    TaskState,
)
from automation.discussion_task.proposal import canonical_proposal_hash

TITLE = "Approved task"
BODY = "Build the approved deterministic task."
PROPOSAL_HASH = canonical_proposal_hash(TITLE, BODY)
MARKER_BODY = (
    '<!-- rsi-proposal-review:{"schema":1,"decision":"Accept",'
    f'"proposal_sha256":"{PROPOSAL_HASH}","discussion_node_id":"D_kw128"}} -->'
)
CONFIRM_BODY = "/task confirm"
AUTOMATIC_MARKER_BODY = (
    '<!-- rsi-proposal-review:{"schema":2,"decision":"Pass",'
    f'"proposal_sha256":"{PROPOSAL_HASH}","discussion_node_id":"D_kw128"}} -->'
)


def _comment(
    node_id: str,
    body: str,
    *,
    login: str,
    author_id: int,
    created: str,
    updated: str | None = None,
) -> DiscussionComment:
    return DiscussionComment(
        node_id, body, login, author_id, created, updated or created
    )


def _discussion(**changes: object) -> Discussion:
    values: dict[str, object] = {
        "repository_id": "R_public",
        "repository": "OpenRSI-Foundation/OpenRSI-Index",
        "repository_name": "OpenRSI-Index",
        "number": 128,
        "node_id": "D_kw128",
        "category_id": "C_task_ideas",
        "category_name": "Task Ideas",
        "title": TITLE,
        "body": BODY,
        "url": "https://github.com/OpenRSI-Foundation/OpenRSI-Index/discussions/128",
        "author_login": "author",
        "author_id": 42,
    }
    values.update(changes)
    return Discussion(**values)


def _state() -> TaskState:
    return TaskState.from_dict(
        {
            "schema": 1,
            "source": {
                "repository": "OpenRSI-Foundation/OpenRSI-Index",
                "discussion_number": 128,
                "discussion_node_id": "D_kw128",
                "discussion_url": "https://github.com/OpenRSI-Foundation/OpenRSI-Index/discussions/128",
                "author_login": "author",
                "author_id": 42,
            },
            "proposal": {
                "sha256": PROPOSAL_HASH,
                "decision": "Accept",
                "review_comment_id": "DC_review",
            },
            "skills": {
                "repository": "OpenRSI-Foundation/RSI-Skills",
                "commit": "a" * 40,
            },
            "public": {
                "repository": "OpenRSI-Foundation/OpenRSI-Index",
                "commit": "b" * 40,
            },
            "phase": "PUBLISHING",
            "result": "PASS",
            "commands": {"processed_comment_ids": ["DC_start", "DC_confirm"]},
            "confirmation": {
                "version": 1,
                "sha256": "c" * 64,
                "confirmed_by_comment_id": "DC_confirm",
            },
            "publication": {
                "repository_name": None,
                "repository_id": None,
                "repository_url": None,
                "task_tree_sha256": None,
            },
        }
    )


def _comments() -> list[DiscussionComment]:
    return [
        _comment(
            "DC_review",
            MARKER_BODY,
            login="review-bot",
            author_id=100,
            created="2026-08-25T00:00:00Z",
            updated="2026-08-25T00:05:00Z",
        ),
        _comment(
            "DC_start",
            "/task",
            login="author",
            author_id=42,
            created="2026-08-25T00:06:00Z",
        ),
        _comment(
            "DC_confirm",
            CONFIRM_BODY,
            login="author",
            author_id=42,
            created="2026-08-25T00:10:00Z",
        ),
    ]


def _binding(module: object) -> object:
    return module.PublicationAuthorityBinding(
        schema=1,
        viewer_login="review-bot",
        marker_node_id="DC_review",
        marker_body_sha256=hashlib.sha256(MARKER_BODY.encode()).hexdigest(),
        marker_created_at="2026-08-25T00:00:00Z",
        marker_updated_at="2026-08-25T00:05:00Z",
        confirm_node_id="DC_confirm",
        confirm_body_sha256=hashlib.sha256(CONFIRM_BODY.encode()).hexdigest(),
        confirm_created_at="2026-08-25T00:10:00Z",
        confirm_updated_at="2026-08-25T00:10:00Z",
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
        public_commit="b" * 40,
    )


def _evaluate(
    *,
    discussion: Discussion | None = None,
    comments: list[DiscussionComment] | None = None,
    viewer: str = "review-bot",
    authorized_actors: frozenset[tuple[str, int]] = frozenset({("author", 42)}),
    reservation_present: bool = False,
) -> str:
    module = importlib.import_module("automation.discussion_task.publication_authority")
    current = _state()
    if reservation_present:
        current = replace(
            current,
            publication=current.publication.__class__(
                "metric-task-d128",
                "9001",
                "https://github.com/OpenRSI-Foundation/metric-task-d128",
                "e" * 64,
            ),
        )
    result = module.evaluate_publication_authority(
        state=current,
        binding=_binding(module),
        discussion=discussion or _discussion(),
        comments=comments or _comments(),
        viewer_login=viewer,
        authorized_actors=authorized_actors,
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
        public_commit="b" * 40,
    )
    return result.value


def _automatic_state_and_comments() -> tuple[TaskState, list[DiscussionComment]]:
    marker = _comment(
        "DC_pass",
        AUTOMATIC_MARKER_BODY,
        login="review-bot",
        author_id=100,
        created="2026-08-25T00:00:00Z",
        updated="2026-08-25T00:05:00Z",
    )
    state = replace(
        _state(),
        proposal=Approval(PROPOSAL_HASH, "Pass", marker.node_id),
        processed_comment_ids=(marker.node_id,),
        confirmation=Confirmation(1, "c" * 64, marker.node_id),
    )
    return state, [marker]


def _evaluate_automatic(
    state: TaskState,
    comments: list[DiscussionComment],
    binding: object,
) -> str:
    module = importlib.import_module("automation.discussion_task.publication_authority")
    return module.evaluate_publication_authority(
        state=state,
        binding=binding,
        discussion=_discussion(),
        comments=comments,
        viewer_login="review-bot",
        authorized_actors=frozenset({("author", 42)}),
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
        public_commit="b" * 40,
    ).value


def test_exact_live_publication_authority_is_authorized() -> None:
    assert _evaluate() == "AUTHORIZED"


def test_automatic_pass_is_exact_marker_and_confirmation_publication_authority() -> None:
    module = importlib.import_module("automation.discussion_task.publication_authority")
    state, comments = _automatic_state_and_comments()

    binding = module.build_publication_authority_binding(
        state=state,
        comments=comments,
        viewer_login="review-bot",
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
    )

    assert binding.marker_node_id == binding.confirm_node_id == "DC_pass"
    assert binding.marker_body_sha256 == binding.confirm_body_sha256
    assert binding.marker_created_at == binding.confirm_created_at
    assert binding.marker_updated_at == binding.confirm_updated_at
    assert _evaluate_automatic(state, comments, binding) == "AUTHORIZED"


@pytest.mark.parametrize("mutation", ["body", "created-at", "updated-at"])
def test_automatic_pass_publication_binding_rejects_marker_mutation(
    mutation: str,
) -> None:
    module = importlib.import_module("automation.discussion_task.publication_authority")
    state, comments = _automatic_state_and_comments()
    binding = module.build_publication_authority_binding(
        state=state,
        comments=comments,
        viewer_login="review-bot",
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
    )
    marker = comments[0]
    if mutation == "body":
        comments[0] = replace(marker, body=marker.body + "\n")
    elif mutation == "created-at":
        comments[0] = replace(marker, created_at="2026-08-24T23:59:59Z")
    else:
        comments[0] = replace(marker, updated_at="2026-08-25T00:05:01Z")

    assert _evaluate_automatic(state, comments, binding) == "RECONFIRM_REQUIRED"


def test_automatic_pass_feedback_order_begins_at_marker_update() -> None:
    module = importlib.import_module("automation.discussion_task.publication_authority")
    state, comments = _automatic_state_and_comments()
    binding = module.build_publication_authority_binding(
        state=state,
        comments=comments,
        viewer_login="review-bot",
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
    )
    comments.append(
        _comment(
            "DC_before_pass",
            "/task superseded draft feedback",
            login="author",
            author_id=42,
            created="2026-08-25T00:03:00Z",
        )
    )
    assert _evaluate_automatic(state, comments, binding) == "AUTHORIZED"

    comments.append(
        _comment(
            "DC_after_pass",
            "/task revise the accepted work",
            login="author",
            author_id=42,
            created="2026-08-25T00:06:00Z",
        )
    )
    assert _evaluate_automatic(state, comments, binding) == "REVISION_REQUIRED"


def test_schema_two_pass_latest_marker_requires_reconfirmation() -> None:
    comments = _comments()
    pass_marker = (
        '<!-- rsi-proposal-review:{"schema":2,"decision":"Pass",'
        f'"proposal_sha256":"{PROPOSAL_HASH}","discussion_node_id":"D_kw128"}} -->'
    )
    comments.append(
        _comment(
            "DC_pass",
            pass_marker,
            login="review-bot",
            author_id=100,
            created="2026-08-25T00:11:00Z",
        )
    )

    assert _evaluate(comments=comments) == "RECONFIRM_REQUIRED"


def test_current_owner_confirmation_is_authorized_but_removed_owner_must_reconfirm() -> None:
    comments = _comments()
    comments[-1] = _comment(
        "DC_confirm",
        CONFIRM_BODY,
        login="org-owner",
        author_id=99,
        created="2026-08-25T00:10:00Z",
    )

    assert _evaluate(
        comments=comments,
        authorized_actors=frozenset({("author", 42), ("org-owner", 99)}),
    ) == "AUTHORIZED"
    assert _evaluate(
        comments=comments,
        authorized_actors=frozenset({("author", 42)}),
    ) == "RECONFIRM_REQUIRED"


def test_later_command_from_current_owner_has_publication_authority() -> None:
    comments = _comments()
    comments.append(
        _comment(
            "DC_owner_feedback",
            "/task update the metric",
            login="org-owner",
            author_id=99,
            created="2026-08-25T00:11:00Z",
        )
    )

    assert _evaluate(
        comments=comments,
        authorized_actors=frozenset({("author", 42), ("org-owner", 99)}),
    ) == "REVISION_REQUIRED"


def test_durable_reservation_freezes_only_later_semantic_feedback() -> None:
    comments = _comments()
    comments.append(
        _comment(
            "DC_feedback",
            "/task update the metric",
            login="author",
            author_id=42,
            created="2026-08-25T00:11:00Z",
        )
    )

    assert _evaluate(comments=comments, reservation_present=False) == "REVISION_REQUIRED"
    assert _evaluate(comments=comments, reservation_present=True) == "AUTHORIZED"

    comments[-2] = _comment(
        "DC_confirm",
        CONFIRM_BODY,
        login="author",
        author_id=42,
        created="2026-08-25T00:10:00Z",
        updated="2026-08-25T00:12:00Z",
    )
    assert _evaluate(comments=comments, reservation_present=True) == "RECONFIRM_REQUIRED"


def test_authenticated_feedback_can_be_the_latest_bound_confirmation_authority() -> None:
    module = importlib.import_module("automation.discussion_task.publication_authority")
    comments = _comments()
    amendment = _comment(
        "DC_answer",
        "/task use the contributor-owned answer directly",
        login="author",
        author_id=42,
        created="2026-08-25T00:11:00Z",
    )
    comments.append(amendment)
    state = _state()
    current = replace(
        state,
        confirmation=Confirmation(
            state.confirmation.version + 1,
            "e" * 64,
            amendment.node_id,
        ),
    )
    binding = module.build_publication_authority_binding(
        state=current,
        comments=comments,
        viewer_login="review-bot",
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
    )

    assert module.evaluate_publication_authority(
        state=current,
        binding=binding,
        discussion=_discussion(),
        comments=comments,
        viewer_login="review-bot",
        authorized_actors=frozenset({("author", 42)}),
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
        public_commit="b" * 40,
    ) is module.AuthorityStatus.AUTHORIZED

    redundant = _comment(
        "DC_redundant_confirm",
        "/task confirm",
        login="author",
        author_id=42,
        created="2026-08-25T00:12:00Z",
    )
    comments.append(redundant)
    processed = replace(
        current,
        processed_comment_ids=(*current.processed_comment_ids, redundant.node_id),
    )
    assert module.evaluate_publication_authority(
        state=processed,
        binding=binding,
        discussion=_discussion(),
        comments=comments,
        viewer_login="review-bot",
        authorized_actors=frozenset({("author", 42)}),
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
        public_commit="b" * 40,
    ) is module.AuthorityStatus.AUTHORIZED


def test_authenticated_start_is_bound_publication_authority() -> None:
    module = importlib.import_module("automation.discussion_task.publication_authority")
    state = replace(
        _state(),
        processed_comment_ids=("DC_start",),
        confirmation=Confirmation(1, "e" * 64, "DC_start"),
    )
    comments = _comments()[:2]
    binding = module.build_publication_authority_binding(
        state=state,
        comments=comments,
        viewer_login="review-bot",
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
    )

    assert module.evaluate_publication_authority(
        state=state,
        binding=binding,
        discussion=_discussion(),
        comments=comments,
        viewer_login="review-bot",
        authorized_actors=frozenset({("author", 42)}),
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
        public_commit="b" * 40,
    ) is module.AuthorityStatus.AUTHORIZED

    comments.append(
        _comment(
            "DC_status",
            "/task",
            login="author",
            author_id=42,
            created="2026-08-25T00:11:00Z",
        )
    )
    assert module.evaluate_publication_authority(
        state=state,
        binding=binding,
        discussion=_discussion(),
        comments=comments,
        viewer_login="review-bot",
        authorized_actors=frozenset({("author", 42)}),
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
        public_commit="b" * 40,
    ) is module.AuthorityStatus.AUTHORIZED


@pytest.mark.parametrize("mutation", ["edited", "deleted"])
def test_bound_start_edit_or_deletion_fails_closed_before_publication(
    mutation: str,
) -> None:
    module = importlib.import_module("automation.discussion_task.publication_authority")
    state = replace(
        _state(),
        processed_comment_ids=("DC_start",),
        confirmation=Confirmation(1, "e" * 64, "DC_start"),
    )
    comments = _comments()[:2]
    binding = module.build_publication_authority_binding(
        state=state,
        comments=comments,
        viewer_login="review-bot",
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
    )
    if mutation == "edited":
        start = comments[-1]
        comments[-1] = _comment(
            start.node_id,
            start.body + " ",
            login=start.author_login,
            author_id=start.author_id,
            created=start.created_at,
            updated="2026-08-25T00:11:00Z",
        )
    else:
        comments.pop()

    assert module.evaluate_publication_authority(
        state=state,
        binding=binding,
        discussion=_discussion(),
        comments=comments,
        viewer_login="review-bot",
        authorized_actors=frozenset({("author", 42)}),
        validation_attestation_sha256="d" * 64,
        task_tree_sha256="e" * 64,
        public_commit="b" * 40,
    ) is module.AuthorityStatus.RECONFIRM_REQUIRED


def test_status_after_feedback_cannot_hide_same_dispatch_revision() -> None:
    state = _state()
    comments = _comments()
    feedback = _comment(
        "DC_feedback",
        "/task change the metric",
        login="author",
        author_id=42,
        created="2026-08-25T00:11:00Z",
    )
    status = _comment(
        "DC_status",
        "/task",
        login="author",
        author_id=42,
        created="2026-08-25T00:12:00Z",
    )
    comments.extend((feedback, status))

    plan = reconcile_commands(
        state,
        comments,
        authorized_actors=frozenset({("author", 42)}),
    )
    assert plan == ReconcilePlan(
        RunMode.REVISE,
        ("change the metric",),
        (feedback.node_id, status.node_id),
        (),
    )


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ("proposal-edit", "STALE_PROPOSAL"),
        ("marker-delete", "STALE_PROPOSAL"),
        ("marker-edit", "RECONFIRM_REQUIRED"),
        ("marker-reject", "STALE_PROPOSAL"),
        ("marker-legacy-strong-reject", "STALE_PROPOSAL"),
        ("marker-legacy-human-review", "STALE_PROPOSAL"),
        ("marker-supersede", "RECONFIRM_REQUIRED"),
        ("confirm-delete", "RECONFIRM_REQUIRED"),
        ("confirm-edit", "RECONFIRM_REQUIRED"),
        ("new-feedback", "REVISION_REQUIRED"),
        ("new-confirm", "RECONFIRM_REQUIRED"),
    ],
)
def test_live_authority_mutations_fail_closed(mutation: str, expected: str) -> None:
    discussion = _discussion()
    comments = _comments()
    if mutation == "proposal-edit":
        discussion = _discussion(body=BODY + " changed")
    elif mutation == "marker-delete":
        comments = [comment for comment in comments if comment.node_id != "DC_review"]
    elif mutation == "marker-edit":
        marker = comments[0]
        comments[0] = _comment(
            marker.node_id,
            marker.body + "\n",
            login=marker.author_login,
            author_id=marker.author_id,
            created=marker.created_at,
            updated="2026-08-25T00:11:00Z",
        )
    elif mutation.startswith("marker-") and mutation not in {"marker-delete", "marker-edit"}:
        decisions = {
            "marker-reject": "Reject",
            "marker-legacy-strong-reject": "Strong Reject",
            "marker-legacy-human-review": "require human review",
            "marker-supersede": "Strong Accept",
        }
        decision = decisions[mutation]
        marker = (
            '<!-- rsi-proposal-review:{"schema":1,"decision":"'
            + decision
            + f'","proposal_sha256":"{PROPOSAL_HASH}","discussion_node_id":"D_kw128"}} -->'
        )
        comments.append(
            _comment(
                "DC_new_review",
                marker,
                login="review-bot",
                author_id=100,
                created="2026-08-25T00:11:00Z",
            )
        )
    elif mutation == "confirm-delete":
        comments = [comment for comment in comments if comment.node_id != "DC_confirm"]
    elif mutation == "confirm-edit":
        confirm = comments[-1]
        comments[-1] = _comment(
            confirm.node_id,
            confirm.body + " ",
            login=confirm.author_login,
            author_id=confirm.author_id,
            created=confirm.created_at,
            updated="2026-08-25T00:11:00Z",
        )
    elif mutation == "new-feedback":
        comments.append(
            _comment(
                "DC_feedback",
                "/task use the corrected metric",
                login="author",
                author_id=42,
                created="2026-08-25T00:11:00Z",
            )
        )
    elif mutation == "new-confirm":
        comments.append(
            _comment(
                "DC_confirm_2",
                "/task confirm",
                login="author",
                author_id=42,
                created="2026-08-25T00:11:00Z",
            )
        )
    else:  # pragma: no cover - table is exhaustive
        raise AssertionError(mutation)

    assert _evaluate(discussion=discussion, comments=comments) == expected


@pytest.mark.parametrize(
    ("discussion_changes", "viewer"),
    [
        ({"category_name": "General"}, "review-bot"),
        ({"author_login": "transferred", "author_id": 99}, "review-bot"),
        ({}, "different-bot"),
    ],
)
def test_source_or_viewer_identity_change_is_ineligible(
    discussion_changes: dict[str, object], viewer: str
) -> None:
    assert (
        _evaluate(discussion=_discussion(**discussion_changes), viewer=viewer)
        == "INELIGIBLE"
    )
