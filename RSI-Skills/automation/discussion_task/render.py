from __future__ import annotations

from urllib.parse import urlsplit

from .github_api import task_reply_marker
from .source import profile


class PublicReplyError(ValueError):
    pass


_PROGRESS_MESSAGES = {
    "assumptions": (
        "⏳ Task is building. "
        "Minor revisions may still be needed in some cases. "
        "This usually takes about 5–15 minutes."
    ),
    "generation": (
        "⏳ Task preparation is generating the task package. "
        "This usually takes about 15–25 minutes."
    ),
    "validation": (
        "⏳ Task preparation is validating and independently reviewing the task package. "
        "This usually takes about 20–30 minutes."
    ),
    "publication": (
        "⏳ Task preparation passed validation and is creating the private task repository. "
        "This usually takes about 2–5 minutes."
    ),
    "failed": (
        "⚠️ Task preparation failed before completion. "
        "No contributor action is required; this is an internal workflow failure."
    ),
}
PROGRESS_PHASES = tuple(_PROGRESS_MESSAGES)

# Keep the shared lifecycle and reply markers, but distinguish preparing a
# scientific task from validating its execution or establishing a result.
_SCIENCE_PROGRESS_MESSAGES = {
    "assumptions": (
        "⏳ Task preparation is resolving implementation assumptions for the approved Science contract. "
        "Generation will continue automatically when they are resolved. Research has not started."
    ),
    "generation": (
        "⏳ Task preparation is generating the Science task package, including its environment, "
        "track-specific evaluator. The approved contract remains unchanged. Research has not started."
    ),
    "validation": (
        "⏳ Task preparation is running Science-specific static and compiler checks and independent task review. "
        "Corrections may follow. These checks do not establish execution readiness or scientific success."
    ),
    "publication": (
        "⏳ Task preparation passed its required Science checks and is publishing the private task repository. "
        "Execution validation and research remain separate steps."
    ),
    "failed": (
        "⚠️ Task preparation stopped before completion. "
        "This is a workflow failure, not a failed scientific result. "
        "The approved Science contract remains unchanged."
    ),
}


def _science_source(repository: str) -> bool:
    return profile(repository).name == "OpenRSI-X"


def render_science_request(kind: str, *, accepted: bool) -> str:
    """Visible text only; the intake retains ownership of its durable journal."""
    actions = {"review": "Science proposal review", "task": "Science task generation",
               "reset": "Science task reset"}
    if kind not in actions:
        raise PublicReplyError("invalid Science request kind")
    action = actions[kind]
    if not accepted:
        return f"⏳ Requesting {action}. Progress will be posted in this Discussion."
    if kind == "review":
        return (
            "✅ Science proposal review request accepted. Progress and the result will appear in a separate "
            "review comment. The current version will be checked against the common "
            "and Science-specific proposal requirements. A Pass automatically proceeds to task generation; "
            "otherwise the review will explain the required revisions."
        )
    return f"✅ {action} request accepted. Progress will be posted here; no further confirmation is needed."


def render_accepted(
    discussion_node_id: str,
    version: int,
    *,
    triggering_comment_node_id: str,
    source_repository: str = "OpenRSI-Foundation/OpenRSI-Index",
) -> str:
    if _science_source(source_repository):
        return _render(
            discussion_node_id, "accepted", version,
            "✅ ACCEPTED — Implementation assumptions are resolved. "
            "Science task generation will continue automatically under the approved contract. "
            "You do not need to keep this chat open. Keep the original Science proposal session "
            "so you can return to it to upload the proposal trajectory and Discussion record "
            "once the private repository is ready. Research has not started.",
            triggering_comment_node_id=triggering_comment_node_id,
        )
    return _render(
        discussion_node_id,
        "accepted",
        version,
        "✅ ACCEPTED — Assumptions are resolved. "
        "Task generation will continue automatically. "
        "Keep this agent session to address any feedback or revisions that may arise. "
        "Once the private task repository is ready, return here and ask me to upload "
        "this session's required trajectory and Discussion record.",
        triggering_comment_node_id=triggering_comment_node_id,
    )


