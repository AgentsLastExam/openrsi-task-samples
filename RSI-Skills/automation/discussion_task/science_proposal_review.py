"""Trusted Science proposal review controller for the existing AWS worker.

The model receives immutable proposal/rubric inputs, never GitHub credentials or
approval authority. Only this controller can bind a validated result to a fresh
X Discussion version and publish an approval marker.
"""
from __future__ import annotations

import argparse
import html
import importlib.util
import json
import os
from pathlib import Path
import re
import sys

from automation.github_retry import GitHubTransientError, emit_retry_diagnostic
from .pipeline import contract_text, select
from .proposal import canonical_proposal_hash
from .science_intake_github import (
    _is_bot_author, find_completed_review, find_published_repository, operation_marker, review_progress,
)
from .science_intake import (
    BOT, DISCUSSION_QUERY, SCIENCE_MARKER, SOURCE, Intake, Policy, SafeGitHubClient,
    contract_is_valid, ensure_comment, policy_from_environment, render_review_marker, review_episode,
)

ROOT = Path(__file__).resolve().parents[2]
_CONTRACT = ROOT / ".agents/skills/rsi-proposal-interview/scripts/proposal_review.py"
_spec = importlib.util.spec_from_file_location("science_proposal_response", _CONTRACT)
_response = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_response)
GATES = _response.GATES
GATE_TITLES = _response.GATE_TITLES
POLICY_VERSION = _response.POLICY_VERSION
validate_result = _response.validate_result
load_result = _response.load_result
_PAYLOAD_KEYS = frozenset({"source_repository", "discussion_number", "discussion_node_id",
                           "proposal_sha256", "review_episode"})
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_NODE = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")


class StaleReview(ValueError):
    """The authorized review snapshot is no longer current."""


def validate_payload(payload):
    if not isinstance(payload, dict) or set(payload) != _PAYLOAD_KEYS:
        raise ValueError("invalid proposal review payload")
    if payload["source_repository"] != SOURCE:
        raise ValueError("unexpected proposal review source")
    if type(payload["discussion_number"]) is not int or payload["discussion_number"] <= 0:
        raise ValueError("invalid Discussion number")
    if not isinstance(payload["discussion_node_id"], str) or not _NODE.fullmatch(payload["discussion_node_id"]):
        raise ValueError("invalid Discussion node")
    for key in ("proposal_sha256", "review_episode"):
        if not isinstance(payload[key], str) or not _SHA.fullmatch(payload[key]):
            raise ValueError("invalid proposal review digest")
    return payload


def require_automatic(comments, payload):
    manual = operation_marker("intake.manual-version", "x-intake-v1", payload["proposal_sha256"])
    if any(_is_bot_author(comment, BOT) and comment.get("body", "").endswith(manual)
           for comment in comments):
        raise StaleReview("automatic review was suppressed by an authorized command")


def source_snapshot(client, payload):
    """Recheck source and automatic-operation authority, including after publication."""
    validate_payload(payload)
    discussion = client.graphql(DISCUSSION_QUERY, id=payload["discussion_node_id"])["node"]
    if (not isinstance(discussion, dict)
            or discussion.get("id") != payload["discussion_node_id"]
            or discussion.get("number") != payload["discussion_number"]
            or discussion.get("repository", {}).get("nameWithOwner") != SOURCE
            or discussion.get("category", {}).get("name") != "Ideas"
            or discussion.get("closed", False)
            or not isinstance(discussion.get("title"), str)
            or not isinstance(discussion.get("body"), str)):
        raise StaleReview("Discussion is no longer eligible")
    if canonical_proposal_hash(discussion["title"], discussion["body"]) != payload["proposal_sha256"]:
        raise StaleReview("proposal version changed")
    comments = client.comments(discussion["id"])
    require_automatic(comments, payload)
    if select(discussion["body"]) != "science":
        raise ValueError("Only Science within the task-intake training boundary belongs in X review")
    if not contract_is_valid(discussion["body"], contract_text):
        raise ValueError("Science proposal specification is structurally invalid")
    return discussion


def current_snapshot(client, payload):
    discussion = source_snapshot(client, payload)
    comments = client.comments(discussion["id"])
    require_automatic(comments, payload)
    if review_episode(discussion, comments) != payload["review_episode"]:
        raise StaleReview("review episode changed")
    return discussion


