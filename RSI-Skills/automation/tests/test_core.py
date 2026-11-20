from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

import automation.discussion_task.commands as commands_module
from automation.discussion_task.commands import parse_task_command, reconcile_commands
from automation.discussion_task.github_api import task_reply_marker
from automation.discussion_task.models import (
    Approval,
    CommandKind,
    Confirmation,
    DiscussionComment,
    FinalStatus,
    Phase,
    Publication,
    PublicRevision,
    ReconcilePlan,
    RunMode,
    Skills,
    Source,
    TaskCommand,
    TaskState,
)
from automation.discussion_task.proposal import (
    canonical_proposal_hash,
    is_automatic_pass_authority,
    parse_review_marker,
    select_current_approval,
)

SOURCE = Source(
    repository="OpenRSI-Foundation/OpenRSI-Index",
    discussion_number=128,
    discussion_node_id="D_kw128",
    discussion_url="https://github.com/OpenRSI-Foundation/OpenRSI-Index/discussions/128",
    author_login="author",
    author_id=42,
)
SKILLS = Skills(repository="OpenRSI-Foundation/RSI-Skills", commit="a" * 40)
PUBLIC = PublicRevision(repository="OpenRSI-Foundation/OpenRSI-Index", commit="c" * 40)
APPROVAL = Approval(sha256="b" * 64, decision="Accept", review_comment_id="DC_review")


def state(**changes: object) -> TaskState:
    values: dict[str, object] = {
        "schema": 1,
        "source": SOURCE,
        "proposal": APPROVAL,
        "skills": SKILLS,
        "public": PUBLIC,
        "phase": Phase.ASSUMPTIONS,
        "result": None,
        "processed_comment_ids": (),
        "confirmation": Confirmation(version=0, sha256=None, confirmed_by_comment_id=None),
        "publication": Publication(None, None, None, None),
    }
    values.update(changes)
    return TaskState(**values)


def comment(
    node_id: str,
    body: str,
    *,
    author_login: str = "author",
    author_id: int = 42,
    created_at: str = "2026-08-25T00:00:00Z",
    updated_at: str | None = None,
    reply_to_node_id: str | None = None,
    viewer_can_delete: bool = False,
) -> DiscussionComment:
    return DiscussionComment(
        node_id=node_id,
        body=body,
        author_login=author_login,
        author_id=author_id,
        created_at=created_at,
        updated_at=updated_at or created_at,
        reply_to_node_id=reply_to_node_id,
        viewer_can_delete=viewer_can_delete,
    )


def marker_body(
    *, schema: int, decision: str, proposal_sha256: str, discussion_node_id: str = "D_kw128"
) -> str:
    return (
        '<!-- rsi-proposal-review:{"schema":'
        + str(schema)
        + ',"decision":"'
        + decision
        + '","proposal_sha256":"'
        + proposal_sha256
        + '","discussion_node_id":"'
        + discussion_node_id
        + '"} -->'
    )


@pytest.mark.parametrize(
    ("body", "kind", "feedback"),
    [
        ("/task", CommandKind.START, ""),
        ("  /task\n", CommandKind.START, ""),
        ("/task use accuracy", CommandKind.FEEDBACK, "use accuracy"),
        ("/task confirm", CommandKind.CONFIRM, ""),
    ],
)
def test_parse_task_command(body: str, kind: CommandKind, feedback: str) -> None:
    assert parse_task_command(body) == TaskCommand(kind, feedback)


@pytest.mark.parametrize("body", ["hello /task", "/Task", "/tasks", "/task confirm now"])
def test_reject_non_commands(body: str) -> None:
    assert parse_task_command(body) is None


@pytest.mark.parametrize(
    "reset",
    [
        comment("DC_reset", "/reset now"),
        comment("DC_reset", "/Reset"),
        comment("DC_reset", "/reset", author_login="outsider", author_id=77),
        comment("DC_reset", "/reset", updated_at="2026-08-25T00:01:00Z"),
        comment("DC_reset", "/reset", reply_to_node_id="DC_parent"),
    ],
)
def test_reset_rejects_nonexact_unauthorized_or_edited_trigger(reset: DiscussionComment) -> None:
    with pytest.raises(ValueError, match="reset command"):
        commands_module.validate_reset_trigger(
            [reset],
            triggering_comment_node_id="DC_reset",
            authorized_actors={("author", 42)},
        )


