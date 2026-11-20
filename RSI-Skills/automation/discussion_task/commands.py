from __future__ import annotations

import re
from collections.abc import Iterable

from .models import (
    CommandKind,
    DiscussionComment,
    FinalStatus,
    Phase,
    ReconcilePlan,
    RunMode,
    Source,
    TaskCommand,
    TaskState,
)


def parse_task_command(body: str) -> TaskCommand | None:
    """Parse a case-sensitive command beginning with the exact `/task` token."""
    text = body.strip()
    if text == "/task":
        return TaskCommand(CommandKind.START)
    if text == "/task confirm":
        return TaskCommand(CommandKind.CONFIRM)
    if not text.startswith("/task") or len(text) == 5 or not text[5].isspace():
        return None
    feedback = text[5:].strip()
    if not feedback or feedback.startswith("confirm") and feedback.split(None, 1)[0] == "confirm":
        return None
    return TaskCommand(CommandKind.FEEDBACK, feedback)


def validate_reset_trigger(
    comments: Iterable[DiscussionComment],
    *,
    triggering_comment_node_id: str,
    authorized_actors: Iterable[tuple[str, int]],
) -> DiscussionComment:
    trigger = next(
        (
            item
            for item in comments
            if item.node_id == triggering_comment_node_id
        ),
        None,
    )
    actors = set(authorized_actors)
    if (
        trigger is None
        or trigger.body.strip() != "/reset"
        or trigger.updated_at != trigger.created_at
        or trigger.reply_to_node_id is not None
        or (trigger.author_login, trigger.author_id) not in actors
    ):
        raise ValueError("invalid reset command")
    return trigger


def _latest_authorized_reset(
    comments: Iterable[DiscussionComment],
    authorized_actors: set[tuple[str, int]],
) -> DiscussionComment | None:
    return max(
        (
            comment
            for comment in comments
            if comment.body.strip() == "/reset"
            and comment.updated_at == comment.created_at
            and comment.reply_to_node_id is None
            and (comment.author_login, comment.author_id) in authorized_actors
        ),
        key=lambda comment: (comment.created_at, comment.node_id),
        default=None,
    )


def _latest_reset_completion(
    comments: Iterable[DiscussionComment],
    *,
    discussion_node_id: str,
    viewer_login: str | None,
) -> tuple[DiscussionComment, DiscussionComment] | None:
    if viewer_login is None:
        return None
    all_comments = tuple(comments)
    by_id = {comment.node_id: comment for comment in all_comments}
    marker = re.compile(
        rf"<!-- rsi-task-bot:discussion={re.escape(discussion_node_id)};"
        rf"kind=reset-complete;version=0;trigger=([A-Za-z0-9_-]+) -->\Z"
    )
    candidates: list[tuple[DiscussionComment, DiscussionComment]] = []
    for completion in all_comments:
        match = marker.search(completion.body.rstrip())
        if (
            completion.author_login != viewer_login
            or completion.body.count("<!-- rsi-task-bot:") != 1
            or match is None
        ):
            continue
        reset = by_id.get(match.group(1))
        if reset is None or (reset.created_at, reset.node_id) >= (
            completion.created_at,
            completion.node_id,
        ):
            continue
        candidates.append((reset, completion))
    return max(
        candidates,
        key=lambda item: (item[1].created_at, item[1].node_id),
        default=None,
    )