def render_assumption_review(
    discussion_node_id: str,
    version: int,
    assumptions: str,
    *,
    triggering_comment_node_id: str,
) -> str:
    safe = validate_public_text(assumptions)
    return _render(
        discussion_node_id,
        "assumption-review",
        version,
        "Please review these task assumptions:\n\n" + safe + "\n\nReply `/task confirm` to continue, or `/task <feedback>` to revise them.",
        triggering_comment_node_id=triggering_comment_node_id,
    )


def render_reconfirm_required(
    discussion_node_id: str,
    version: int,
    *,
    triggering_comment_node_id: str,
) -> str:
    return _render(
        discussion_node_id,
        "reconfirm-required",
        version,
        "New feedback was applied. Please review the latest assumptions and send a new `/task confirm`.",
        triggering_comment_node_id=triggering_comment_node_id,
    )


def render_stale_proposal(
    discussion_node_id: str,
    version: int,
    *,
    triggering_comment_node_id: str,
    source_repository: str = "OpenRSI-Foundation/OpenRSI-Index",
) -> str:
    message = (
        "The current Proposal does not have a matching accepted review. Edit or re-review the Proposal before retrying `/task`."
    )
    if _science_source(source_repository):
        message = (
            "⚠️ The current Science proposal needs a matching Pass before task generation. "
            "Review any requested corrections and save the revised proposal to trigger a fresh review. "
            "If it is already queued, wait for its result. An earlier version's approval cannot be reused."
        )
    return _render(
        discussion_node_id,
        "stale-proposal",
        version,
        message,
        triggering_comment_node_id=triggering_comment_node_id,
    )


def render_blocked(
    discussion_node_id: str,
    version: int,
    question: str,
    *,
    triggering_comment_node_id: str,
) -> str:
    return _render(
        discussion_node_id,
        "blocked",
        version,
        "Task preparation needs one consolidated contributor response:\n\n"
        + validate_contributor_text(question)
        + "\n\nReply `/task <answer or correction>` to resume.",
        triggering_comment_node_id=triggering_comment_node_id,
    )


def render_internal_blocked(
    discussion_node_id: str,
    version: int,
    message: str,
    *,
    triggering_comment_node_id: str,
) -> str:
    return _render(
        discussion_node_id,
        "internal-blocked",
        version,
        "Task preparation stopped with the following agent feedback:\n\n"
        + validate_contributor_text(message)
        + "\n\nThe confirmed scientific contract remains in effect. "
        "No contributor action is required; this is an internal workflow failure.",
        triggering_comment_node_id=triggering_comment_node_id,
    )


def render_status(
    discussion_node_id: str,
    version: int,
    summary: str,
    *,
    triggering_comment_node_id: str,
) -> str:
    return _render(
        discussion_node_id,
        "status",
        version,
        "Task status: " + validate_public_text(summary),
        triggering_comment_node_id=triggering_comment_node_id,
    )


def render_progress(
    discussion_node_id: str,
    phase: str,
    *,
    triggering_comment_node_id: str,
    agent_feedback: str = "",
    workflow_feedback: str = "",
    source_repository: str = "OpenRSI-Foundation/OpenRSI-Index",
) -> str:
    if not isinstance(phase, str) or phase not in _PROGRESS_MESSAGES:
        raise PublicReplyError("invalid public progress phase")
    science = _science_source(source_repository)
    message = (_SCIENCE_PROGRESS_MESSAGES if science else _PROGRESS_MESSAGES)[phase]
    if agent_feedback or workflow_feedback:
        if phase != "failed":
            raise PublicReplyError("Agent feedback requires failed progress")
        message = "⚠️ Task preparation failed before completion."
        if science:
            message += " This is a task-preparation failure, not a scientific result."
        if workflow_feedback:
            message += "\n\n" + validate_contributor_text(workflow_feedback)
        if agent_feedback:
            message += "\n\nAgent-provided feedback:\n\n" + validate_contributor_text(agent_feedback)
        message += (
            "\n\nFor task preparation, reply `/task retry` or `/task <implementation guidance>`. "
            "If publication alone failed, rerun the failed workflow rather than regenerate the task."
        )
    return _render(
        discussion_node_id,
        "progress",
        0,
        message,
        triggering_comment_node_id=triggering_comment_node_id,
    )