def test_fresh_start_ignores_preserved_commands_before_the_latest_reset() -> None:
    comments = [
        comment("DC_old_start", "/task", created_at="2026-08-25T00:01:00Z"),
        comment(
            "DC_old_feedback",
            "/task use the old metric",
            author_login="former-owner",
            author_id=99,
            created_at="2026-08-25T00:02:00Z",
        ),
        comment(
            "DC_reset",
            "/reset was completed",
            created_at="2026-08-25T00:03:00Z",
            updated_at="2026-08-25T00:06:00Z",
        ),
        comment(
            "DC_too_early",
            "/task",
            created_at="2026-08-25T00:03:30Z",
        ),
        comment(
            "DC_reset_complete",
            "reset complete\n\n"
            + task_reply_marker(
                SOURCE.discussion_node_id,
                "reset-complete",
                0,
                triggering_comment_node_id="DC_reset",
            ),
            author_login="task-bot",
            author_id=100,
            created_at="2026-08-25T00:04:00Z",
        ),
        comment("DC_new_start", "/task", created_at="2026-08-25T00:05:00Z"),
    ]

    initial = reconcile_commands(
        None,
        comments,
        SOURCE,
        authorized_actors={("author", 42)},
        viewer_login="task-bot",
    )
    assert initial == ReconcilePlan(
        RunMode.ASSUME,
        (),
        ("DC_old_start", "DC_old_feedback", "DC_too_early", "DC_new_start"),
        ("DC_old_start", "DC_old_feedback", "DC_too_early"),
    )

    fresh_state = replace(state(), processed_comment_ids=initial.processed_comment_ids)
    later_comments = comments + [
        comment(
            "DC_new_feedback",
            "/task use the new metric",
            created_at="2026-08-25T00:07:00Z",
        )
    ]
    assert reconcile_commands(
        fresh_state,
        later_comments,
        authorized_actors={("author", 42), ("former-owner", 99)},
        viewer_login="task-bot",
    ) == ReconcilePlan(
        RunMode.REVISE,
        ("use the new metric",),
        ("DC_new_feedback",),
        (),
    )


def test_fresh_start_waits_for_the_latest_reset_completion_reply() -> None:
    comments = [
        comment("DC_reset", "/reset", created_at="2026-08-25T00:01:00Z"),
        comment("DC_early_start", "/task", created_at="2026-08-25T00:02:00Z"),
    ]

    assert reconcile_commands(
        None,
        comments,
        SOURCE,
        authorized_actors={("author", 42)},
        viewer_login="task-bot",
    ) == ReconcilePlan(RunMode.NOOP, (), (), ())


def test_late_automatic_pass_cannot_restart_after_reset() -> None:
    marker = comment(
        "DC_pass",
        "accepted proposal",
        author_login="task-bot",
        author_id=100,
        created_at="2026-08-25T00:00:00Z",
        updated_at="2026-08-25T00:01:00Z",
    )
    reset = comment("DC_reset", "/reset", created_at="2026-08-25T00:02:00Z")

    assert commands_module.reconcile_automatic_pass(
        None,
        state(),
        marker,
        comments=(marker, reset),
        authorized_actors={("author", 42)},
    ) == ReconcilePlan(RunMode.NOOP, (), (), ())


def test_proposal_hash_preserves_a_trailing_body_byte() -> None:
    assert canonical_proposal_hash("Title", "Body") != canonical_proposal_hash("Title", "Body ")


def test_marker_requires_one_valid_schema_one_marker_for_this_discussion() -> None:
    marker = '<!-- rsi-proposal-review:{"schema":1,"decision":"Accept","proposal_sha256":"' + "a" * 64 + '","discussion_node_id":"D_kw128"} -->'
    assert parse_review_marker(marker, "D_kw128") is not None
    assert parse_review_marker(marker + marker, "D_kw128") is None
    assert parse_review_marker(marker.replace("D_kw128", "D_other"), "D_kw128") is None


def test_schema_two_pass_is_current_automatic_approval() -> None:
    title, body = "Current", "Proposal"
    current_hash = canonical_proposal_hash(title, body)
    marker = comment(
        "DC_pass",
        marker_body(schema=2, decision="Pass", proposal_sha256=current_hash),
        author_login="review-bot",
        author_id=100,
    )

    approval = select_current_approval(
        [marker], "review-bot", title, body, "D_kw128"
    )

    assert approval == Approval(current_hash, "Pass", "DC_pass")
    assert is_automatic_pass_authority(marker, approval, "review-bot", "D_kw128")


def test_schema_two_reject_is_not_an_eligible_approval() -> None:
    title, body = "Current", "Proposal"
    marker = comment(
        "DC_reject",
        marker_body(
            schema=2,
            decision="Reject",
            proposal_sha256=canonical_proposal_hash(title, body),
        ),
        author_login="review-bot",
        author_id=100,
    )

    assert parse_review_marker(marker.body, "D_kw128") is not None
    assert select_current_approval([marker], "review-bot", title, body, "D_kw128") is None


@pytest.mark.parametrize(
    ("schema", "decision"),
    [(2, "Accept"), (2, "Strong Accept"), (1, "Pass")],
)
def test_schema_specific_marker_decisions_fail_closed(schema: int, decision: str) -> None:
    marker = marker_body(schema=schema, decision=decision, proposal_sha256="a" * 64)

    assert parse_review_marker(marker, "D_kw128") is None