def reconcile_automatic_pass(
    state_before: TaskState | None,
    candidate: TaskState,
    marker: DiscussionComment,
    *,
    comments: Iterable[DiscussionComment] = (),
    authorized_actors: Iterable[tuple[str, int]] | None = None,
) -> ReconcilePlan:
    """Turn one already-verified schema-2 Pass marker into an idempotent start."""
    actors = (
        {(candidate.source.author_login, candidate.source.author_id)}
        if authorized_actors is None
        else set(authorized_actors)
    )
    latest_reset = _latest_authorized_reset(comments, actors)
    latest_completion = _latest_reset_completion(
        comments,
        discussion_node_id=candidate.source.discussion_node_id,
        viewer_login=marker.author_login,
    )
    barriers = tuple(
        item
        for item in (
            latest_reset,
            None if latest_completion is None else latest_completion[1],
        )
        if item is not None
    )
    if barriers and max(
        (item.created_at, item.node_id) for item in barriers
    ) > (marker.updated_at, marker.node_id):
        return ReconcilePlan(RunMode.NOOP, (), (), ())
    if marker.node_id in candidate.processed_comment_ids:
        return ReconcilePlan(RunMode.NOOP, (), (), ())
    if candidate.phase is Phase.PUBLISHED:
        return ReconcilePlan(RunMode.STATUS, (), (marker.node_id,), ())
    if (
        state_before is not None
        and state_before.phase is Phase.STALE_PROPOSAL
        and candidate.phase is Phase.ASSUMPTIONS
        and state_before.proposal.sha256 == candidate.proposal.sha256
    ):
        return ReconcilePlan(RunMode.ASSUME, (), (marker.node_id,), ())
    if (
        state_before is None
        or state_before.proposal.sha256 != candidate.proposal.sha256
    ):
        return ReconcilePlan(RunMode.ASSUME, (), (marker.node_id,), ())
    return ReconcilePlan(RunMode.NOOP, (), (), ())


