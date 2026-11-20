"""Sync domain labels on X Discussions without changing approved proposal text.

The intake supplies a freshly fetched Discussion and the label selected from
its domain. Only existing repository labels are applied: the Dispatcher has
Discussion write access, not authority to create repository labels.
"""
from __future__ import annotations

from collections.abc import Iterable
import re

from automation.github_retry import retry_call

SOURCE = "OpenRSI-Foundation/OpenRSI-X"
MANAGED_LABELS = ("general task", "science task")
_NODE = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")

LABEL_QUERY = """query DomainLabel($owner: String!, $name: String!, $label: String!) {
  repository(owner: $owner, name: $name) {
    nameWithOwner label(name: $label) { id name }
  }
}"""
LABELS_QUERY = """query DiscussionLabels($id: ID!, $cursor: String) {
  node(id: $id) { ... on Discussion {
    id repository { nameWithOwner } category { name }
    labels(first: 100, after: $cursor) {
      nodes { id name } pageInfo { hasNextPage endCursor }
    }
  } }
}"""
ADD_LABEL = """mutation($labelable: ID!, $label: ID!) {
  addLabelsToLabelable(input: {labelableId: $labelable, labelIds: [$label]}) {
    clientMutationId
  }
}"""
REMOVE_LABEL = """mutation($labelable: ID!, $label: ID!) {
  removeLabelsFromLabelable(input: {labelableId: $labelable, labelIds: [$label]}) {
    clientMutationId
  }
}"""


class MissingLabelError(ValueError):
    """Repository setup is incomplete; runtime cannot create its own labels."""


def plan(label: str, current: Iterable[str]) -> tuple[str, list[str], list[str]]:
    """Return the desired label and only managed names to add and remove."""
    if label not in MANAGED_LABELS:
        raise ValueError("unsupported Discussion domain label")
    names = set(current)
    return (label, [] if label in names else [label],
            [name for name in MANAGED_LABELS if name != label and name in names])


def _graphql(client, query, **fields):
    return retry_call(lambda: client.graphql(query, **fields),
                      sleep=getattr(client, "sleep", None),
                      clock=getattr(client, "clock", None))


def _check_source(discussion, expected_id=None):
    if (not isinstance(discussion, dict)
            or discussion.get("repository", {}).get("nameWithOwner") != SOURCE
            or discussion.get("category", {}).get("name") != "Ideas"
            or not isinstance(discussion.get("id"), str)
            or not _NODE.fullmatch(discussion["id"])
            or (expected_id is not None and discussion["id"] != expected_id)):
        raise ValueError("domain labeling requires an X Ideas Discussion")


def _current_labels(client, discussion):
    """Read all pages before planning; a stale managed label can be on page 2."""
    result, seen = {}, set()
    current = discussion
    while True:
        _check_source(current, discussion["id"])
        connection = current.get("labels")
        if not isinstance(connection, dict) or not isinstance(connection.get("nodes"), list):
            raise ValueError("Discussion label snapshot is missing")
        for node in connection["nodes"]:
            if (not isinstance(node, dict) or not isinstance(node.get("name"), str)
                    or not isinstance(node.get("id"), str) or not _NODE.fullmatch(node["id"])):
                raise ValueError("invalid Discussion label")
            if node["name"] in result and result[node["name"]] != node["id"]:
                raise ValueError("conflicting Discussion label identity")
            result[node["name"]] = node["id"]
        page = connection.get("pageInfo")
        if not isinstance(page, dict) or type(page.get("hasNextPage")) is not bool:
            raise ValueError("invalid Discussion label pagination")
        if not page["hasNextPage"]:
            return result
        cursor = page.get("endCursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError("invalid Discussion label pagination")
        seen.add(cursor)
        current = _graphql(client, LABELS_QUERY, id=discussion["id"], cursor=cursor).get("node")


def sync_domain_label(client, discussion, label: str) -> tuple[str, list[str], list[str]]:
    """Apply an X domain label, preserving unrelated labels and all content.

The caller must fetch the current proposal before selecting ``label``. Every
page's source is checked. Validate the desired repository label before removing
anything, then add before remove so an interrupted sync retains a domain label.
GraphQL label mutations are idempotent, including after a lost response.
"""
    plan(label, ())  # Reject arbitrary label names before any API access.
    _check_source(discussion)
    current = _current_labels(client, discussion)
    result = plan(label, current)
    _, add, remove = result
    if not add and not remove:
        return result

    repository = _graphql(client, LABEL_QUERY,
                          owner="OpenRSI-Foundation", name="OpenRSI-X", label=label).get("repository")
    if not isinstance(repository, dict) or repository.get("nameWithOwner") != SOURCE:
        raise ValueError("unexpected domain label repository")
    desired = repository.get("label")
    if desired is None:
        raise MissingLabelError(
            f"Create the {label!r} repository label in OpenRSI-Foundation/OpenRSI-X "
            "before enabling Discussion intake; the runtime only applies existing labels.")
    if (not isinstance(desired, dict) or desired.get("name") != label
            or not isinstance(desired.get("id"), str) or not _NODE.fullmatch(desired["id"])):
        raise ValueError("unexpected domain label identity")
    if label in current and current[label] != desired["id"]:
        raise ValueError("conflicting domain label identity")
    for name in add:
        _graphql(client, ADD_LABEL, labelable=discussion["id"], label=desired["id"])
    for name in remove:
        _graphql(client, REMOVE_LABEL, labelable=discussion["id"], label=current[name])
    return result