@pytest.mark.parametrize("decision", ["Accept", "Strong Accept"])
def test_legacy_schema_one_approval_remains_eligible(decision: str) -> None:
    title, body = "Current", "Proposal"
    current_hash = canonical_proposal_hash(title, body)
    marker = comment(
        "DC_legacy",
        marker_body(schema=1, decision=decision, proposal_sha256=current_hash),
        author_login="review-bot",
        author_id=100,
    )

    approval = select_current_approval(
        [marker], "review-bot", title, body, "D_kw128"
    )

    assert approval == Approval(current_hash, decision, "DC_legacy")
    assert not is_automatic_pass_authority(marker, approval, "review-bot", "D_kw128")


def test_automatic_pass_authority_requires_exact_marker_identity() -> None:
    title, body = "Current", "Proposal"
    current_hash = canonical_proposal_hash(title, body)
    body_text = marker_body(schema=2, decision="Pass", proposal_sha256=current_hash)
    marker = comment(
        "DC_pass", body_text, author_login="review-bot", author_id=100
    )
    approval = Approval(current_hash, "Pass", "DC_pass")

    assert not is_automatic_pass_authority(
        marker,
        Approval(current_hash, "Pass", "DC_other"),
        "review-bot",
        "D_kw128",
    )
    assert not is_automatic_pass_authority(
        comment("DC_pass", body_text, author_login="other", author_id=99),
        approval,
        "review-bot",
        "D_kw128",
    )
    assert not is_automatic_pass_authority(
        marker,
        Approval("f" * 64, "Pass", "DC_pass"),
        "review-bot",
        "D_kw128",
    )
    assert not is_automatic_pass_authority(marker, approval, "review-bot", "D_other")
    noncanonical = body_text.replace('"schema":2', '"schema": 2')
    assert parse_review_marker(noncanonical, "D_kw128") is None
    unknown_key = body_text.replace(
        ',"discussion_node_id"', ',"unexpected":true,"discussion_node_id"'
    )
    assert parse_review_marker(unknown_key, "D_kw128") is None


@pytest.mark.parametrize("decision", ["Strong Reject", "require human review"])
def test_marker_rejects_removed_review_decisions(decision: str) -> None:
    marker = (
        '<!-- rsi-proposal-review:{"schema":1,"decision":"'
        + decision
        + '","proposal_sha256":"'
        + "a" * 64
        + '","discussion_node_id":"D_kw128"} -->'
    )

    assert parse_review_marker(marker, "D_kw128") is None


def test_approval_selection_requires_viewer_authorship_and_current_proposal_hash() -> None:
    title, body = "Current", "Proposal"
    marker = (
        '<!-- rsi-proposal-review:{"schema":1,"decision":"Strong Accept","proposal_sha256":"'
        + canonical_proposal_hash(title, body)
        + '","discussion_node_id":"D_kw128"} -->'
    )
    outsider = comment("DC_other", marker, author_login="other", author_id=99)
    bot = comment("DC_bot", marker, author_login="review-bot", author_id=100)
    assert select_current_approval([outsider], "review-bot", title, body, "D_kw128") is None
    assert select_current_approval([outsider, bot], "review-bot", title, body, "D_kw128") == Approval(
        sha256=canonical_proposal_hash(title, body),
        decision="Strong Accept",
        review_comment_id="DC_bot",
    )


def test_latest_viewer_review_marker_controls_approval_using_update_chronology() -> None:
    title, body = "Current", "Proposal"
    current_hash = canonical_proposal_hash(title, body)

    def marker(decision: str, proposal_hash: str = current_hash) -> str:
        return (
            '<!-- rsi-proposal-review:{"schema":1,"decision":"'
            + decision
            + '","proposal_sha256":"'
            + proposal_hash
            + '","discussion_node_id":"D_kw128"} -->'
        )

    older_accept = comment("DC_accept", marker("Accept"), author_login="review-bot", author_id=100)
    newer_reject = comment(
        "DC_reject",
        marker("Reject"),
        author_login="review-bot",
        author_id=100,
        created_at="2026-08-25T00:01:00Z",
    )
    assert select_current_approval(
        [older_accept, newer_reject], "review-bot", title, body, "D_kw128"
    ) is None

    edited_accept = comment(
        "DC_accept",
        marker("Strong Accept"),
        author_login="review-bot",
        author_id=100,
        updated_at="2026-08-25T00:02:00Z",
    )
    assert select_current_approval(
        [edited_accept, newer_reject], "review-bot", title, body, "D_kw128"
    ) == Approval(current_hash, "Strong Accept", "DC_accept")

    stale_latest = comment(
        "DC_stale",
        marker("Accept", "f" * 64),
        author_login="review-bot",
        author_id=100,
        created_at="2026-08-25T00:03:00Z",
    )
    assert select_current_approval(
        [older_accept, stale_latest], "review-bot", title, body, "D_kw128"
    ) is None


