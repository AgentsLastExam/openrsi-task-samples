from __future__ import annotations

from .source import SOURCE

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

from .commands import parse_task_command
from .github_api import SOURCE_CATEGORY, SOURCE_REPOSITORY, Discussion
from .models import (
    Approval,
    CommandKind,
    DiscussionComment,
    FinalStatus,
    Phase,
    TaskState,
)
from .proposal import (
    canonical_proposal_hash,
    is_automatic_pass_authority,
    parse_review_marker,
    parse_review_marker_shape,
    select_current_approval,
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_COMMIT = re.compile(r"[0-9a-f]{40}\Z")


class AuthorityStatus(str, Enum):
    AUTHORIZED = "AUTHORIZED"
    STALE_PROPOSAL = "STALE_PROPOSAL"
    RECONFIRM_REQUIRED = "RECONFIRM_REQUIRED"
    REVISION_REQUIRED = "REVISION_REQUIRED"
    INELIGIBLE = "INELIGIBLE"
    TRANSIENT_FAILURE = "TRANSIENT_FAILURE"


@dataclass(frozen=True)
class PublicationAuthorityBinding:
    schema: int
    viewer_login: str
    marker_node_id: str
    marker_body_sha256: str
    marker_created_at: str
    marker_updated_at: str
    confirm_node_id: str
    confirm_body_sha256: str
    confirm_created_at: str
    confirm_updated_at: str
    validation_attestation_sha256: str
    task_tree_sha256: str
    public_commit: str

    def validate(self) -> None:
        strings = (
            self.viewer_login,
            self.marker_node_id,
            self.marker_created_at,
            self.marker_updated_at,
            self.confirm_node_id,
            self.confirm_created_at,
            self.confirm_updated_at,
        )
        if (
            self.schema != 1
            or type(self.schema) is not int
            or any(not isinstance(value, str) or not value for value in strings)
        ):
            raise ValueError("publication authority binding was invalid")
        for digest in (
            self.marker_body_sha256,
            self.confirm_body_sha256,
            self.validation_attestation_sha256,
            self.task_tree_sha256,
        ):
            if not isinstance(digest, str) or _SHA256.fullmatch(digest) is None:
                raise ValueError("publication authority binding was invalid")
        if _COMMIT.fullmatch(self.public_commit) is None:
            raise ValueError("publication authority binding was invalid")

    def to_dict(self) -> dict[str, object]:
        self.validate()
        return {
            "schema": self.schema,
            "viewer_login": self.viewer_login,
            "marker": {
                "node_id": self.marker_node_id,
                "body_sha256": self.marker_body_sha256,
                "created_at": self.marker_created_at,
                "updated_at": self.marker_updated_at,
            },
            "confirmation": {
                "node_id": self.confirm_node_id,
                "body_sha256": self.confirm_body_sha256,
                "created_at": self.confirm_created_at,
                "updated_at": self.confirm_updated_at,
            },
            "validation_attestation_sha256": self.validation_attestation_sha256,
            "task_tree_sha256": self.task_tree_sha256,
            "public_commit": self.public_commit,
        }

    @classmethod
    def from_dict(cls, value: object) -> PublicationAuthorityBinding:
        if not isinstance(value, dict) or set(value) != {
            "schema",
            "viewer_login",
            "marker",
            "confirmation",
            "validation_attestation_sha256",
            "task_tree_sha256",
            "public_commit",
        }:
            raise ValueError("publication authority binding was invalid")
        marker = value["marker"]
        confirmation = value["confirmation"]
        keys = {"node_id", "body_sha256", "created_at", "updated_at"}
        if (
            not isinstance(marker, dict)
            or set(marker) != keys
            or not isinstance(confirmation, dict)
            or set(confirmation) != keys
        ):
            raise ValueError("publication authority binding was invalid")
        binding = cls(
            value["schema"],
            value["viewer_login"],
            marker["node_id"],
            marker["body_sha256"],
            marker["created_at"],
            marker["updated_at"],
            confirmation["node_id"],
            confirmation["body_sha256"],
            confirmation["created_at"],
            confirmation["updated_at"],
            value["validation_attestation_sha256"],
            value["task_tree_sha256"],
            value["public_commit"],
        )
        binding.validate()
        return binding


def _body_hash(comment: DiscussionComment) -> str:
    return hashlib.sha256(comment.body.encode("utf-8")).hexdigest()


def valid_authored_task_command(
    comment: DiscussionComment,
    authorized_actors: frozenset[tuple[str, int]] | None,
) -> bool:
    parsed = parse_task_command(comment.body)
    return (
        comment.updated_at == comment.created_at
        and (
            authorized_actors is None
            or (comment.author_login, comment.author_id) in authorized_actors
        )
        and parsed is not None
        and parsed.kind
        in {CommandKind.START, CommandKind.FEEDBACK, CommandKind.CONFIRM}
    )


def trigger_authority_kind(
    comment: DiscussionComment,
    approval: Approval | None,
    viewer_login: str,
    discussion_node_id: str,
    authorized_actors: frozenset[tuple[str, int]] | None,
) -> str | None:
    """Classify one exact bound authority without inferring an automatic trigger."""
    if approval is not None and is_automatic_pass_authority(
        comment,
        approval,
        viewer_login,
        discussion_node_id,
    ):
        return "proposal_pass"
    if valid_authored_task_command(comment, authorized_actors):
        return "comment"
    return None


def _source_matches(state: TaskState, discussion: Discussion) -> bool:
    source = state.source
    return (
        discussion.repository == SOURCE_REPOSITORY
        and discussion.repository_name == SOURCE.name
        and discussion.number == source.discussion_number
        and discussion.node_id == source.discussion_node_id
        and discussion.url == source.discussion_url
        and discussion.category_name == SOURCE_CATEGORY
        and discussion.author_login == source.author_login
        and discussion.author_id == source.author_id
    )


def build_publication_authority_binding(
    *,
    state: TaskState,
    comments: Sequence[DiscussionComment],
    viewer_login: str,
    validation_attestation_sha256: str,
    task_tree_sha256: str,
) -> PublicationAuthorityBinding:
    state.to_dict()
    markers = [
        comment
        for comment in comments
        if comment.node_id == state.proposal.review_comment_id
        and comment.author_login == viewer_login
    ]
    confirmations = [
        comment
        for comment in comments
        if comment.node_id == state.confirmation.confirmed_by_comment_id
    ]
    if len(markers) != 1 or len(confirmations) != 1:
        raise ValueError("publication authority source snapshot was invalid")
    marker = markers[0]
    confirmation = confirmations[0]
    authority_kind = trigger_authority_kind(
        confirmation,
        state.proposal,
        viewer_login,
        state.source.discussion_node_id,
        None,
    )
    if (
        authority_kind is None
        or parse_review_marker(marker.body, state.source.discussion_node_id) is None
    ):
        raise ValueError("publication authority source snapshot was invalid")
    binding = PublicationAuthorityBinding(
        1,
        viewer_login,
        marker.node_id,
        _body_hash(marker),
        marker.created_at,
        marker.updated_at,
        confirmation.node_id,
        _body_hash(confirmation),
        confirmation.created_at,
        confirmation.updated_at,
        validation_attestation_sha256,
        task_tree_sha256,
        state.public.commit,
    )
    binding.validate()
    return binding


def evaluate_publication_authority(
    *,
    state: TaskState,
    binding: PublicationAuthorityBinding,
    discussion: Discussion,
    comments: Sequence[DiscussionComment],
    viewer_login: str,
    authorized_actors: frozenset[tuple[str, int]],
    validation_attestation_sha256: str,
    task_tree_sha256: str,
    public_commit: str,
) -> AuthorityStatus:
    try:
        state.to_dict()
        binding.validate()
        if (
            type(authorized_actors) is not frozenset
            or not authorized_actors
            or any(
                type(actor) is not tuple
                or len(actor) != 2
                or not isinstance(actor[0], str)
                or not actor[0]
                or type(actor[1]) is not int
                or actor[1] <= 0
                for actor in authorized_actors
            )
        ):
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        return AuthorityStatus.INELIGIBLE
    if (
        state.phase is not Phase.PUBLISHING
        or state.result
        not in {FinalStatus.PASS, FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS}
        or not _source_matches(state, discussion)
        or viewer_login != binding.viewer_login
        or state.public.commit != public_commit
        or binding.public_commit != public_commit
        or binding.validation_attestation_sha256 != validation_attestation_sha256
        or binding.task_tree_sha256 != task_tree_sha256
    ):
        return AuthorityStatus.INELIGIBLE

    if (
        canonical_proposal_hash(discussion.title, discussion.body)
        != state.proposal.sha256
    ):
        return AuthorityStatus.STALE_PROPOSAL

    reviews: list[tuple[str, str, str, DiscussionComment, object]] = []
    for comment in comments:
        if comment.author_login != viewer_login:
            continue
        marker = parse_review_marker_shape(comment.body, discussion.node_id)
        if marker is not None:
            reviews.append(
                (
                    comment.updated_at,
                    comment.created_at,
                    comment.node_id,
                    comment,
                    marker,
                )
            )
    if not reviews:
        return AuthorityStatus.STALE_PROPOSAL
    _, _, _, marker_comment, marker = max(reviews)
    if marker_comment.node_id != state.proposal.review_comment_id:
        latest_approval = select_current_approval(
            comments,
            viewer_login,
            discussion.title,
            discussion.body,
            discussion.node_id,
        )
        if (
            latest_approval is not None
            and latest_approval.review_comment_id == marker_comment.node_id
        ):
            return AuthorityStatus.RECONFIRM_REQUIRED
        return AuthorityStatus.STALE_PROPOSAL
    if (
        marker.proposal_sha256 != state.proposal.sha256
        or marker.decision != state.proposal.decision
    ):
        return AuthorityStatus.STALE_PROPOSAL
    if (
        marker_comment.node_id != binding.marker_node_id
        or _body_hash(marker_comment) != binding.marker_body_sha256
        or marker_comment.created_at != binding.marker_created_at
        or marker_comment.updated_at != binding.marker_updated_at
    ):
        return AuthorityStatus.RECONFIRM_REQUIRED

    confirm_id = state.confirmation.confirmed_by_comment_id
    confirmation = next(
        (comment for comment in comments if comment.node_id == confirm_id), None
    )
    if confirmation is None:
        return AuthorityStatus.RECONFIRM_REQUIRED
    authority_kind = trigger_authority_kind(
        confirmation,
        state.proposal,
        viewer_login,
        state.source.discussion_node_id,
        authorized_actors,
    )
    if (
        confirmation.node_id != binding.confirm_node_id
        or authority_kind is None
        or _body_hash(confirmation) != binding.confirm_body_sha256
        or confirmation.created_at != binding.confirm_created_at
        or confirmation.updated_at != binding.confirm_updated_at
    ):
        return AuthorityStatus.RECONFIRM_REQUIRED

    confirm_order = (
        confirmation.updated_at
        if authority_kind == "proposal_pass"
        else confirmation.created_at,
        confirmation.node_id,
    )
    reservation_present = state.publication.repository_id is not None
    for comment in comments:
        if (
            (comment.created_at, comment.node_id) <= confirm_order
            or comment.node_id in state.processed_comment_ids
            or (comment.author_login, comment.author_id) not in authorized_actors
            or comment.updated_at != comment.created_at
        ):
            continue
        command = parse_task_command(comment.body)
        if command is None:
            continue
        if command.kind is CommandKind.FEEDBACK and not reservation_present:
            return AuthorityStatus.REVISION_REQUIRED
        if command.kind is CommandKind.CONFIRM:
            return AuthorityStatus.RECONFIRM_REQUIRED
    return AuthorityStatus.AUTHORIZED
