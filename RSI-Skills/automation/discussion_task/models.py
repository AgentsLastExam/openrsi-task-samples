from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

AUTOMATIC_FLOW_BASE_SKILLS_COMMIT = "cd4f785b007ee156917c825456c0ea96cd9f5683"


class CommandKind(str, Enum):
    START = "START"
    FEEDBACK = "FEEDBACK"
    CONFIRM = "CONFIRM"


class RunMode(str, Enum):
    NOOP = "NOOP"
    STATUS = "STATUS"
    ASSUME = "ASSUME"
    REVISE = "REVISE"
    GENERATE = "GENERATE"


class FinalStatus(str, Enum):
    PASS = "PASS"
    REVIEWED_WITH_FINAL_CORRECTIONS = "REVIEWED_WITH_FINAL_CORRECTIONS"
    BLOCKED = "BLOCKED"


class Phase(str, Enum):
    ASSUMPTIONS = "ASSUMPTIONS"
    STALE_PROPOSAL = "STALE_PROPOSAL"
    CONFIRMED = "CONFIRMED"
    GENERATING = "GENERATING"
    REVIEWING = "REVIEWING"
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"


@dataclass(frozen=True)
class TaskCommand:
    kind: CommandKind
    feedback: str = ""


@dataclass(frozen=True)
class DiscussionComment:
    node_id: str
    body: str
    author_login: str
    author_id: int
    created_at: str
    updated_at: str
    reply_to_node_id: str | None = None
    viewer_can_delete: bool = False


@dataclass(frozen=True)
class ReviewMarker:
    schema: int
    decision: str
    proposal_sha256: str
    discussion_node_id: str


@dataclass(frozen=True)
class Approval:
    sha256: str
    decision: str
    review_comment_id: str


@dataclass(frozen=True)
class Source:
    repository: str
    discussion_number: int
    discussion_node_id: str
    discussion_url: str
    author_login: str
    author_id: int


@dataclass(frozen=True)
class Skills:
    repository: str
    commit: str


@dataclass(frozen=True)
class PublicRevision:
    repository: str
    commit: str


@dataclass(frozen=True)
class Confirmation:
    version: int
    sha256: str | None
    confirmed_by_comment_id: str | None


@dataclass(frozen=True)
class Publication:
    repository_name: str | None
    repository_id: str | None
    repository_url: str | None
    task_tree_sha256: str | None


@dataclass(frozen=True)
class TaskState:
    schema: int
    source: Source
    proposal: Approval
    skills: Skills
    public: PublicRevision
    phase: Phase
    result: FinalStatus | None
    processed_comment_ids: tuple[str, ...]
    confirmation: Confirmation
    publication: Publication

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> TaskState:
        from .state import task_state_from_dict

        return task_state_from_dict(value)

    def to_dict(self) -> dict[str, Any]:
        from .state import task_state_to_dict

        return task_state_to_dict(self)

    def with_confirmation(self, confirmation_bytes: bytes, comment_id: str) -> TaskState:
        from .state import task_state_with_confirmation

        return task_state_with_confirmation(self, confirmation_bytes, comment_id)

    def with_completed_review(self, confirmation_bytes: bytes) -> TaskState:
        from .state import task_state_with_completed_review

        return task_state_with_completed_review(self, confirmation_bytes)

    def bind_confirmation(self, comment_id: str) -> TaskState:
        from .state import task_state_bind_confirmation

        return task_state_bind_confirmation(self, comment_id)

    def with_proposal(self, proposal: Approval) -> TaskState:
        from .state import task_state_with_proposal

        return task_state_with_proposal(self, proposal)


@dataclass(frozen=True)
class ReconcilePlan:
    mode: RunMode
    feedback: tuple[str, ...]
    processed_comment_ids: tuple[str, ...]
    rejected_command_ids: tuple[str, ...]