@pytest.mark.parametrize("removed_decision", ["Strong Reject", "require human review"])
def test_removed_latest_review_decision_cannot_resurrect_an_older_approval(
    removed_decision: str,
) -> None:
    title, body = "Current", "Proposal"
    proposal_hash = canonical_proposal_hash(title, body)

    def marker(decision: str) -> str:
        return (
            '<!-- rsi-proposal-review:{"schema":1,"decision":"'
            + decision
            + '","proposal_sha256":"'
            + proposal_hash
            + '","discussion_node_id":"D_kw128"} -->'
        )

    older_accept = comment(
        "DC_accept", marker("Accept"), author_login="review-bot", author_id=100
    )
    newer_removed = comment(
        "DC_removed",
        marker(removed_decision),
        author_login="review-bot",
        author_id=100,
        created_at="2026-08-25T00:01:00Z",
    )

    assert (
        select_current_approval(
            [older_accept, newer_removed],
            "review-bot",
            title,
            body,
            "D_kw128",
        )
        is None
    )


def test_reconciliation_requires_both_stable_author_identifiers_and_ignores_edits() -> None:
    plan = reconcile_commands(
        state(),
        [
            comment("wrong-id", "/task one", author_id=41),
            comment("wrong-login", "/task two", author_login="other"),
            comment("edited", "/task three", updated_at="2026-08-25T00:01:00Z"),
        ],
    )
    assert plan == ReconcilePlan(RunMode.NOOP, (), (), ())


def test_initial_reconciliation_requires_the_fetched_source_identity() -> None:
    assert reconcile_commands(None, [comment("DC_start", "/task")]) == ReconcilePlan(RunMode.NOOP, (), (), ())
    assert reconcile_commands(None, [comment("DC_start", "/task")], SOURCE) == ReconcilePlan(
        RunMode.ASSUME, (), ("DC_start",), ()
    )


def test_automatic_pass_reconciliation_starts_once_and_restarts_only_for_new_proposal() -> None:
    marker = comment(
        "DC_pass",
        marker_body(schema=2, decision="Pass", proposal_sha256="d" * 64),
        author_login="review-bot",
        author_id=100,
    )
    candidate = state(
        proposal=Approval("d" * 64, "Pass", marker.node_id),
    )

    assert commands_module.reconcile_automatic_pass(None, candidate, marker) == ReconcilePlan(
        RunMode.ASSUME,
        (),
        (marker.node_id,),
        (),
    )
    processed = state(
        proposal=candidate.proposal,
        processed_comment_ids=(marker.node_id,),
    )
    assert commands_module.reconcile_automatic_pass(processed, processed, marker) == ReconcilePlan(
        RunMode.NOOP,
        (),
        (),
        (),
    )
    unchanged = state(proposal=candidate.proposal)
    assert commands_module.reconcile_automatic_pass(unchanged, unchanged, marker) == ReconcilePlan(
        RunMode.NOOP,
        (),
        (),
        (),
    )
    assert commands_module.reconcile_automatic_pass(state(), candidate, marker) == ReconcilePlan(
        RunMode.ASSUME,
        (),
        (marker.node_id,),
        (),
    )


def test_current_owner_can_start_revise_confirm_and_request_status() -> None:
    owners = frozenset({("org-owner", 99)})
    owner_start = comment(
        "DC_owner_start", "/task", author_login="org-owner", author_id=99
    )
    assert reconcile_commands(
        None,
        [owner_start],
        SOURCE,
        authorized_actors=owners | {(SOURCE.author_login, SOURCE.author_id)},
    ) == ReconcilePlan(RunMode.ASSUME, (), ("DC_owner_start",), ())

    reviewed = state().with_completed_review(b"reviewed assumptions")
    owner_feedback = comment(
        "DC_owner_feedback",
        "/task clarify units",
        author_login="org-owner",
        author_id=99,
    )
    assert reconcile_commands(
        reviewed,
        [owner_feedback],
        authorized_actors=owners | {(SOURCE.author_login, SOURCE.author_id)},
    ) == ReconcilePlan(
        RunMode.REVISE,
        ("clarify units",),
        ("DC_owner_feedback",),
        (),
    )

    owner_confirm = comment(
        "DC_owner_confirm",
        "/task confirm",
        author_login="org-owner",
        author_id=99,
    )
    assert reconcile_commands(
        reviewed,
        [owner_confirm],
        authorized_actors=owners | {(SOURCE.author_login, SOURCE.author_id)},
    ) == ReconcilePlan(RunMode.GENERATE, (), ("DC_owner_confirm",), ())


