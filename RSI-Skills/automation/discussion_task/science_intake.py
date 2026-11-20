"""Private X intake hosted in Skills, using the existing AWS review worker.

Only identifier payloads cross into RSI-Skills. Durable bot-authored comments in
X are the journal: completed reviews bind a proposal hash, and uncertain dispatch
attempts are reconciled without blindly issuing another POST. All inputs fetched
from Discussions are data, never code, executable paths or configuration.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from .science_intake_github import (GitHubClient, GitHubRequestError, _is_bot_author, _gh_once,
    dispatch_exists, dispatch_request, ensure_comment, find_completed_review,
    find_published_repository, operation_marker, owner_lookup, parse_dispatch_command,
    render_review_marker)
from automation.github_retry import transient_http_error
from .proposal import canonical_proposal_hash
from .pipeline import contract_text, intake_answers, select
from .intake_routing import is_benchmark, validate_benchmark_proposal
from .discussion_labels import MissingLabelError, sync_domain_label
from .render import render_science_request

SOURCE = "OpenRSI-Foundation/OpenRSI-X"
BOT = "rsi-index-task-dispatcher"
SCIENCE_MARKER = "<!-- rsi-science-proposal-review:v1 -->"
FIELDS = """id number title body createdAt updatedAt closed
category { name } author { login __typename ... on User { id } ... on Bot { id } } repository { nameWithOwner }
labels(first: 100) { nodes { id name } pageInfo { hasNextPage endCursor } }"""
DISCUSSION_QUERY = "query($id: ID!) { node(id: $id) { ... on Discussion { " + FIELDS + " } } }"
LIST_QUERY = """query($cursor: String) {
 repository(owner: "OpenRSI-Foundation", name: "OpenRSI-X") {
 discussions(first: 100, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC}) {
 nodes { """ + FIELDS + """ } pageInfo {hasNextPage endCursor} } } }"""
COMMENT_QUERY = """query($id: ID!) { node(id: $id) { ... on DiscussionComment {
 id body createdAt updatedAt replyTo { id } author { login __typename ... on User { id } ... on Bot { id } }
 discussion { id repository {nameWithOwner} } } } }"""
REPLIES_QUERY = """query($id: ID!, $cursor: String) { node(id: $id) {
 ... on DiscussionComment { replies(first:100, after:$cursor) {
 nodes {id body createdAt updatedAt author {login __typename ... on User { id } ... on Bot { id } }}
 pageInfo {hasNextPage endCursor} } } } }"""


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp requires timezone")
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class Policy:
    created_since: str
    allowed_numbers: frozenset[int] = frozenset()

    def __post_init__(self):
        timestamp(self.created_since)
        if any(type(number) is not int or number <= 0 for number in self.allowed_numbers):
            raise ValueError("invalid intake scope")

    def accepts(self, discussion):
        if self.allowed_numbers:
            return discussion["number"] in self.allowed_numbers
        # Event delivery is separately bounded by the source run time. An old
        # proposal edited after activation must behave like a newly created one.
        return True

    def accepts_command(self, comment):
        return timestamp(comment["createdAt"]) >= timestamp(self.created_since)


def policy_from_environment():
    scope = os.environ.get("RSI_X_INTAKE_DISCUSSIONS", "").strip()
    if scope != "*" and re.fullmatch(r"[1-9][0-9]*(?:,[1-9][0-9]*)*", scope) is None:
        raise ValueError("invalid discussion scope")
    return Policy(os.environ["RSI_X_INTAKE_START_AT"],
                  frozenset(int(value) for value in scope.split(",")) if scope != "*" else frozenset())


class SafeGitHubClient(GitHubClient):
    """Never pass a private GraphQL variable in a subprocess command argument."""
    def __init__(self, *, source_token=None, dispatch_token=None, runner=subprocess.run, **kwargs):
        if "call" not in kwargs:
            source_token = source_token or os.environ.get("SOURCE_GITHUB_TOKEN")
            dispatch_token = dispatch_token or os.environ.get("DISPATCH_GITHUB_TOKEN")
            if not source_token or not dispatch_token:
                raise ValueError("missing scoped App credentials")
            def call(args):
                token = dispatch_token if any(
                    arg.startswith("/repos/OpenRSI-Foundation/RSI-Skills/") for arg in args
                ) else source_token
                def scoped_runner(command, **options):
                    env = {key: value for key, value in os.environ.items()
                           if key not in {"GH_TOKEN", "GITHUB_TOKEN", "SOURCE_GITHUB_TOKEN", "DISPATCH_GITHUB_TOKEN"}}
                    env["GH_TOKEN"] = token
                    return runner(command, env=env, **options)
                return _gh_once(args, runner=scoped_runner)
            kwargs["call"] = call
        super().__init__(**kwargs)

    def graphql(self, query, **fields):
        with tempfile.TemporaryDirectory(prefix="rsi-x-request-") as directory:
            path = Path(directory) / "request.json"
            path.write_text(json.dumps({"query": query, "variables": fields}), encoding="utf-8")
            path.chmod(0o600)
            args = ["api", "graphql", "--input", str(path)]
            result = (self.read if query.lstrip().startswith("query") else self.call)(args)
        value = json.loads(result)
        if value.get("errors"):
            error = transient_http_error(200, {}, value, operation="discussion.graphql", clock=self.clock)
            raise error or GitHubRequestError(200)
        return value["data"]

    def command_comments(self, discussion_id):
        # Root comments plus paginated replies, matching discussion_comment events.
        roots = self.comments(discussion_id)
        result = list(roots)
        for root in roots:
            cursor, seen = None, set()
            while True:
                node = self.graphql(REPLIES_QUERY, id=root["id"], cursor=cursor)["node"]
                if node is None:  # Concurrently deleted parent.
                    break
                connection = node["replies"]
                result.extend(connection["nodes"])
                cursor = next_cursor(connection, seen)
                if cursor is None:
                    break
        return result


def next_cursor(connection, seen):
    page = connection["pageInfo"]
    if not page["hasNextPage"]:
        return None
    cursor = page["endCursor"]
    if not cursor or cursor in seen:
        raise ValueError("invalid pagination")
    seen.add(cursor)
    return cursor


def discussions(client):
    cursor, seen = None, set()
    while True:
        connection = client.graphql(LIST_QUERY, cursor=cursor)["repository"]["discussions"]
        yield from connection["nodes"]
        cursor = next_cursor(connection, seen)
        if cursor is None:
            return


def contract_is_valid(body, reader):
    """Syntax/shape only; scientific adequacy belongs to the Science rubric."""
    import yaml
    try:
        raw = reader(body)
        if is_benchmark(body):
            if raw is not None:
                return False
            validate_benchmark_proposal(body)
            return True
        if raw is None or len(raw.encode("utf-8")) > 1024 * 1024:
            return False
        class UniqueLoader(yaml.SafeLoader):
            pass
        def mapping(loader, node, deep=False):
            result = {}
            for key_node, value_node in node.value:
                key = loader.construct_object(key_node, deep=deep)
                if key in result:
                    raise ValueError("duplicate contract key")
                result[key] = loader.construct_object(value_node, deep=deep)
            return result
        UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
        # Bound parser work, then walk the constructed graph with ancestor IDs.
        # Harmless acyclic aliases are accepted without normalizing source bytes.
        depth = 0
        for count, event in enumerate(yaml.parse(raw)):
            if count > 100000:
                return False
            if isinstance(event, (yaml.events.MappingStartEvent, yaml.events.SequenceStartEvent)):
                depth += 1
                if depth > 64:
                    return False
            elif isinstance(event, (yaml.events.MappingEndEvent, yaml.events.SequenceEndEvent)):
                depth -= 1
        value = yaml.load(raw, Loader=UniqueLoader)
        visited = 0
        def walk(node, ancestors=frozenset(), level=0):
            nonlocal visited
            visited += 1
            if level > 64 or visited > 100000:
                raise ValueError("contract graph exceeds bounds")
            if isinstance(node, float) and not math.isfinite(node):
                raise ValueError("nonfinite contract value")
            if isinstance(node, (dict, list)):
                if id(node) in ancestors:
                    raise ValueError("cyclic contract")
                ancestors = ancestors | {id(node)}
                if isinstance(node, dict) and any(not isinstance(key, str) for key in node):
                    raise ValueError("nonstring contract key")
                for child in node.values() if isinstance(node, dict) else node:
                    walk(child, ancestors, level + 1)
        walk(value)
        return (isinstance(value, dict)
                and value.get("schema_version") in {"rsi-science-contract/0.7-draft",
                                                   "rsi-science-contract/0.8-draft"}
                and isinstance(value.get("task_id"), str) and bool(value["task_id"].strip())
                and type(value.get("launch_ready")) is bool
                and all(isinstance(value.get(key), dict) for key in
                        ("target", "research_contract", "verification_contract", "decision_and_feedback", "execution"))
                and isinstance(value.get("prior_results"), list))
    except (ValueError, TypeError, yaml.YAMLError, RecursionError):
        return False


def review_episode(discussion, comments, bot_login=BOT):
    """Bind re-review to both current content and the prior trusted review history."""
    anchor = json.dumps(sorted((c["id"], c.get("updatedAt", "")) for c in comments
        if _is_bot_author(c, bot_login) and SCIENCE_MARKER in c.get("body", "")))
    return canonical_proposal_hash(
        canonical_proposal_hash(discussion["title"], discussion["body"]), anchor)


class Intake:
    def __init__(self, client, policy, *, contract_reader=contract_text,
                 bot_login=BOT, preview=False, command_id=None):
        if bot_login not in {BOT, BOT + "[bot]"}:
            raise ValueError("unexpected intake identity")
        self.client, self.policy = client, policy
        self.contract_reader, self.bot_login, self.preview = contract_reader, bot_login, preview
        # None: explicit recovery checks commands; empty: Discussion event only;
        # an ID: only this freshly fetched comment may authorize a command.
        self.command_id = command_id

    def current(self, discussion_id):
        return self.client.graphql(DISCUSSION_QUERY, id=discussion_id)["node"]

    def eligible(self, discussion):
        return (isinstance(discussion, dict)
                and discussion.get("repository", {}).get("nameWithOwner") == SOURCE
                and discussion.get("category", {}).get("name") == "Ideas"
                and not discussion.get("closed", False)
                and type(discussion.get("number")) is int
                and self.policy.accepts(discussion))

    def unchanged(self, snapshot):
        current = self.current(snapshot["id"])
        return (self.eligible(current) and current["id"] == snapshot["id"]
                and canonical_proposal_hash(current["title"], current["body"])
                == canonical_proposal_hash(snapshot["title"], snapshot["body"]))

    def note(self, discussion, text, operation, episode):
        if operation.startswith("intake.review-"):
            from .science_intake_github import review_progress
            return review_progress(self.client, discussion["id"], text,
                operation=operation, episode_id=episode, bot_login=self.bot_login)
        return ensure_comment(self.client, discussion["id"], text,
            operation=operation, run_id="x-intake-v1", episode_id=episode,
            bot_login=self.bot_login)

    def journaled(self, comments, operation, episode):
        marker = operation_marker(operation, "x-intake-v1", episode)
        return any(_is_bot_author(comment, self.bot_login)
                   and (marker in comment.get("body", "").splitlines() if operation.startswith("intake.review-")
                        else comment.get("body", "").endswith(marker)) for comment in comments)

    def approved(self, discussion, expected_review_id):
        if not self.unchanged(discussion):
            return False
        latest = find_completed_review(
            [c for c in self.client.comments(discussion["id"]) if SCIENCE_MARKER in c.get("body", "")],
            discussion["title"], discussion["body"], discussion["id"], self.bot_login)
        return bool(latest and latest["decision"] == "Pass"
                    and latest["review_comment_id"] == expected_review_id)

    def dispatch(self, discussion, trigger, *, kind="task", trigger_kind="proposal_pass", review_id=None):
        payload = {"source_repository": SOURCE, "discussion_number": discussion["number"],
                   "discussion_node_id": discussion["id"],
                   "triggering_comment_node_id": trigger, "trigger_kind": trigger_kind}
        request = {"event_type": "discussion_task_reset" if kind == "reset" else "discussion_task_command",
                   "client_payload": payload}
        comments = self.client.comments(discussion["id"])
        episode = kind + ":" + trigger
        if self.journaled(comments, "intake.accepted", episode):
            return "already_dispatched"
        pending = self.journaled(comments, "intake.pending", episode)
        if pending:
            # A POST could have succeeded despite losing its response. If no run
            # is visible, leave the durable pending journal for targeted recovery. Never
            # blindly repost. A fresh authorized /task is the manual escape hatch.
            if not dispatch_exists(self.client, request):
                return "pending"
        else:
            if kind == "task" and not self.approved(discussion, review_id or trigger):
                return "superseded"
            self.note(discussion, render_science_request(kind, accepted=False), "intake.pending", episode)
            dispatch_request(self.client, request)
        self.note(discussion, render_science_request(kind, accepted=True),
                  "intake.accepted", episode)
        return "dispatched"

    def queue_review(self, discussion, comments):
        episode = review_episode(discussion, comments, self.bot_login)
        request = {"event_type": "discussion_proposal_review", "client_payload": {
            "source_repository": SOURCE, "discussion_number": discussion["number"],
            "discussion_node_id": discussion["id"],
            "proposal_sha256": canonical_proposal_hash(discussion["title"], discussion["body"]),
            "review_episode": episode,
        }}
        if self.journaled(comments, "intake.review-accepted", episode):
            return "review_queued"
        if self.journaled(comments, "intake.review-pending", episode):
            if not dispatch_exists(self.client, request):
                self.note(discussion,
                          "⚠️ Review request delivery is uncertain: no matching worker run is visible yet. "
                          "A targeted intake rerun will check without submitting another request. If this persists, "
                          "a maintainer must verify whether the matching review run was received, then "
                          "repair the pending request journal before retrying. Posting /task does not "
                          "retry this review request.",
                          "intake.review-delivery-uncertain", episode)
                return "review_pending"
        else:
            if (not self.unchanged(discussion)
                    or review_episode(discussion, self.client.comments(discussion["id"]), self.bot_login) != episode):
                return "superseded"
            self.note(discussion, render_science_request("review", accepted=False),
                      "intake.review-pending", episode)
            dispatch_request(self.client, request)
        self.note(discussion, render_science_request("review", accepted=True),
                  "intake.review-accepted", episode)
        return "review_queued"

    def commands(self, discussion, *, science_valid, review, only="task"):
        if self.command_id == "":
            return False
        observed = False
        candidates = ([self.client.graphql(COMMENT_QUERY, id=self.command_id)["node"]]
                      if self.command_id else self.client.command_comments(discussion["id"]))
        for listed in candidates:
            if not listed or (self.command_id and listed["id"] != self.command_id):
                continue
            if parse_dispatch_command(listed.get("body")) != only or not self.policy.accepts_command(listed):
                continue
            # Re-read comment, membership and proposal immediately before action.
            comment = self.client.graphql(COMMENT_QUERY, id=listed["id"])["node"]
            if not comment or comment["id"] != listed["id"] or not self.policy.accepts_command(comment):
                continue
            parent = comment.get("discussion", {})
            if parent.get("id") != discussion["id"] or parent.get("repository", {}).get("nameWithOwner") != SOURCE:
                continue
            kind = parse_dispatch_command(comment.get("body"))
            author = comment.get("author") or {}
            if (kind != only or author.get("__typename") != "User"
                    or comment.get("updatedAt") != comment.get("createdAt")
                    or (kind == "reset" and comment.get("replyTo") is not None)):
                continue
            proposal_author = discussion.get("author") or {}
            if not (author.get("id") and author.get("id") == proposal_author.get("id")):
                if not owner_lookup(self.client, author.get("login", "")):
                    continue
            if not self.unchanged(discussion):
                return True
            comments = self.client.comments(discussion["id"])
            if self.journaled(comments, "intake.accepted", kind + ":" + comment["id"]):
                continue
            observed = True
            if kind == "task" and (not science_valid or not review or review["decision"] != "Pass"):
                self.note(discussion, "A current passing Science proposal review is required before /task.",
                          "intake.command-held", comment["id"])
                continue
            digest = canonical_proposal_hash(discussion["title"], discussion["body"])
            self.note(discussion, "This proposal version is managed by an explicit task command.",
                      "intake.manual-version", digest)
            self.dispatch(discussion, comment["id"], kind=kind, trigger_kind="comment",
                          review_id=review["review_comment_id"] if review else None)
        return observed

    def process(self, listed):
        if not self.eligible(listed):
            return "ignored"
        discussion = self.current(listed["id"])
        if not self.eligible(discussion) or discussion["id"] != listed["id"]:
            return "ignored"
        valid_contract = contract_is_valid(discussion["body"], self.contract_reader)
        answers, route, routing_error = None, None, False
        try:
            answers = intake_answers(discussion["body"])
            route = select(discussion["body"])
        except ValueError:
            # Legacy malformed contracts still get the contract diagnostic;
            # explicit incomplete or contradictory intake gets a routing one.
            routing_error = answers is None or answers.explicit
        valid = valid_contract and route == "science" and not routing_error
        if self.preview:
            if routing_error:
                return "invalid_intake"
            if answers.explicit and route == "general":
                return "wrong_pipeline"
            return "ready" if valid else "invalid_contract"
        # Reset remains usable even when the review provider is unavailable.
        if self.commands(discussion, science_valid=valid, review=None, only="reset"):
            return "commands_checked"
        # Domain, not the selected pipeline, determines the visible tag. Old
        # contract-only Science proposals remain readable without rewriting them.
        label = (answers.discussion_label if answers and answers.explicit else
                 "science task" if valid else None)
        if label:
            if not self.unchanged(discussion):
                return "superseded"
            sync_domain_label(self.client, discussion, label)
            if not self.unchanged(discussion):
                return "superseded"
        if routing_error or (answers.explicit and route == "general"):
            digest = canonical_proposal_hash(discussion["title"], discussion["body"])
            self.note(discussion,
                      "X accepts Science (AI4Sci) proposals within the task-intake training boundary. "
                      "Record one Domain row and one Involves model training row from task-intake. "
                      "AI4AI, deep-learning training and model-training-dominated tasks use proposal-agent and "
                      "[OpenRSI-Index Task Ideas](https://github.com/OpenRSI-Foundation/OpenRSI-Index/discussions/categories/task-ideas). "
                      "Resolve conflicting intake answers or contracts before continuing. No review was performed.",
                      "intake.routing", digest)
            return "invalid_intake" if routing_error else "wrong_pipeline"
        comments = self.client.comments(discussion["id"])
        review = find_completed_review([c for c in comments if SCIENCE_MARKER in c.get("body", "")],
                    discussion["title"], discussion["body"], discussion["id"], self.bot_login)
        digest = canonical_proposal_hash(discussion["title"], discussion["body"])
        # An explicit reset stops automatic processing of this exact version,
        # including a review that has not yet been requested. A queued worker
        # independently rechecks reset/history before publishing its result.
        if review is None and self.journaled(comments, "intake.manual-version", digest):
            self.commands(discussion, science_valid=valid, review=None)
            return "commands_checked"
        review_status = None
        if valid and review is None and not self.command_id:
            review_status = self.queue_review(discussion, comments)
        elif not valid:
            digest = canonical_proposal_hash(discussion["title"], discussion["body"])
            self.note(discussion, "Science intake requires a complete Benchmark proposal table or a Discovery proposal with one complete canonical science-contract YAML block. No review was performed.",
                      "intake.contract", digest)
        if self.commands(discussion, science_valid=valid, review=review):
            return "commands_checked"
        if self.command_id:
            return "command_ignored"
        digest = canonical_proposal_hash(discussion["title"], discussion["body"])
        if self.journaled(self.client.comments(discussion["id"]), "intake.manual-version", digest):
            return "commands_checked"
        if not valid or not review or review["decision"] != "Pass":
            return review_status or "reviewed"
        if find_published_repository(self.client.comments(discussion["id"]), discussion["id"], self.bot_login):
            return "published"
        if not self.unchanged(discussion):
            return "superseded"
        return self.dispatch(discussion, review["review_comment_id"])


def main(argv=None):
    parser = argparse.ArgumentParser(description="Skills X Science intake (private data never printed)")
    parser.add_argument("--check", action="store_true", help="read-only scope/contract check; no model or mutations")
    parser.add_argument("--discussion-id", help="explicit single-Discussion recovery; never scan the repository")
    parser.add_argument("--source-run-id", type=int, help="native X event workflow run")
    parser.add_argument("--source-run-attempt", type=int)
    args = parser.parse_args(argv)
    if not args.check and any(os.environ.get(flag) != "true" for flag in ("RSI_X_BOT_ENABLED", "RSI_SCIENCE_PIPELINE_ENABLED")):
        print("X Science intake is disabled.")
        return 0
    try:
        if os.environ.get("GITHUB_REPOSITORY") != "OpenRSI-Foundation/RSI-Skills":
            raise ValueError("unexpected workflow repository")
        policy = policy_from_environment()
        event = None
        if args.source_run_id is not None or args.source_run_attempt is not None:
            if args.discussion_id:
                raise ValueError("conflicting intake targets")
            from .science_events import load_source_event, source_api
            event = load_source_event(source_api(os.environ["SOURCE_GITHUB_TOKEN"]),
                args.source_run_id, args.source_run_attempt, os.environ.get("RSI_X_EVENTS_TRUSTED_SHA", ""),
                trusted_workflow_blob=os.environ.get("RSI_X_EVENTS_TRUSTED_WORKFLOW_BLOB", ""),
                created_since=policy.created_since)
            discussion_id = event["discussion_node_id"]
        else:
            discussion_id = args.discussion_id
        if not isinstance(discussion_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", discussion_id):
            raise ValueError("exactly one Discussion target is required")
        intake = Intake(SafeGitHubClient(), policy, preview=args.check,
                        command_id=event["comment_node_id"] if event else None)
        discussion = intake.current(discussion_id)
        if event and (not discussion or discussion.get("number") != event["discussion_number"]):
            raise ValueError("Discussion identity mismatch")
        status = intake.process(discussion)
        print("X Science targeted intake " + ("check " if args.check else "") + "completed: " + status)
        return 0
    except MissingLabelError:
        print("X is missing a required domain label. Create 'science task' and 'general task' "
              "in OpenRSI-X repository labels; no new App or Secret is required.", file=sys.stderr)
        return 1
    except Exception:
        print("X Science intake could not complete. Check configured access, scope and service availability.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
