"""Public wording must not change approval, retry, or publication semantics."""
from types import SimpleNamespace

import pytest

from automation.discussion_task import cli, render
from automation.discussion_task.github_api import task_reply_marker
from automation.discussion_task.science_intake_github import find_published_repository

INDEX = "OpenRSI-Foundation/OpenRSI-Index"
SCIENCE = "OpenRSI-Foundation/OpenRSI-X"


@pytest.mark.parametrize("phase", render.PROGRESS_PHASES)
def test_science_progress_retains_shared_identity_without_timing_promises(phase):
    general = render.render_progress("D_18", phase, triggering_comment_node_id="DC_pass")
    science = render.render_progress("D_18", phase, triggering_comment_node_id="DC_pass",
                                     source_repository=SCIENCE)
    assert science.split("\n\n")[-1] == general.split("\n\n")[-1]
    assert "minutes" not in science
    assert "Science" in science or "scientific" in science
    if phase == "assumptions":
        assert "Task is building" not in science
        assert "implementation assumptions" in science
    if phase == "validation":
        assert "static and compiler checks" in science
        assert "independent task review" in science
        assert "do not establish execution readiness" in science


@pytest.mark.parametrize("kind", ["accepted", "progress", "publication"])
@pytest.mark.parametrize("repository", [INDEX, SCIENCE])
def test_worker_selects_reply_from_trusted_source(monkeypatch, kind, repository):
    monkeypatch.setattr(cli, "_SOURCE_REPOSITORY", repository)
    args = SimpleNamespace(kind=kind, progress="generation" if kind == "progress" else None,
                           agent_result=None, reply_artifact=None, expected_reply_artifact_sha256=None)
    state = SimpleNamespace(source=SimpleNamespace(discussion_node_id="D_18"),
                            confirmation=SimpleNamespace(version=1), phase=cli.Phase.CONFIRMED,
                            result=None, publication=SimpleNamespace(
                                repository_url="https://github.com/OpenRSI-Foundation/example-d18"))
    text, reply_kind = cli._reply_body(args, state, "DC_pass")
    assert reply_kind == kind
    assert ("Science" in text) == (repository == SCIENCE)
    assert text.endswith(task_reply_marker("D_18", kind, 0 if kind == "progress" else 1,
                                           triggering_comment_node_id="DC_pass"))


def test_science_acceptance_allows_closing_chat_and_retains_source_record():
    text = render.render_accepted("D_18", 1, triggering_comment_node_id="DC_pass",
                                  source_repository=SCIENCE)
    assert "do not need to keep this chat open" in text
    assert "original Science proposal session" in text
    assert "proposal trajectory and Discussion record" in text
    assert "Research has not started" in text
    assert "/task confirm" not in text


def test_science_publication_separates_generation_validation_and_research():
    text = render.render_publication("D_18", 1, "https://github.com/OpenRSI-Foundation/example-d18",
                                     triggering_comment_node_id="DC_pass", source_repository=SCIENCE)
    assert "proposal-agent session" not in text
    assert "accept the invitation" in text
    assert text.index("proposal trajectory") < text.index("execution validation")
    assert "only after execution validation and explicit authorization" in text
    assert "does not establish execution readiness or scientific success" in text
    assert "completed experiment trajectory" in text
    # Existing-publication deduplication must still recognize the new wording.
    comments = [{"body": text, "author": {"login": "rsi-index-task-dispatcher", "__typename": "Bot"}}]
    assert find_published_repository(comments, "D_18", "rsi-index-task-dispatcher") == (
        "https://github.com/OpenRSI-Foundation/example-d18"
    )


def test_science_failure_keeps_diagnostics_and_publication_recovery():
    text = render.render_progress("D_18", "failed", triggering_comment_node_id="DC_pass",
                                  source_repository=SCIENCE, workflow_feedback="Failed step: publication.",
                                  agent_feedback="Verifier dependency is unavailable.")
    assert "Failed step: publication." in text
    assert "Verifier dependency is unavailable." in text
    assert "not a scientific result" in text
    assert "If publication alone failed, rerun the failed workflow" in text
    assert "/task retry" in text


def test_request_wording_distinguishes_generation_from_reset_and_review():
    for kind in ("task", "reset", "review"):
        for accepted in (False, True):
            assert "task task" not in render.render_science_request(kind, accepted=accepted)
    assert "generation" in render.render_science_request("task", accepted=True)
    assert "reset" in render.render_science_request("reset", accepted=True)
    assert "common and Science-specific proposal requirements" in render.render_science_request("review", accepted=True)
    with pytest.raises(render.PublicReplyError):
        render.render_science_request("unknown", accepted=True)


def test_untrusted_source_cannot_select_a_reply_profile():
    with pytest.raises(ValueError, match="unsupported Discussion source"):
        render.render_progress("D_18", "generation", triggering_comment_node_id="DC_pass",
                               source_repository="outsider/repo")