def test_ordinary_member_is_not_authorized_when_not_in_actor_snapshot() -> None:
    member = comment(
        "DC_member", "/task", author_login="org-member", author_id=98
    )

    assert reconcile_commands(
        state(),
        [member],
        authorized_actors={(SOURCE.author_login, SOURCE.author_id)},
    ) == ReconcilePlan(RunMode.NOOP, (), (), ())


def test_initial_feedback_starts_assumptions_and_preserves_guidance() -> None:
    assert reconcile_commands(None, [comment("DC_feedback", "/task use meters")], SOURCE) == ReconcilePlan(
        RunMode.ASSUME, ("use meters",), ("DC_feedback",), ()
    )


def test_initial_feedback_starts_without_confirming_an_unreviewed_contract() -> None:
    plan = reconcile_commands(
        None,
        [
            comment("DC_before_feedback", "/task old feedback", created_at="2026-08-25T00:00:00Z"),
            comment("DC_before_confirm", "/task confirm", created_at="2026-08-25T00:01:00Z"),
            comment("DC_start", "/task", created_at="2026-08-25T00:02:00Z"),
            comment("DC_after_feedback", "/task use meters", created_at="2026-08-25T00:03:00Z"),
            comment("DC_after_confirm", "/task confirm", created_at="2026-08-25T00:04:00Z"),
        ],
        SOURCE,
    )
    assert plan == ReconcilePlan(
        RunMode.ASSUME,
        ("old feedback", "use meters"),
        ("DC_before_feedback", "DC_before_confirm", "DC_start", "DC_after_feedback", "DC_after_confirm"),
        ("DC_before_confirm", "DC_after_confirm"),
    )


def test_reconciliation_orders_commands_by_timestamp_then_node_id() -> None:
    plan = reconcile_commands(
        state(),
        [
            comment("DC_b", "/task second", created_at="2026-08-25T00:01:00Z"),
            comment("DC_c", "/task third", created_at="2026-08-25T00:01:00Z"),
            comment("DC_a", "/task first", created_at="2026-08-25T00:00:00Z"),
        ],
    )
    assert plan == ReconcilePlan(RunMode.REVISE, ("first", "second", "third"), ("DC_a", "DC_b", "DC_c"), ())


def test_reconciliation_drops_already_processed_comment_ids() -> None:
    plan = reconcile_commands(state(processed_comment_ids=("DC_done",)), [comment("DC_done", "/task change")])
    assert plan == ReconcilePlan(RunMode.NOOP, (), (), ())


def test_feedback_after_confirm_continues_and_rejects_redundant_confirm() -> None:
    reviewed = state(
        phase=Phase.CONFIRMED,
        confirmation=Confirmation(version=1, sha256="c" * 64, confirmed_by_comment_id="DC_prior"),
    )
    plan = reconcile_commands(
        reviewed,
        [
            comment("DC_feedback", "/task sharpen scope"),
            comment("DC_confirm", "/task confirm", created_at="2026-08-25T00:01:00Z"),
        ],
    )
    assert plan == ReconcilePlan(
        RunMode.GENERATE,
        ("sharpen scope",),
        ("DC_feedback", "DC_confirm"),
        ("DC_confirm",),
    )


def test_existing_start_is_status_noise_and_does_not_hide_a_confirm_for_completed_review() -> None:
    reviewed = state().with_completed_review(b"reviewed assumptions")
    assert reconcile_commands(
        reviewed,
        [
            comment("DC_start", "/task", created_at="2026-08-25T00:00:00Z"),
            comment("DC_confirm", "/task confirm", created_at="2026-08-25T00:01:00Z"),
        ],
    ) == ReconcilePlan(RunMode.GENERATE, (), ("DC_start", "DC_confirm"), ())


def test_new_start_binds_a_completed_unbound_legacy_assumption_contract() -> None:
    reviewed = state().with_completed_review(b"reviewed assumptions")

    assert reconcile_commands(
        reviewed,
        [comment("DC_new_start", "/task")],
    ) == ReconcilePlan(RunMode.GENERATE, (), ("DC_new_start",), ())


def test_plain_task_on_existing_state_reports_status_without_regenerating() -> None:
    assert reconcile_commands(state(), [comment("DC_status", "/task")]) == ReconcilePlan(
        RunMode.STATUS, (), ("DC_status",), ()
    )


def test_blocked_state_resumes_when_author_supplies_feedback() -> None:
    blocked = state(result=FinalStatus.BLOCKED)
    assert reconcile_commands(blocked, [comment("DC_answer", "/task the missing unit is seconds")]) == ReconcilePlan(
        RunMode.REVISE, ("the missing unit is seconds",), ("DC_answer",), ()
    )


