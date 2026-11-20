"""Verify a native X Discussion event before it can enter the private pipeline.

The X workflow emits identifiers only. Neither the host bridge nor Skills trusts
an artifact by itself: both verify its workflow, native event and approved commit.
The consumer subsequently re-fetches the Discussion and applies current policy.
"""
from __future__ import annotations

import hashlib
import base64
import binascii
import io
import json
import os
import re
import subprocess
import zipfile
from datetime import datetime

from automation.github_retry import GitHubTransientError, retry_call

SOURCE = "OpenRSI-Foundation/OpenRSI-X"
WORKFLOW = ".github/workflows/x-science-events.yml"
MAX_ARCHIVE = 65536
MAX_EVENT = 4096
_NODE = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")
_KEYS = frozenset({"schema_version", "source_repository", "source_run_id",
    "source_run_attempt", "event_name", "event_action", "discussion_number",
    "discussion_node_id", "comment_node_id"})


def positive_int(value):
    if type(value) is not int or value <= 0:
        raise ValueError("invalid event identifier")
    return value


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate event field")
        value[key] = item
    return value


def validate_event(event):
    if not isinstance(event, dict) or set(event) != _KEYS:
        raise ValueError("invalid event schema")
    if type(event["schema_version"]) is not int or event["schema_version"] != 1:
        raise ValueError("unknown event schema")
    if event["source_repository"] != SOURCE:
        raise ValueError("wrong event source")
    for key in ("source_run_id", "source_run_attempt", "discussion_number"):
        positive_int(event[key])
    if not isinstance(event["discussion_node_id"], str) or not _NODE.fullmatch(event["discussion_node_id"]):
        raise ValueError("invalid Discussion identifier")
    pair = (event["event_name"], event["event_action"])
    if pair not in {("discussion", "created"), ("discussion", "edited"), ("discussion_comment", "created")}:
        raise ValueError("unsupported event")
    comment = event["comment_node_id"]
    if (not isinstance(comment, str) or
            (pair[0] == "discussion" and comment != "") or
            (pair[0] == "discussion_comment" and not _NODE.fullmatch(comment))):
        raise ValueError("invalid event comment")
    return event


def validate_pin(trusted_sha, trusted_workflow_blob):
    # Keep old deployments valid, but never silently fall back between policies.
    if bool(trusted_sha) == bool(trusted_workflow_blob):
        raise ValueError("exactly one approved source pin is required")
    if not isinstance(trusted_sha or trusted_workflow_blob, str) or not re.fullmatch(
            r"[0-9a-f]{40}", trusted_sha or trusted_workflow_blob):
        raise ValueError("invalid approved source pin")


