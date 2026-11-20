from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from enum import Enum

from automation.repository_identity import canonical_task_url

from .generated_tree import repository_name
from .models import Confirmation, FinalStatus, Phase, Publication, TaskState

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_REPOSITORY_ID = re.compile(r"[1-9][0-9]*\Z")


class PublicationAction(str, Enum):
    NONE = "NONE"
    RESUME = "RESUME"
    REPLY = "REPLY"


@dataclass(frozen=True)
class PublicationInspection:
    action: PublicationAction
    repository_name: str
    task_tree_sha256: str
    public_commit: str


@dataclass(frozen=True)
class RepositoryReservation:
    schema: int
    repository_name: str
    repository_id: str
    repository_url: str
    task_tree_sha256: str
    publication_key: str

    def validate(self) -> None:
        if (
            type(self.schema) is not int
            or self.schema != 1
            or not isinstance(self.repository_name, str)
            or not self.repository_name
            or _REPOSITORY_ID.fullmatch(self.repository_id) is None
            or self.repository_url
            != f"https://github.com/OpenRSI-Foundation/{self.repository_name}"
            or _SHA256.fullmatch(self.task_tree_sha256) is None
            or _SHA256.fullmatch(self.publication_key) is None
        ):
            raise ValueError("repository reservation was invalid")

    def to_dict(self) -> dict[str, object]:
        self.validate()
        return {
            "schema": self.schema,
            "repository_name": self.repository_name,
            "repository_id": self.repository_id,
            "repository_url": self.repository_url,
            "task_tree_sha256": self.task_tree_sha256,
            "publication_key": self.publication_key,
        }

    @classmethod
    def from_dict(cls, value: object) -> RepositoryReservation:
        keys = {
            "schema",
            "repository_name",
            "repository_id",
            "repository_url",
            "task_tree_sha256",
            "publication_key",
        }
        if not isinstance(value, dict) or set(value) != keys:
            raise ValueError("repository reservation was invalid")
        value = dict(value, repository_url=canonical_task_url(
            value["repository_url"], value["repository_name"]
        ))
        reservation = cls(
            *(
                value[key]
                for key in (
                    "schema",
                    "repository_name",
                    "repository_id",
                    "repository_url",
                    "task_tree_sha256",
                    "publication_key",
                )
            )
        )
        reservation.validate()
        return reservation


def publication_key(state: TaskState, slug: str, task_tree_sha256: str) -> str:
    state.to_dict()
    name = repository_name(slug, state.source.discussion_number)
    if _SHA256.fullmatch(task_tree_sha256) is None:
        raise ValueError("publication task hash was invalid")
    value = {
        "repository_name": name,
        "source": {
            "discussion_number": state.source.discussion_number,
            "discussion_node_id": state.source.discussion_node_id,
        },
        "proposal_sha256": state.proposal.sha256,
        "confirmation": {
            "version": state.confirmation.version,
            "sha256": state.confirmation.sha256,
            "comment_id": state.confirmation.confirmed_by_comment_id,
        },
        "skills_commit": state.skills.commit,
        "public_commit": state.public.commit,
        "task_tree_sha256": task_tree_sha256,
    }
    body = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def inspect_publication(
    state: TaskState, *, slug: str, task_tree_sha256: str
) -> PublicationInspection:
    state.to_dict()
    name = repository_name(slug, state.source.discussion_number)
    if _SHA256.fullmatch(task_tree_sha256) is None:
        raise ValueError("publication task hash was invalid")
    successful = state.result in {
        FinalStatus.PASS,
        FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS,
    }
    action = PublicationAction.NONE
    if successful and state.phase is Phase.PUBLISHING:
        action = PublicationAction.RESUME
    elif successful and state.phase is Phase.PUBLISHED:
        action = PublicationAction.REPLY
    if (
        action is not PublicationAction.NONE
        and state.publication.repository_name
        not in {
            None,
            name,
        }
    ):
        raise ValueError("publication State repository did not match")
    if state.publication.task_tree_sha256 not in {None, task_tree_sha256}:
        raise ValueError("publication State task hash did not match")
    return PublicationInspection(action, name, task_tree_sha256, state.public.commit)


def apply_publication_reservation(
    state: TaskState,
    reservation: RepositoryReservation,
    *,
    slug: str,
    expected_publication_key: str,
) -> TaskState:
    state.to_dict()
    reservation.validate()
    expected_name = repository_name(slug, state.source.discussion_number)
    if (
        state.phase is not Phase.PUBLISHING
        or state.result
        not in {FinalStatus.PASS, FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS}
        or reservation.repository_name != expected_name
        or reservation.publication_key != expected_publication_key
        or expected_publication_key
        != publication_key(state, slug, reservation.task_tree_sha256)
    ):
        raise ValueError("repository reservation did not match publication")
    publication = Publication(
        reservation.repository_name,
        reservation.repository_id,
        reservation.repository_url,
        reservation.task_tree_sha256,
    )
    if state.publication == publication:
        return state
    if any(
        value is not None
        for value in (
            state.publication.repository_name,
            state.publication.repository_id,
            state.publication.repository_url,
            state.publication.task_tree_sha256,
        )
    ):
        raise ValueError("State already had a different repository reservation")
    updated = replace(state, publication=publication)
    updated.to_dict()
    return updated


def finalize_publication(
    state: TaskState,
    reservation: RepositoryReservation,
    *,
    slug: str,
) -> TaskState:
    state.to_dict()
    reservation.validate()
    expected = Publication(
        reservation.repository_name,
        reservation.repository_id,
        reservation.repository_url,
        reservation.task_tree_sha256,
    )
    if (
        reservation.repository_name
        != repository_name(slug, state.source.discussion_number)
        or state.publication != expected
    ):
        raise ValueError("repository reservation did not match final State")
    if state.phase is Phase.PUBLISHED:
        return state
    if state.phase is not Phase.PUBLISHING:
        raise ValueError("State was not awaiting publication finalization")
    updated = replace(state, phase=Phase.PUBLISHED)
    updated.to_dict()
    return updated


def invalidate_publication_authority(state: TaskState, status: str) -> TaskState:
    state.to_dict()
    if state.phase is not Phase.PUBLISHING or any(
        value is not None
        for value in (
            state.publication.repository_name,
            state.publication.repository_id,
            state.publication.repository_url,
            state.publication.task_tree_sha256,
        )
    ):
        raise ValueError(
            "publication authority can only be invalidated before reservation"
        )
    if status == "STALE_PROPOSAL":
        confirmation = Confirmation(state.confirmation.version, None, None)
        phase = Phase.STALE_PROPOSAL
    elif status in {"RECONFIRM_REQUIRED", "REVISION_REQUIRED"}:
        confirmation = replace(state.confirmation, confirmed_by_comment_id=None)
        phase = Phase.ASSUMPTIONS
    else:
        raise ValueError("publication authority status was not actionable")
    updated = replace(
        state,
        phase=phase,
        result=None,
        confirmation=confirmation,
        publication=Publication(None, None, None, None),
    )
    updated.to_dict()
    return updated