def test_blocked_state_rejects_confirm_but_resumes_only_through_feedback() -> None:
    blocked = state(result=FinalStatus.BLOCKED)
    assert reconcile_commands(blocked, [comment("DC_confirm", "/task confirm")]) == ReconcilePlan(
        RunMode.NOOP, (), ("DC_confirm",), ("DC_confirm",)
    )
    assert reconcile_commands(blocked, [comment("DC_feedback", "/task answer is 4")]) == ReconcilePlan(
        RunMode.REVISE, ("answer is 4",), ("DC_feedback",), ()
    )


def test_stale_proposal_rejects_feedback_and_confirm_until_new_accepted_hash() -> None:
    stale = state(phase=Phase.STALE_PROPOSAL)
    assert reconcile_commands(
        stale,
        [
            comment("DC_feedback", "/task answer is 4"),
            comment(
                "DC_confirm",
                "/task confirm",
                created_at="2026-08-25T00:01:00Z",
            ),
        ],
    ) == ReconcilePlan(
        RunMode.NOOP,
        (),
        ("DC_feedback", "DC_confirm"),
        ("DC_feedback", "DC_confirm"),
    )
    assert stale.with_proposal(APPROVAL).phase is Phase.STALE_PROPOSAL
    restarted = stale.with_proposal(
        Approval("d" * 64, "Strong Accept", "DC_new_review")
    )
    assert restarted.phase is Phase.ASSUMPTIONS
    assert restarted.result is None
    assert restarted.confirmation == Confirmation(0, None, None)


@pytest.mark.parametrize(
    "phase",
    (Phase.GENERATING, Phase.REVIEWING, Phase.PUBLISHING, Phase.PUBLISHED),
)
def test_confirm_is_rejected_after_generation_has_started_or_finished(phase: Phase) -> None:
    successful = phase in {Phase.PUBLISHING, Phase.PUBLISHED}
    bound = state(
        phase=phase,
        result=FinalStatus.PASS if successful else None,
        confirmation=Confirmation(1, "c" * 64, "DC_bound"),
        publication=(
            Publication(
                "task-d128",
                "1",
                "https://github.com/OpenRSI-Foundation/task-d128",
                "e" * 64,
            )
            if phase is Phase.PUBLISHED
            else Publication(None, None, None, None)
        ),
    )
    assert reconcile_commands(bound, [comment("DC_late_confirm", "/task confirm")]) == ReconcilePlan(
        RunMode.NOOP, (), ("DC_late_confirm",), ("DC_late_confirm",)
    )


def test_unreserved_successful_feedback_revises_in_the_same_dispatch() -> None:
    bound = state(
        phase=Phase.PUBLISHING,
        result=FinalStatus.PASS,
        processed_comment_ids=("DC_bound",),
        confirmation=Confirmation(1, "c" * 64, "DC_bound"),
    )

    assert reconcile_commands(
        bound,
        [
            comment("DC_bound", "/task"),
            comment("DC_feedback", "/task change the metric"),
        ],
    ) == ReconcilePlan(
        RunMode.REVISE,
        ("change the metric",),
        ("DC_feedback",),
        (),
    )


@pytest.mark.parametrize("phase", (Phase.PUBLISHING, Phase.PUBLISHED))
def test_reserved_or_published_feedback_is_status_only(phase: Phase) -> None:
    bound = state(
        phase=phase,
        result=FinalStatus.PASS,
        processed_comment_ids=("DC_bound",),
        confirmation=Confirmation(1, "c" * 64, "DC_bound"),
        publication=Publication(
            "task-d128",
            "1",
            "https://github.com/OpenRSI-Foundation/task-d128",
            "e" * 64,
        ),
    )

    assert reconcile_commands(
        bound,
        [
            comment("DC_bound", "/task"),
            comment("DC_feedback", "/task change the metric"),
        ],
    ) == ReconcilePlan(RunMode.STATUS, (), ("DC_feedback",), ())


@pytest.mark.parametrize("mutation", ("deleted", "edited", "invalid"))
def test_fresh_start_revises_unreserved_publication_when_bound_start_is_invalid(
    mutation: str,
) -> None:
    bound = state(
        phase=Phase.PUBLISHING,
        result=FinalStatus.PASS,
        processed_comment_ids=("DC_bound",),
        confirmation=Confirmation(1, "c" * 64, "DC_bound"),
    )
    old = comment("DC_bound", "/task")
    if mutation == "deleted":
        comments = []
    elif mutation == "edited":
        comments = [
            comment(
                "DC_bound",
                "/task",
                updated_at="2026-08-25T00:00:30Z",
            )
        ]
    else:
        comments = [comment("DC_bound", "not a command")]
    comments.append(
        comment("DC_new", "/task", created_at="2026-08-25T00:01:00Z")
    )

    assert reconcile_commands(bound, comments) == ReconcilePlan(
        RunMode.REVISE,
        (),
        ("DC_new",),
        (),
    )