def verify_workflow_blob(call, commit, approved_blob):
    # Fetch ONLY the trusted workflow path at the immutable run commit. No
    # checkout, imports or execution of source files, redirects or artifact code.
    data = call(f"repos/{SOURCE}/contents/{WORKFLOW}?ref={commit}")
    if (not isinstance(data, dict) or data.get("type") != "file"
            or data.get("path") != WORKFLOW or data.get("sha") != approved_blob
            or data.get("encoding") != "base64" or not isinstance(data.get("content"), str)
            or len(data["content"]) > 100000):
        raise ValueError("unapproved source workflow")
    try:
        raw = base64.b64decode(data["content"].replace("\n", ""), validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("invalid source workflow bytes") from None
    digest = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
    if len(raw) > 65536 or digest != approved_blob:
        raise ValueError("source workflow checksum mismatch")


def load_source_event(call, run_id, attempt, trusted_sha="", *, created_since=None,
                      trusted_workflow_blob=""):
    """call(endpoint, binary=False) returns decoded JSON, or ZIP bytes.

    No artifact paths are extracted and no supplied URL is followed. The exact
    source workflow must be approved separately; PR/manual/scheduled runs cannot
    impersonate a native Discussion event.
    """
    positive_int(run_id)
    positive_int(attempt)
    validate_pin(trusted_sha, trusted_workflow_blob)
    prefix = f"repos/{SOURCE}/actions"
    run = call(f"{prefix}/runs/{run_id}/attempts/{attempt}")
    if (not isinstance(run, dict) or run.get("id") != run_id or run.get("run_attempt") != attempt
            or run.get("event") not in {"discussion", "discussion_comment"}
            or run.get("path") != WORKFLOW or run.get("head_branch") != "main"
            or not isinstance(run.get("head_sha"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", run["head_sha"])
            or (trusted_sha and run["head_sha"] != trusted_sha)
            or run.get("repository", {}).get("full_name") != SOURCE
            or run.get("head_repository", {}).get("full_name") != SOURCE
            or run.get("status") != "completed" or run.get("conclusion") != "success"):
        raise ValueError("untrusted source workflow run")
    if trusted_workflow_blob:
        verify_workflow_blob(call, run["head_sha"], trusted_workflow_blob)
    if created_since is not None:
        def instant(value):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("event cutoff requires timezone")
            return parsed
        if instant(run.get("created_at", "")) < instant(created_since):
            raise ValueError("event precedes enabled intake window")
    # Read every artifact page; reject duplicate names, including expired copies.
    matches = []
    name = f"x-science-event-{run_id}-{attempt}"
    for page in range(1, 101):
        data = call(f"{prefix}/runs/{run_id}/artifacts?per_page=100&page={page}")
        items = data.get("artifacts") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ValueError("invalid artifact listing")
        matches.extend(item for item in items if isinstance(item, dict) and item.get("name") == name)
        if len(items) < 100:
            break
    else:
        raise ValueError("artifact pagination exceeds bounds")
    if len(matches) != 1:
        raise ValueError("missing or ambiguous event artifact")
    artifact = matches[0]
    artifact_id = positive_int(artifact.get("id"))
    size = positive_int(artifact.get("size_in_bytes"))
    if artifact.get("expired") is not False or size > MAX_ARCHIVE:
        raise ValueError("expired or oversized event artifact")
    origin = artifact.get("workflow_run", {})
    if origin.get("id") != run_id or origin.get("head_sha") != run["head_sha"]:
        raise ValueError("artifact origin mismatch")
    raw = call(f"{prefix}/artifacts/{artifact_id}/zip", binary=True)
    if not isinstance(raw, bytes) or len(raw) > MAX_ARCHIVE:
        raise ValueError("invalid event archive")
    digest = artifact.get("digest")
    if not isinstance(digest, str) or digest != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise ValueError("event archive checksum mismatch")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if (len(entries) != 1 or entries[0].filename != "event.json"
                    or entries[0].file_size > MAX_EVENT or entries[0].flag_bits & 1
                    or (entries[0].external_attr >> 16) & 0o170000 == 0o120000):
                raise ValueError("invalid event archive member")
            event = validate_event(json.loads(archive.read(entries[0]), object_pairs_hook=_unique))
    except (zipfile.BadZipFile, UnicodeError, RuntimeError) as error:
        raise ValueError("invalid event archive") from error
    if (event["source_run_id"] != run_id or event["source_run_attempt"] != attempt
            or event["event_name"] != run["event"]):
        raise ValueError("event provenance mismatch")
    return event


def source_api(token, *, runner=subprocess.run):
    """Read-only gh transport using only the existing X-scoped App token."""
    if not token:
        raise ValueError("missing source access")

    def call(endpoint, *, binary=False):
        content_path = f"repos/{SOURCE}/contents/{WORKFLOW}?ref="
        if not (endpoint.startswith(f"repos/{SOURCE}/actions/") or
                (endpoint.startswith(content_path) and re.fullmatch(r"[0-9a-f]{40}", endpoint[len(content_path):]))):
            raise ValueError("unexpected event API endpoint")
        env = {key: value for key, value in os.environ.items()
               if key not in {"GH_TOKEN", "GITHUB_TOKEN", "SOURCE_GITHUB_TOKEN", "DISPATCH_GITHUB_TOKEN"}}
        env["GH_TOKEN"] = token

        def once():
            try:
                result = runner(["gh", "api", endpoint], env=env, capture_output=True, timeout=30, check=False)
                if result.returncode and b"terminal escape sequences" in result.stderr:
                    result = runner(["gh", "api", "--allow-escape-sequences", endpoint],
                                    env=env, capture_output=True, timeout=30, check=False)
            except subprocess.TimeoutExpired:
                raise GitHubTransientError(operation="discussion.event") from None
            if result.returncode:
                # No untrusted bodies, tokens, signed artifact URLs or stderr in logs.
                raise RuntimeError("source event API request failed")
            return result.stdout if binary else json.loads(result.stdout)
        return retry_call(once)
    return call
