from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable

from .models import Approval, DiscussionComment, ReviewMarker

_MARKER = re.compile(r"<!-- rsi-proposal-review:(\{.*?\}) -->")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_SCHEMA_DECISIONS = {
    1: frozenset({"Reject", "Accept", "Strong Accept"}),
    2: frozenset({"Reject", "Pass"}),
}
_APPROVAL_DECISIONS = {
    1: frozenset({"Accept", "Strong Accept"}),
    2: frozenset({"Pass"}),
}
_MARKER_KEYS = frozenset({"schema", "decision", "proposal_sha256", "discussion_node_id"})


def canonical_proposal_hash(title: str, body: str) -> str:
    payload = json.dumps(
        {"title": title, "body": body},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def parse_review_marker_shape(
    body: str, discussion_node_id: str
) -> ReviewMarker | None:
    """Return one structurally recognizable marker for this Discussion."""
    matches = _MARKER.findall(body)
    if len(matches) != 1:
        return None
    raw = matches[0]
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    if raw != json.dumps(value, separators=(",", ":"), ensure_ascii=False):
        return None
    if not isinstance(value, dict) or set(value) != _MARKER_KEYS:
        return None
    schema = value["schema"]
    decision = value["decision"]
    proposal_sha256 = value["proposal_sha256"]
    marker_discussion_id = value["discussion_node_id"]
    if (
        type(schema) is not int
        or schema not in _SCHEMA_DECISIONS
        or not isinstance(decision, str)
        or not decision
        or not isinstance(proposal_sha256, str)
        or _SHA256.fullmatch(proposal_sha256) is None
        or not isinstance(marker_discussion_id, str)
        or marker_discussion_id != discussion_node_id
    ):
        return None
    return ReviewMarker(schema, decision, proposal_sha256, marker_discussion_id)


def parse_review_marker(body: str, discussion_node_id: str) -> ReviewMarker | None:
    """Return one current, structurally valid marker for this Discussion."""
    marker = parse_review_marker_shape(body, discussion_node_id)
    if marker is None or marker.decision not in _SCHEMA_DECISIONS[marker.schema]:
        return None
    return marker


def is_automatic_pass_authority(
    comment: DiscussionComment,
    approval: Approval,
    viewer_login: str,
    discussion_node_id: str,
) -> bool:
    marker = parse_review_marker(comment.body, discussion_node_id)
    return (
        marker is not None
        and marker.schema == 2
        and marker.decision == "Pass"
        and comment.node_id == approval.review_comment_id
        and comment.author_login == viewer_login
        and marker.proposal_sha256 == approval.sha256
        and marker.decision == approval.decision
    )


def select_current_approval(
    review_comments: Iterable[DiscussionComment],
    viewer_login: str,
    title: str,
    body: str,
    discussion_node_id: str,
) -> Approval | None:
    """Select a current eligible review authored by the verified viewer."""
    current_hash = canonical_proposal_hash(title, body)
    reviews: list[tuple[str, str, str, DiscussionComment, ReviewMarker]] = []
    for comment in review_comments:
        if comment.author_login != viewer_login:
            continue
        marker = parse_review_marker_shape(comment.body, discussion_node_id)
        if marker is not None:
            reviews.append((comment.updated_at, comment.created_at, comment.node_id, comment, marker))
    if not reviews:
        return None
    _, _, _, comment, marker = max(reviews)
    if (
        marker.proposal_sha256 != current_hash
        or marker.decision not in _APPROVAL_DECISIONS[marker.schema]
    ):
        return None
    return Approval(marker.proposal_sha256, marker.decision, comment.node_id)
