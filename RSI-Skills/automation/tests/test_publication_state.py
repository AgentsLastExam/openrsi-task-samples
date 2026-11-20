from __future__ import annotations

import importlib

import pytest

from automation.discussion_task.models import TaskState


def _state(
    *,
    phase: str = "PUBLISHING",
    reserved: bool = False,
    proposal_decision: str = "Accept",
) -> TaskState:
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
                "sha256": "a" * 64,
                "decision": proposal_decision,
                "review_comment_id": "DC_review",
            },
            "skills": {
                "repository": "OpenRSI-Foundation/RSI-Skills",
                "commit": "b" * 40,
            },
            "public": {
                "repository": "OpenRSI-Foundation/OpenRSI-Index",
                "commit": "c" * 40,
            },
            "phase": phase,
            "result": "PASS",
            "commands": {"processed_comment_ids": ["DC_confirm"]},
            "confirmation": {
                "version": 1,
                "sha256": "d" * 64,
                "confirmed_by_comment_id": "DC_confirm",
            },
            "publication": {
                "repository_name": "safe-task-d128" if reserved else None,
                "repository_id": "9001" if reserved else None,
                "repository_url": (
                    "https://github.com/OpenRSI-Foundation/safe-task-d128" if reserved else None
                ),
                "task_tree_sha256": "e" * 64 if reserved else None,
            },
        }
    )


def _module() -> object:
    return importlib.import_module("automation.discussion_task.publication_state")


def test_inspect_publication_resumes_from_durable_state_not_current_event_mode() -> (
    None
):
    module = _module()
    pending = module.inspect_publication(
        _state(), slug="safe-task", task_tree_sha256="e" * 64
    )
    reserved = module.inspect_publication(
        _state(reserved=True), slug="safe-task", task_tree_sha256="e" * 64
    )
    published = module.inspect_publication(
        _state(phase="PUBLISHED", reserved=True),
        slug="safe-task",
        task_tree_sha256="e" * 64,
    )

    assert pending.action.value == "RESUME"
    assert pending.repository_name == "safe-task-d128"
    assert reserved.action.value == "RESUME"
    assert published.action.value == "REPLY"


def test_schema_two_pass_proposal_decision_round_trips_in_schema_one_state() -> None:
    current = _state(proposal_decision="Pass")

    serialized = current.to_dict()

    assert serialized["schema"] == 1
    assert serialized["proposal"] == {
        "sha256": "a" * 64,
        "decision": "Pass",
        "review_comment_id": "DC_review",
    }
    assert TaskState.from_dict(serialized) == current


@pytest.mark.parametrize(
    ("phase", "expected"),
    [("PUBLISHING", "RESUME"), ("PUBLISHED", "REPLY")],
)
def test_ordinary_duplicate_with_no_generation_outputs_uses_durable_state(
    phase: str, expected: str
) -> None:
    module = _module()
    current_event_outputs = {
        "slug": "",
        "validation_attestation_sha256": "",
        "task_tree_sha256": "",
    }
    durable = _state(phase=phase, reserved=True)

    assert not any(current_event_outputs.values())
    inspection = module.inspect_publication(
        durable,
        slug="safe-task",
        task_tree_sha256="e" * 64,
    )

    assert inspection.action.value == expected
    assert inspection.repository_name == "safe-task-d128"
    assert inspection.task_tree_sha256 == "e" * 64


def test_reservation_and_finalization_are_separate_idempotent_state_transitions() -> (
    None
):
    module = _module()
    pending = _state()
    key = module.publication_key(pending, "safe-task", "e" * 64)
    reservation = module.RepositoryReservation(
        schema=1,
        repository_name="safe-task-d128",
        repository_id="9001",
        repository_url="https://github.com/OpenRSI-Foundation/safe-task-d128",
        task_tree_sha256="e" * 64,
        publication_key=key,
    )

    reserved = module.apply_publication_reservation(
        pending, reservation, slug="safe-task", expected_publication_key=key
    )
    replayed = module.apply_publication_reservation(
        reserved, reservation, slug="safe-task", expected_publication_key=key
    )
    published = module.finalize_publication(reserved, reservation, slug="safe-task")
    replayed_final = module.finalize_publication(
        published, reservation, slug="safe-task"
    )

    assert reserved.phase.value == "PUBLISHING"
    assert reserved.publication.repository_id == "9001"
    assert replayed == reserved
    assert published.phase.value == "PUBLISHED"
    assert replayed_final == published


def test_mismatching_reservation_fails_without_state_transition() -> None:
    module = _module()
    pending = _state()
    key = module.publication_key(pending, "safe-task", "e" * 64)
    reservation = module.RepositoryReservation(
        schema=1,
        repository_name="wrong-d128",
        repository_id="9001",
        repository_url="https://github.com/OpenRSI-Foundation/wrong-d128",
        task_tree_sha256="e" * 64,
        publication_key=key,
    )
    with pytest.raises(ValueError, match="reservation"):
        module.apply_publication_reservation(
            pending, reservation, slug="safe-task", expected_publication_key=key
        )


@pytest.mark.parametrize(
    ("status", "phase", "keeps_hash"),
    [
        ("STALE_PROPOSAL", "STALE_PROPOSAL", False),
        ("RECONFIRM_REQUIRED", "ASSUMPTIONS", True),
        ("REVISION_REQUIRED", "ASSUMPTIONS", True),
    ],
)
def test_pre_reservation_authority_invalidation_preserves_queued_commands(
    status: str, phase: str, keeps_hash: bool
) -> None:
    module = _module()
    pending = _state()

    updated = module.invalidate_publication_authority(pending, status)

    assert updated.phase.value == phase
    assert updated.result is None
    assert updated.processed_comment_ids == pending.processed_comment_ids
    assert updated.confirmation.confirmed_by_comment_id is None
    assert (updated.confirmation.sha256 is not None) is keeps_hash
    assert updated.publication.repository_id is None
