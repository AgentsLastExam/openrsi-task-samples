from __future__ import annotations

from .source import SOURCE

import hashlib
import re
from dataclasses import replace
from typing import Any
from urllib.parse import urlparse

from automation.repository_identity import canonical_repository, canonical_task_url

from .models import (
    Approval,
    Confirmation,
    FinalStatus,
    Phase,
    Publication,
    PublicRevision,
    Skills,
    Source,
    TaskState,
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
_DISCUSSION_URL = re.compile(r"https://github\.com/" + re.escape(SOURCE.repository) + r"/discussions/[1-9][0-9]*\Z")
_NODE_ID = re.compile(r"[A-Za-z0-9_-]+\Z")
_REPOSITORY_ID = re.compile(r"[1-9][0-9]*\Z")


def _exact_dict(value: Any, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("State object has missing or unknown keys")
    return value


def _string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _positive_int(value: Any, name: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _hash(value: Any, name: str, *, nullable: bool = False) -> str | None:
    if nullable and value is None:
        return None
    value = _string(value, name)
    if _SHA256.fullmatch(value) is None:
        raise ValueError(f"{name} must be a lowercase SHA-256")
    return value


def _validate_source(value: Any) -> Source:
    item = _exact_dict(value, {"repository", "discussion_number", "discussion_node_id", "discussion_url", "author_login", "author_id"})
    # Persisted states predate the repository rename. Normalize only its exact
    # former identity, retaining the discussion-number and URL consistency checks.
    repository = canonical_repository(_string(item["repository"], "source.repository"))
    if repository != item["repository"]:
        old_url = f"https://github.com/{item['repository']}/discussions/{item['discussion_number']}"
        if item["discussion_url"] != old_url:
            raise ValueError("source identity is inconsistent")
        item = dict(item, repository=repository, discussion_url=f"https://github.com/{repository}/discussions/{item['discussion_number']}")
    if item["repository"] != SOURCE.repository:
        raise ValueError("source.repository is invalid")
    url = _string(item["discussion_url"], "source.discussion_url")
    if _DISCUSSION_URL.fullmatch(url) is None:
        raise ValueError("source.discussion_url is invalid")
    source = Source(
        item["repository"],
        _positive_int(item["discussion_number"], "source.discussion_number"),
        _string(item["discussion_node_id"], "source.discussion_node_id"),
        url,
        _string(item["author_login"], "source.author_login"),
        _positive_int(item["author_id"], "source.author_id"),
    )
    if (
        _NODE_ID.fullmatch(source.discussion_node_id) is None
        or source.discussion_url
        != f"https://github.com/{SOURCE.repository}/discussions/{source.discussion_number}"
    ):
        raise ValueError("source identity is inconsistent")
    return source


def _validate_approval(value: Any) -> Approval:
    item = _exact_dict(value, {"sha256", "decision", "review_comment_id"})
    decision = item["decision"]
    if decision not in {"Pass", "Accept", "Strong Accept"}:
        raise ValueError("proposal.decision is invalid")
    approval = Approval(_hash(item["sha256"], "proposal.sha256"), decision, _string(item["review_comment_id"], "proposal.review_comment_id"))
    if _NODE_ID.fullmatch(approval.review_comment_id) is None:
        raise ValueError("proposal.review_comment_id is invalid")
    return approval


def _validate_skills(value: Any) -> Skills:
    item = _exact_dict(value, {"repository", "commit"})
    item = dict(item, repository=canonical_repository(_string(item["repository"], "skills.repository")))
    if item["repository"] != "OpenRSI-Foundation/RSI-Skills":
        raise ValueError("skills.repository is invalid")
    commit = _string(item["commit"], "skills.commit")
    if _COMMIT.fullmatch(commit) is None:
        raise ValueError("skills.commit is invalid")
    return Skills(item["repository"], commit)


def _validate_public(value: Any) -> PublicRevision:
    item = _exact_dict(value, {"repository", "commit"})
    item = dict(item, repository=canonical_repository(_string(item["repository"], "public.repository")))
    if item["repository"] != "OpenRSI-Foundation/OpenRSI-Index":
        raise ValueError("public.repository is invalid")
    commit = _string(item["commit"], "public.commit")
    if _COMMIT.fullmatch(commit) is None:
        raise ValueError("public.commit is invalid")
    return PublicRevision(item["repository"], commit)


def _validate_confirmation(value: Any) -> Confirmation:
    item = _exact_dict(value, {"version", "sha256", "confirmed_by_comment_id"})
    version = item["version"]
    if type(version) is not int or version < 0:
        raise ValueError("confirmation.version is invalid")
    comment_id = item["confirmed_by_comment_id"]
    if comment_id is not None:
        comment_id = _string(comment_id, "confirmation.confirmed_by_comment_id")
        if _NODE_ID.fullmatch(comment_id) is None:
            raise ValueError("confirmation.confirmed_by_comment_id is invalid")
    return Confirmation(version, _hash(item["sha256"], "confirmation.sha256", nullable=True), comment_id)


def _nullable_string(value: Any, name: str) -> str | None:
    return None if value is None else _string(value, name)


def _validate_publication(value: Any) -> Publication:
    item = _exact_dict(value, {"repository_name", "repository_id", "repository_url", "task_tree_sha256"})
    repository_url = canonical_task_url(
        _nullable_string(item["repository_url"], "publication.repository_url"),
        item["repository_name"],
    )
    if repository_url is not None and not urlparse(repository_url).scheme:
        raise ValueError("publication.repository_url is not a URI")
    return Publication(
        _nullable_string(item["repository_name"], "publication.repository_name"),
        _nullable_string(item["repository_id"], "publication.repository_id"),
        repository_url,
        _hash(item["task_tree_sha256"], "publication.task_tree_sha256", nullable=True),
    )


def _publication_empty(publication: Publication) -> bool:
    return all(
        value is None
        for value in (
            publication.repository_name,
            publication.repository_id,
            publication.repository_url,
            publication.task_tree_sha256,
        )
    )


def _publication_complete(publication: Publication, source: Source) -> bool:
    values = (
        publication.repository_name,
        publication.repository_id,
        publication.repository_url,
        publication.task_tree_sha256,
    )
    if any(value is None for value in values):
        return False
    assert publication.repository_name is not None
    assert publication.repository_id is not None
    assert publication.repository_url is not None
    return (
        publication.repository_name.endswith(f"-d{source.discussion_number}")
        and _REPOSITORY_ID.fullmatch(publication.repository_id) is not None
        and publication.repository_url
        == f"https://github.com/OpenRSI-Foundation/{publication.repository_name}"
    )


def _validate_lifecycle(state: TaskState) -> None:
    confirmation = state.confirmation
    empty_publication = _publication_empty(state.publication)
    complete_publication = _publication_complete(state.publication, state.source)
    successful = state.result in {
        FinalStatus.PASS,
        FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS,
    }
    unbound = confirmation.confirmed_by_comment_id is None
    reviewed = confirmation.sha256 is not None and confirmation.version >= 1
    bound = reviewed and confirmation.confirmed_by_comment_id is not None
    if confirmation.version == 0 and confirmation.sha256 is not None:
        raise ValueError("confirmation lifecycle is inconsistent")
    if confirmation.confirmed_by_comment_id is not None and confirmation.sha256 is None:
        raise ValueError("confirmation lifecycle is inconsistent")

    valid = False
    if state.phase is Phase.ASSUMPTIONS:
        valid = (
            state.result in {None, FinalStatus.BLOCKED}
            and unbound
            and empty_publication
            and (state.result is not FinalStatus.BLOCKED or confirmation.sha256 is None)
        )
    elif state.phase is Phase.STALE_PROPOSAL:
        valid = (
            state.result is None
            and confirmation.sha256 is None
            and unbound
            and empty_publication
        )
    elif state.phase is Phase.CONFIRMED:
        valid = state.result in {None, FinalStatus.BLOCKED} and bound and empty_publication
    elif state.phase in {Phase.GENERATING, Phase.REVIEWING}:
        valid = state.result is None and bound and empty_publication
    elif state.phase is Phase.PUBLISHING:
        valid = successful and bound and (empty_publication or complete_publication)
    elif state.phase is Phase.PUBLISHED:
        valid = successful and bound and complete_publication
    if not valid:
        raise ValueError("State lifecycle fields are inconsistent")


def task_state_from_dict(value: dict[str, Any]) -> TaskState:
    item = _exact_dict(value, {"schema", "source", "proposal", "skills", "public", "phase", "result", "commands", "confirmation", "publication"})
    if type(item["schema"]) is not int or item["schema"] != 1:
        raise ValueError("schema must be 1")
    commands = _exact_dict(item["commands"], {"processed_comment_ids"})
    ids = commands["processed_comment_ids"]
    if not isinstance(ids, list) or any(not isinstance(node_id, str) or not node_id for node_id in ids) or len(ids) != len(set(ids)):
        raise ValueError("commands.processed_comment_ids is invalid")
    try:
        phase = Phase(item["phase"])
    except (TypeError, ValueError) as error:
        raise ValueError("phase is invalid") from error
    try:
        result = None if item["result"] is None else FinalStatus(item["result"])
    except (TypeError, ValueError) as error:
        raise ValueError("result is invalid") from error
    state = TaskState(
        schema=1,
        source=_validate_source(item["source"]),
        proposal=_validate_approval(item["proposal"]),
        skills=_validate_skills(item["skills"]),
        public=_validate_public(item["public"]),
        phase=phase,
        result=result,
        processed_comment_ids=tuple(ids),
        confirmation=_validate_confirmation(item["confirmation"]),
        publication=_validate_publication(item["publication"]),
    )
    _validate_lifecycle(state)
    return state


def task_state_to_dict(self: TaskState) -> dict[str, Any]:
    value = {
        "schema": self.schema,
        "source": {
            "repository": self.source.repository,
            "discussion_number": self.source.discussion_number,
            "discussion_node_id": self.source.discussion_node_id,
            "discussion_url": self.source.discussion_url,
            "author_login": self.source.author_login,
            "author_id": self.source.author_id,
        },
        "proposal": {"sha256": self.proposal.sha256, "decision": self.proposal.decision, "review_comment_id": self.proposal.review_comment_id},
        "skills": {"repository": self.skills.repository, "commit": self.skills.commit},
        "public": {"repository": self.public.repository, "commit": self.public.commit},
        "phase": self.phase.value,
        "result": None if self.result is None else self.result.value,
        "commands": {"processed_comment_ids": list(self.processed_comment_ids)},
        "confirmation": {
            "version": self.confirmation.version,
            "sha256": self.confirmation.sha256,
            "confirmed_by_comment_id": self.confirmation.confirmed_by_comment_id,
        },
        "publication": {
            "repository_name": self.publication.repository_name,
            "repository_id": self.publication.repository_id,
            "repository_url": self.publication.repository_url,
            "task_tree_sha256": self.publication.task_tree_sha256,
        },
    }
    task_state_from_dict(value)
    return value


def task_state_with_completed_review(self: TaskState, confirmation_bytes: bytes) -> TaskState:
    if not isinstance(confirmation_bytes, bytes):
        raise TypeError("confirmation_bytes must be exact UTF-8 file bytes")
    if self.phase is not Phase.ASSUMPTIONS or self.result is not None:
        raise ValueError("only active assumptions may complete review")
    updated = replace(
        self,
        phase=Phase.ASSUMPTIONS,
        confirmation=Confirmation(
            version=self.confirmation.version + 1,
            sha256=hashlib.sha256(confirmation_bytes).hexdigest(),
            confirmed_by_comment_id=None,
        ),
    )
    updated.to_dict()
    return updated


def task_state_bind_confirmation(self: TaskState, comment_id: str) -> TaskState:
    _string(comment_id, "confirmed_by_comment_id")
    if (
        self.phase is not Phase.ASSUMPTIONS
        or self.confirmation.sha256 is None
        or self.confirmation.confirmed_by_comment_id is not None
    ):
        raise ValueError("only the latest completed unconfirmed review can be confirmed")
    updated = replace(
        self,
        phase=Phase.CONFIRMED,
        confirmation=replace(self.confirmation, confirmed_by_comment_id=comment_id),
    )
    updated.to_dict()
    return updated


def task_state_with_confirmation(self: TaskState, confirmation_bytes: bytes, comment_id: str) -> TaskState:
    """Compatibility helper for callers that complete and bind in one action."""
    return task_state_bind_confirmation(task_state_with_completed_review(self, confirmation_bytes), comment_id)


def task_state_with_proposal(self: TaskState, proposal: Approval) -> TaskState:
    self.to_dict()
    if proposal.sha256 == self.proposal.sha256:
        updated = replace(self, proposal=proposal)
        updated.to_dict()
        return updated
    updated = replace(
        self,
        proposal=proposal,
        phase=Phase.ASSUMPTIONS,
        result=None,
        confirmation=Confirmation(self.confirmation.version, None, None),
        publication=Publication(None, None, None, None),
    )
    updated.to_dict()
    return updated