def test_confirmed_state_remains_retryable_without_a_new_command() -> None:
    confirmed = state().with_completed_review(b"reviewed assumptions").bind_confirmation("DC_confirm")
    assert reconcile_commands(confirmed, []) == ReconcilePlan(RunMode.GENERATE, (), (), ())


def test_plain_task_is_status_even_while_a_confirmed_state_is_retryable() -> None:
    confirmed = state().with_completed_review(b"reviewed assumptions").bind_confirmation("DC_confirm")
    assert reconcile_commands(confirmed, [comment("DC_status", "/task")]) == ReconcilePlan(
        RunMode.STATUS, (), ("DC_status",), ()
    )


def test_confirmed_feedback_is_a_bound_continuation_without_reconfirmation() -> None:
    confirmed = state().with_completed_review(b"reviewed assumptions").bind_confirmation("DC_confirm")
    assert reconcile_commands(confirmed, [comment("DC_feedback", "/task clarify units")]) == ReconcilePlan(
        RunMode.GENERATE, ("clarify units",), ("DC_feedback",), ()
    )


def test_confirmed_feedback_wins_over_same_batch_confirm() -> None:
    confirmed = state().with_completed_review(b"reviewed assumptions").bind_confirmation("DC_confirm")
    assert reconcile_commands(
        confirmed,
        [
            comment("DC_feedback", "/task clarify units"),
            comment("DC_new_confirm", "/task confirm", created_at="2026-08-25T00:01:00Z"),
        ],
    ) == ReconcilePlan(
        RunMode.GENERATE,
        ("clarify units",),
        ("DC_feedback", "DC_new_confirm"),
        ("DC_new_confirm",),
    )


def test_post_confirmation_blocker_preserves_authority_and_resumes_from_feedback() -> None:
    confirmed = state().with_completed_review(b"reviewed assumptions").bind_confirmation("DC_confirm")
    blocked = TaskState(
        **{
            **confirmed.__dict__,
            "result": FinalStatus.BLOCKED,
        }
    )

    blocked.to_dict()
    assert reconcile_commands(blocked, []) == ReconcilePlan(RunMode.GENERATE, (), (), ())
    assert reconcile_commands(blocked, [comment("DC_status", "/task")]) == ReconcilePlan(
        RunMode.STATUS, (), ("DC_status",), ()
    )
    assert reconcile_commands(
        blocked,
        [comment("DC_answer", "/task use the contributor-owned answer")],
    ) == ReconcilePlan(
        RunMode.GENERATE,
        ("use the contributor-owned answer",),
        ("DC_answer",),
        (),
    )


@pytest.mark.parametrize(
    "confirmation",
    (Confirmation(1, "c" * 64, None), Confirmation(1, None, "DC_confirm")),
)
def test_malformed_confirmed_state_never_retries_generation(confirmation: Confirmation) -> None:
    malformed = state(phase=Phase.CONFIRMED, confirmation=confirmation)
    assert reconcile_commands(malformed, []) == ReconcilePlan(RunMode.NOOP, (), (), ())


def test_confirmation_is_exact_bytes_and_new_proposal_invalidates_it() -> None:
    initial = state()
    completed = initial.with_completed_review(b"confirmed\n")
    assert completed.phase is Phase.ASSUMPTIONS
    assert completed.confirmation == Confirmation(
        version=1,
        sha256=hashlib.sha256(b"confirmed\n").hexdigest(),
        confirmed_by_comment_id=None,
    )
    confirmed = completed.bind_confirmation("DC_confirm")
    assert confirmed.phase is Phase.CONFIRMED
    assert confirmed.confirmation == Confirmation(1, hashlib.sha256(b"confirmed\n").hexdigest(), "DC_confirm")
    changed = confirmed.with_proposal(Approval("d" * 64, "Accept", "DC_new_review"))
    assert changed.phase is Phase.ASSUMPTIONS
    assert changed.result is None
    assert changed.confirmation == Confirmation(version=1, sha256=None, confirmed_by_comment_id=None)
    assert reconcile_commands(changed, []) == ReconcilePlan(RunMode.NOOP, (), (), ())