def render_reset_denied(
    discussion_node_id: str,
    version: int,
    *,
    triggering_comment_node_id: str,
) -> str:
    return _render(
        discussion_node_id,
        "reset-denied",
        version,
        "This task has already been published and cannot be reset.",
        triggering_comment_node_id=triggering_comment_node_id,
    )


def render_reset_complete(
    discussion_node_id: str,
    version: int,
    *,
    triggering_comment_node_id: str,
) -> str:
    return _render(
        discussion_node_id,
        "reset-complete",
        version,
        "✅ Task preparation has been reset. "
        "Send a plain `/task` to start a fresh assumptions pass from the accepted proposal.",
        triggering_comment_node_id=triggering_comment_node_id,
    )


def render_publication(
    discussion_node_id: str,
    version: int,
    repository_url: str,
    *,
    triggering_comment_node_id: str,
    source_repository: str = "OpenRSI-Foundation/OpenRSI-Index",
) -> str:
    safe_url = validate_public_text(repository_url)
    parsed = urlsplit(safe_url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "github.com"
        or len([part for part in parsed.path.split("/") if part]) != 2
        or parsed.query
        or parsed.fragment
    ):
        raise PublicReplyError("invalid public repository URL")
    if _science_source(source_repository):
        return _render(
            discussion_node_id, "publication", version,
            "✅ The Science task repository is ready. Collaborator access has been requested for the "
            "GitHub account that authored this Discussion. Open the repository directly if you already "
            "have access; otherwise sign in to that account and accept the invitation:\n\n"
            + safe_url
            + "\n\nReturn to the original Science proposal session to upload the required proposal "
            "trajectory and Discussion record, and record the upload commit SHA. "
            "Then follow the repository README for execution validation. "
            "Task publication does not establish execution readiness or scientific success. "
            "Start a research trajectory only after execution validation and explicit authorization; "
            "upload its completed experiment trajectory separately. No research has been started by this workflow.",
            triggering_comment_node_id=triggering_comment_node_id,
        )
    return _render(
        discussion_node_id,
        "publication",
        version,
        "The task repository is ready. Collaborator access has been requested for the "
        "GitHub account that authored this Discussion. If that account already has access, "
        "you can open the repository directly; otherwise, sign in to that account and "
        "accept the repository invitation:\n\n"
        + safe_url
        + "\n\nReturn to the original proposal-agent session and ask it to "
        "upload the required proposal trajectory and Discussion record. After it reports the "
        "private repository and upload commit SHA, clone the repository on a machine with the "
        "compute resources required by the task (GPUs only when required) and follow its README to validate the task and run "
        "a trajectory. Upload the separate completed experiment trajectory to the private task "
        "repository.",
        triggering_comment_node_id=triggering_comment_node_id,
    )


def validate_public_text(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PublicReplyError("reply text must be nonempty")
    if "<!-- rsi-task-bot:" in value:
        raise PublicReplyError("reply text contains a bot marker")
    return value.strip()


def validate_contributor_text(value: str) -> str:
    """Validate a contributor question without suppressing useful task context.

    Agent result schemas already bound the size and shape of this text.  The
    only Discussion-specific rejection here prevents a question from forging
    one of the bot's hidden identity markers.
    """

    if not isinstance(value, str) or not value.strip():
        raise PublicReplyError("contributor question must be nonempty")
    if "<!-- rsi-task-bot:" in value:
        raise PublicReplyError("contributor question contains a bot marker")
    return value.strip()


def _render(
    discussion_node_id: str,
    kind: str,
    version: int,
    message: str,
    *,
    triggering_comment_node_id: str | None,
) -> str:
    return message.rstrip() + "\n\n" + task_reply_marker(
        discussion_node_id,
        kind,
        version,
        triggering_comment_node_id=triggering_comment_node_id,
    )