def reconcile_commands(
    state: TaskState | None,
    comments: Iterable[DiscussionComment],
    source: Source | None = None,
    *,
    authorized_actors: Iterable[tuple[str, int]] | None = None,
    viewer_login: str | None = None,
) -> ReconcilePlan:
    """Turn newly eligible authored commands into one deterministic worker action."""
    all_comments = tuple(comments)
    if state is not None:
        try:
            state.to_dict()
        except (TypeError, ValueError):
            return ReconcilePlan(RunMode.NOOP, (), (), ())
    processed = set(state.processed_comment_ids) if state is not None else set()
    command_source = state.source if state is not None else source
    if command_source is None:
        return ReconcilePlan(RunMode.NOOP, (), (), ())
    actors = (
        {(command_source.author_login, command_source.author_id)}
        if authorized_actors is None
        else set(authorized_actors)
    )
    historical_ids: tuple[str, ...] = ()
    reset_boundary: tuple[str, str] | None = None
    if state is None:
        latest_reset = _latest_authorized_reset(all_comments, actors)
        completed = _latest_reset_completion(
            all_comments,
            discussion_node_id=command_source.discussion_node_id,
            viewer_login=viewer_login,
        )
        completion = None if completed is None else completed[1]
        if latest_reset is not None and (
            completion is None
            or (latest_reset.created_at, latest_reset.node_id)
            > (completion.created_at, completion.node_id)
        ):
            return ReconcilePlan(RunMode.NOOP, (), (), ())
        if completion is not None:
            reset_boundary = (completion.created_at, completion.node_id)
            historical_ids = tuple(
                comment.node_id
                for comment in sorted(
                    all_comments,
                    key=lambda item: (item.created_at, item.node_id),
                )
                if (comment.created_at, comment.node_id) <= reset_boundary
                and comment.updated_at == comment.created_at
                and parse_task_command(comment.body) is not None
            )
    eligible: list[tuple[DiscussionComment, TaskCommand]] = []
    for comment in all_comments:
        if (
            comment.node_id in processed
            or comment.updated_at != comment.created_at
            or (
                reset_boundary is not None
                and (comment.created_at, comment.node_id) <= reset_boundary
            )
        ):
            continue
        if (comment.author_login, comment.author_id) not in actors:
            continue
        command = parse_task_command(comment.body)
        if command is not None:
            eligible.append((comment, command))
    eligible.sort(key=lambda item: (item[0].created_at, item[0].node_id))
    if not eligible:
        if (
            state is not None
            and state.result in {None, FinalStatus.BLOCKED}
            and state.phase is Phase.CONFIRMED
            and state.confirmation.sha256 is not None
            and state.confirmation.confirmed_by_comment_id is not None
        ):
            return ReconcilePlan(RunMode.GENERATE, (), (), ())
        return ReconcilePlan(RunMode.NOOP, (), (), ())

    ids = tuple(comment.node_id for comment, _ in eligible)

    if state is None:
        processed_ids = (*historical_ids, *ids)
        start_index = next(
            (index for index, (_, command) in enumerate(eligible)
             if command.kind in {CommandKind.START, CommandKind.FEEDBACK}),
            None,
        )
        if start_index is None:
            return ReconcilePlan(
                RunMode.NOOP,
                (),
                processed_ids,
                processed_ids,
            )
        after_start = eligible[start_index:]
        feedback = tuple(command.feedback for _, command in after_start if command.kind is CommandKind.FEEDBACK)
        current_rejected = tuple(
            comment.node_id
            for index, (comment, command) in enumerate(eligible)
            if index < start_index or command.kind is CommandKind.CONFIRM
        )
        rejected = (*historical_ids, *current_rejected)
        return ReconcilePlan(RunMode.ASSUME, feedback, processed_ids, rejected)

    feedback = tuple(command.feedback for _, command in eligible if command.kind is CommandKind.FEEDBACK)
    confirms = tuple(comment.node_id for comment, command in eligible if command.kind is CommandKind.CONFIRM)
    starts = any(command.kind is CommandKind.START for _, command in eligible)
    status_ids = tuple(
        comment.node_id
        for comment, command in eligible
        if command.kind is not CommandKind.FEEDBACK
    )

    if state.phase is Phase.STALE_PROPOSAL:
        rejected = tuple(
            comment.node_id
            for comment, command in eligible
            if command.kind in {CommandKind.FEEDBACK, CommandKind.CONFIRM}
        )
        return ReconcilePlan(
            RunMode.STATUS if starts else RunMode.NOOP,
            (),
            ids,
            rejected,
        )

    if state.phase is Phase.CONFIRMED:
        if state.result not in {None, FinalStatus.BLOCKED}:
            return ReconcilePlan(
                RunMode.STATUS if starts else RunMode.NOOP,
                (),
                status_ids,
                confirms,
            )
        if feedback:
            return ReconcilePlan(RunMode.GENERATE, feedback, ids, confirms)
        return ReconcilePlan(RunMode.STATUS if starts else RunMode.NOOP, (), ids, confirms)
    if state.result is not None:
        if state.result is FinalStatus.BLOCKED and feedback:
            return ReconcilePlan(RunMode.REVISE, feedback, ids, confirms)
        successful = state.result in {
            FinalStatus.PASS,
            FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS,
        }
        if successful:
            reservation_present = state.publication.repository_id is not None
            immutable = state.phase is Phase.PUBLISHED or reservation_present
            if immutable:
                return ReconcilePlan(
                    RunMode.STATUS if starts or feedback else RunMode.NOOP,
                    (),
                    ids,
                    confirms,
                )
            if state.phase is Phase.PUBLISHING:
                if feedback:
                    return ReconcilePlan(RunMode.REVISE, feedback, ids, confirms)
                bound_id = state.confirmation.confirmed_by_comment_id
                bound = next(
                    (
                        comment
                        for comment in all_comments
                        if comment.node_id == bound_id
                    ),
                    None,
                )
                bound_command = (
                    None if bound is None else parse_task_command(bound.body)
                )
                bound_valid = (
                    bound is not None
                    and bound.updated_at == bound.created_at
                    and (bound.author_login, bound.author_id) in actors
                    and bound_command is not None
                    and bound_command.kind
                    in {CommandKind.START, CommandKind.FEEDBACK, CommandKind.CONFIRM}
                )
                if starts and not bound_valid:
                    return ReconcilePlan(RunMode.REVISE, (), ids, confirms)
        return ReconcilePlan(
            RunMode.STATUS if starts else RunMode.NOOP,
            (),
            status_ids if successful else ids,
            confirms,
        )
    if state.phase is not Phase.ASSUMPTIONS:
        return ReconcilePlan(RunMode.STATUS if starts else RunMode.NOOP, (), ids, confirms)
    if feedback:
        return ReconcilePlan(RunMode.REVISE, feedback, ids, confirms)
    completed_unbound = (
        state.confirmation.sha256 is not None
        and state.confirmation.confirmed_by_comment_id is None
    )
    if completed_unbound and (starts or confirms):
        return ReconcilePlan(RunMode.GENERATE, (), ids, ())
    if confirms:
        return ReconcilePlan(RunMode.STATUS if starts else RunMode.NOOP, (), ids, confirms)
    return ReconcilePlan(RunMode.STATUS if starts else RunMode.NOOP, (), ids, ())