def test_state_round_trip_matches_schema_shape_and_rejects_unknown_or_missing_keys() -> None:
    value = state(
        phase=Phase.PUBLISHED,
        result=FinalStatus.PASS,
        processed_comment_ids=("DC_one",),
        confirmation=Confirmation(1, "c" * 64, "DC_confirm"),
        publication=Publication(
            "task-d128",
            "1",
            "https://github.com/OpenRSI-Foundation/task-d128",
            "e" * 64,
        ),
    )
    serialized = value.to_dict()
    assert TaskState.from_dict(serialized) == value
    assert set(serialized) == {"schema", "source", "proposal", "skills", "public", "phase", "result", "commands", "confirmation", "publication"}
    with pytest.raises(ValueError):
        TaskState.from_dict(serialized | {"surprise": True})
    missing = dict(serialized)
    del missing["publication"]
    with pytest.raises(ValueError):
        TaskState.from_dict(missing)
    invalid_schema = dict(serialized)
    invalid_schema["schema"] = True
    with pytest.raises(ValueError):
        TaskState.from_dict(invalid_schema)
    invalid_publication = dict(serialized)
    invalid_publication["publication"] = dict(serialized["publication"], repository_url="not a uri")
    with pytest.raises(ValueError):
        TaskState.from_dict(invalid_publication)
    invalid_confirmation = dict(serialized)
    invalid_confirmation["confirmation"] = dict(serialized["confirmation"], version=True)
    with pytest.raises(ValueError):
        TaskState.from_dict(invalid_confirmation)


@pytest.mark.parametrize(
    ("phase", "result", "confirmation", "publication"),
    [
        (Phase.CONFIRMED, None, Confirmation(1, None, None), Publication(None, None, None, None)),
        (Phase.ASSUMPTIONS, FinalStatus.PASS, Confirmation(1, "c" * 64, None), Publication(None, None, None, None)),
        (Phase.STALE_PROPOSAL, FinalStatus.BLOCKED, Confirmation(1, None, None), Publication(None, None, None, None)),
        (Phase.PUBLISHING, FinalStatus.PASS, Confirmation(1, "c" * 64, "DC_confirm"), Publication("task-d128", None, None, None)),
        (Phase.PUBLISHED, FinalStatus.PASS, Confirmation(1, "c" * 64, "DC_confirm"), Publication(None, None, None, None)),
    ],
)
def test_state_decode_rejects_every_incoherent_lifecycle_combination(
    phase: Phase,
    result: FinalStatus | None,
    confirmation: Confirmation,
    publication: Publication,
) -> None:
    raw = {
        "schema": 1,
        "source": {
            "repository": SOURCE.repository,
            "discussion_number": SOURCE.discussion_number,
            "discussion_node_id": SOURCE.discussion_node_id,
            "discussion_url": SOURCE.discussion_url,
            "author_login": SOURCE.author_login,
            "author_id": SOURCE.author_id,
        },
        "proposal": {
            "sha256": APPROVAL.sha256,
            "decision": APPROVAL.decision,
            "review_comment_id": APPROVAL.review_comment_id,
        },
        "skills": {"repository": SKILLS.repository, "commit": SKILLS.commit},
        "phase": phase.value,
        "result": None if result is None else result.value,
        "commands": {"processed_comment_ids": []},
        "confirmation": {
            "version": confirmation.version,
            "sha256": confirmation.sha256,
            "confirmed_by_comment_id": confirmation.confirmed_by_comment_id,
        },
        "publication": {
            "repository_name": publication.repository_name,
            "repository_id": publication.repository_id,
            "repository_url": publication.repository_url,
            "task_tree_sha256": publication.task_tree_sha256,
        },
    }
    with pytest.raises(ValueError):
        TaskState.from_dict(raw)


def test_state_decode_migrates_the_exact_former_repository_identity() -> None:
    current = state().to_dict()
    legacy = state().to_dict()
    legacy["source"]["repository"] = "RSI-Index/RSI-Index-Public"
    legacy["source"]["discussion_url"] = "https://github.com/RSI-Index/RSI-Index-Public/discussions/128"
    legacy["public"]["repository"] = "RSI-Index/RSI-Index-Public"

    assert TaskState.from_dict(legacy).to_dict() == current
    assert legacy["source"]["repository"] == "RSI-Index/RSI-Index-Public"
    legacy["source"]["discussion_url"] = "https://github.com/RSI-Index/RSI-Index-Public/discussions/129"
    with pytest.raises(ValueError, match="source identity"):
        TaskState.from_dict(legacy)


def test_state_decode_binds_discussion_url_and_publication_identity() -> None:
    valid = state().to_dict()
    wrong_source_url = dict(valid)
    wrong_source_url["source"] = dict(
        valid["source"],
        discussion_url="https://github.com/OpenRSI-Foundation/OpenRSI-Index/discussions/129",
    )
    with pytest.raises(ValueError):
        TaskState.from_dict(wrong_source_url)

    published = state(
        phase=Phase.PUBLISHED,
        result=FinalStatus.PASS,
        confirmation=Confirmation(1, "c" * 64, "DC_confirm"),
        publication=Publication(
            "task-d128",
            "1",
            "https://github.com/OpenRSI-Foundation/redirected",
            "e" * 64,
        ),
    )
    with pytest.raises(ValueError):
        published.to_dict()