def stage_review(client, payload, controller: Path, workspace: Path):
    """Materialize only controller-selected evidence for the fresh reviewer."""
    discussion = current_snapshot(client, payload)
    controller.mkdir(mode=0o700, parents=True, exist_ok=True)
    controller.chmod(0o700)
    controller.joinpath("proposal-review-dispatch.json").write_text(json.dumps(payload) + "\n")
    run = workspace / "run"
    run.mkdir(parents=True, exist_ok=True)
    # JSON preserves exact title/body boundaries and every contract byte.
    run.joinpath("proposal.json").write_text(json.dumps(
        {"title": discussion["title"], "body": discussion["body"]}, ensure_ascii=False) + "\n")
    contract = contract_text(discussion["body"])
    if contract is not None:
        run.joinpath("science-contract.yaml").write_text(contract)
    else:
        run.joinpath("science-contract.yaml").unlink(missing_ok=True)
    from .proposal_evidence import prepare_evidence
    prepare_evidence(discussion["body"], run)


def render_result(result, payload):
    validate_result(result)
    # Model evidence cannot inject trusted HTML markers or hidden comments.
    escape = lambda text: html.escape(text, quote=False)
    next_step = (
        "✅ Proposal approved for task generation. Generation will be requested automatically "
        "for this version; no confirmation is needed."
        if result["decision"] == "Pass" else
        "⚠️ The proposal needs revision before task generation. Address the required corrections "
        "below and save the updated proposal to trigger a fresh Science review."
    )
    body = ["<!-- rubric-review-bot -->", "<!-- rubric-review-status:completed -->", SCIENCE_MARKER,
            render_review_marker(result["decision"], payload["proposal_sha256"], payload["discussion_node_id"]),
            "", f"## Science proposal review: {result['decision']}", "", next_step, "", escape(result["summary"]), "", f"Review policy: `{POLICY_VERSION}`."]
    for name in GATES:
        gate = result["gates"][name]
        body.extend(["", f"### {GATE_TITLES[name]}: {'Pass' if gate['passes'] else 'Reject'}", escape(gate["evidence"])])
        if gate["gap"]:
            body.append("Required correction: " + escape(gate["gap"]))
    if result["followups"]:
        body.extend(["", "Non-blocking followups:"])
        for item in result["followups"]:
            body.append(f"- {item['stage']}: " + escape(item["action"]) + " — " + escape(item["reason"]))
    if result["sources"]:
        body.extend(["", "Sources and source limitations:"] + ["- " + escape(source) for source in result["sources"]])
    body.extend(["", "This decision concerns proposal readiness only. It does not establish a scientific result "
                 "or execution readiness, and does not start research."])
    rendered = "\n".join(body)
    return rendered


def worker_attempt():
    run = os.environ.get("GITHUB_RUN_ID")
    return run + "-" + os.environ.get("GITHUB_RUN_ATTEMPT", "1") if run else None


def publish_review(client, payload, result):
    validate_payload(payload)
    validate_result(result)
    current_snapshot(client, payload)
    return review_progress(client, payload["discussion_node_id"], render_result(result, payload),
                          operation="intake.review", run_id="x-intake-v1",
                          episode_id=payload["review_episode"], bot_login=BOT, attempt_id=worker_attempt())


def handoff_context(client, payload, policy):
    """Authorize only this episode's current trusted Pass, without model output."""
    discussion = source_snapshot(client, payload)
    intake = Intake(client, policy)
    if not intake.eligible(discussion):
        return "ignored", discussion, None
    comments = client.comments(discussion["id"])
    require_automatic(comments, payload)
    marker = operation_marker("intake.review", "x-intake-v1", payload["review_episode"])
    own_reviews = {comment["id"] for comment in comments
                   if _is_bot_author(comment, BOT)
                   and SCIENCE_MARKER in comment.get("body", "")
                   and comment.get("body", "").endswith(marker)}
    review = find_completed_review(
        [comment for comment in comments if SCIENCE_MARKER in comment.get("body", "")],
        discussion["title"], discussion["body"], discussion["id"], BOT)
    if not review or review["decision"] != "Pass" or review["review_comment_id"] not in own_reviews:
        return "not_approved", discussion, None
    if find_published_repository(comments, discussion["id"], BOT):
        return "published", discussion, None
    return "ready", discussion, review["review_comment_id"]


def handoff_review(client, payload, policy):
    """Immediately dispatch a published Pass; safe to retry without a model run."""
    status, discussion, review_id = handoff_context(client, payload, policy)
    if status != "ready":
        return status
    return Intake(client, policy).dispatch(discussion, review_id)


def notify_handoff_failure(client, payload, policy, run_id):
    if not isinstance(run_id, str) or not run_id.isdecimal() or int(run_id) <= 0:
        raise ValueError("invalid workflow run")
    status, discussion, _ = handoff_context(client, payload, policy)
    if status != "ready":
        return status
    message = (
        "Science proposal review passed, but task request delivery could not be confirmed. "
        "The passing review remains valid. Inspect the "
        f"[handoff workflow](https://github.com/OpenRSI-Foundation/RSI-Skills/actions/runs/{run_id}) "
        "and rerun targeted X intake for this Discussion to reconcile delivery using the existing Pass. "
        "This recovery does not require another model review. An uncertain request is never blindly resubmitted."
    )
    ensure_comment(client, discussion["id"], message,
                   operation="intake.handoff-failure", run_id="x-intake-v1",
                   episode_id=payload["review_episode"], bot_login=BOT)
    return "notified"


def public_service_error(controller: Path | None) -> str:
    """Only terminal service errors, never tool output or the raw workflow log."""
    if controller is None:
        return ""
    try:
        error = json.loads((controller / "workflow-error.json").read_text())
    except (OSError, ValueError):
        return ""
    if not isinstance(error, dict) or error.get("command") not in {"codex.proposal-review", "responses.proposal-review"}:
        return ""
    message = error.get("service_message")
    if not isinstance(message, str):
        return ""
    # Provider messages can contain echoed credentials and internal destinations.
    # Redact before quoting, and render as inert text rather than Markdown.
    for name, value in os.environ.items():
        if len(value) >= 8 and re.search(r"TOKEN|SECRET|PASSWORD|API_KEY|PRIVATE_KEY", name, re.I):
            message = message.replace(value, "[redacted]")
    message = re.sub(r"(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", "[redacted]", message)
    message = re.sub(r"(?i)\b(?:Bearer\s+\S+|(?:sk-|gh[pousr]_|github_pat_)[A-Za-z0-9_-]+)", "[redacted]", message)
    message = re.sub(r"(?i)(?:api[_-]?key|token|password|secret|authorization)\s*[=:]\s*[^\s,;]+", "[redacted]", message)
    message = re.sub(r"https?://[^\s<>]+", "[URL omitted]", message)
    message = re.sub(r"(?<![\w])/(?:[^\s<>]+)", "[path omitted]", message)
    message = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b", "[address omitted]", message)
    message = "".join(c for c in message if c in "\n\t" or ord(c) >= 32)
    return message.strip()


def notify_failure(client, payload, run_id, *, controller=None, cancelled=False):
    """Publish a diagnostic, never transform a service failure into Reject."""
    if not isinstance(run_id, str) or not run_id.isdecimal() or int(run_id) <= 0:
        raise ValueError("invalid workflow run")
    current_snapshot(client, payload)
    detail = public_service_error(controller)
    try:
        record = json.loads((controller / "workflow-error.json").read_text()) if controller else {}
        kind = record.get("failure_kind") if isinstance(record, dict) else None
    except (OSError, ValueError):
        kind = None
    explanation = {
        "provider_authentication": "Model-service authentication needs maintainer attention; no proposal edit is needed.",
        "provider_quota": "Model-service quota or billing needs maintainer attention; no proposal edit is needed.",
        "provider_transient": "Temporary model-service failures exhausted automatic retries; no proposal edit is needed.",
        "provider_refusal": "The model service declined this review; a maintainer must review the service response before retrying.",
    }.get(kind, "The review stopped before a complete decision was available.")
    message = (
        "Science proposal review could not complete. No scientific Reject was recorded. "
        "Automatic review will not repeatedly spend model capacity on this episode. "
    )
    if cancelled:
        explanation = "This review was cancelled before completion. No new scientific decision was recorded."
        detail = ""
    message += explanation + "\n\n"
    if detail:
        message += "\n\nService error (sensitive values and locations redacted):\n<pre>" + html.escape(detail) + "</pre>\n\n"
    message += (
        "An authorized maintainer should inspect the "
        f"[workflow run](https://github.com/OpenRSI-Foundation/RSI-Skills/actions/runs/{run_id}) "
        + ("before deciding whether to rerun. " if cancelled else "and resolve the service or runtime error before retrying. ")
        +
        "This notice is not a scientific revision request; do not infer proposal changes from an incomplete review."
    )
    return review_progress(client, payload["discussion_node_id"], ("<!-- rubric-review-status:cancelled -->\n" if cancelled else "<!-- rubric-review-status:failed -->\n") + message,
        operation="intake.review-failure", run_id=run_id + "-" + os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
        episode_id=payload["review_episode"], bot_login=BOT, attempt_id=worker_attempt())


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("stage", "publish", "handoff", "notify-failure", "notify-handoff-failure"))
    parser.add_argument("--controller", type=Path)
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--event", type=Path)
    args = parser.parse_args(argv)
    try:
        if (os.environ.get("GITHUB_REPOSITORY") != "OpenRSI-Foundation/RSI-Skills"
                or os.environ.get("RSI_X_BOT_ENABLED") != "true"
                or os.environ.get("RSI_SCIENCE_PIPELINE_ENABLED") != "true"
                or os.environ.get("RSI_DISCUSSION_BOT_LOGIN") != BOT):
            raise ValueError("Science review is not enabled for this trusted job")
        token = os.environ["RSI_DISCUSSION_APP_TOKEN"]
        dispatch_token = os.environ["DISPATCH_GITHUB_TOKEN"] if args.command == "handoff" else token
        client = SafeGitHubClient(source_token=token, dispatch_token=dispatch_token)
        policy = policy_from_environment()
        if args.controller is None and (args.command not in {"handoff", "notify-handoff-failure"} or args.event is None):
            raise ValueError("controller is required except for handoff operations with an original event")
        if args.command == "stage":
            if args.event is None or args.workspace is None:
                raise ValueError("stage requires event and workspace")
            event = json.loads(args.event.read_text())
            if event.get("action") != "discussion_proposal_review":
                raise ValueError("unexpected dispatch action")
            payload = validate_payload(event.get("client_payload"))
            if not Intake(client, policy).eligible(source_snapshot(client, payload)):
                raise StaleReview("Discussion is outside the enabled scope")
            current_snapshot(client, payload)
            review_progress(client, payload["discussion_node_id"],
                "<!-- rubric-review-status:running -->\nScience proposal review is running. Transient provider errors are retried; repeated generic HTTP 502 responses switch the review to the fallback model. No decision has been made.",
                operation="intake.review-running", episode_id=payload["review_episode"], bot_login=BOT,
                run_id=os.environ.get("GITHUB_RUN_ID", "local") + "-" + os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
                attempt_id=worker_attempt())
            stage_review(client, payload, args.controller, args.workspace)
        else:
            if args.controller is not None:
                payload = validate_payload(json.loads((args.controller / "proposal-review-dispatch.json").read_text()))
            else:
                event = json.loads(args.event.read_text())
                if event.get("action") != "discussion_proposal_review":
                    raise ValueError("unexpected handoff event")
                payload = validate_payload(event.get("client_payload"))
            if not Intake(client, policy).eligible(source_snapshot(client, payload)):
                raise StaleReview("Discussion is outside the enabled scope")
            if args.command == "publish":
                result = load_result(args.controller / "proposal-review.json")
                publish_review(client, payload, result)
                if os.environ.get("GITHUB_OUTPUT"):
                    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
                        stream.write(f"decision={result['decision']}\npublished=true\n")
            elif args.command == "handoff":
                status = handoff_review(client, payload, policy)
                if status == "pending":
                    print("Science task delivery remains uncertain; targeted reconciliation is required.", file=sys.stderr)
                    return 75
            elif args.command == "notify-handoff-failure":
                notify_handoff_failure(client, payload, policy, os.environ["GITHUB_RUN_ID"])
            else:
                notify_failure(client, payload, os.environ["GITHUB_RUN_ID"], controller=args.controller, cancelled=os.environ.get("RSI_REVIEW_CANCELLED") == "true")
        print("Science proposal review controller completed")
        return 0
    except StaleReview:
        # A stale source is no rejection and must never overwrite a newer review.
        print("Science proposal review operation superseded; no new decision or task request published")
        return 0 if args.command != "stage" else 1
    except GitHubTransientError as error:
        emit_retry_diagnostic(error)
        return 75
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        message = ("Science task handoff could not complete; the scientific decision was not changed"
                   if args.command in {"handoff", "notify-handoff-failure"} else
                   "Science proposal review failed; no scientific rejection was inferred")
        print(message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
