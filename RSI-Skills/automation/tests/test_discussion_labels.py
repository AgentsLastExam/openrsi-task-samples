from copy import deepcopy

import pytest

from automation.discussion_task import discussion_labels as labels
from automation.discussion_task.proposal import canonical_proposal_hash
from automation.github_retry import GitHubTransientError


def connection(names, more=False, cursor=None):
    return {"nodes": [{"id": "LA_" + name.replace(" ", "_"), "name": name} for name in names],
            "pageInfo": {"hasNextPage": more, "endCursor": cursor}}


def discussion(names=()):
    return {"id": "D_test34", "number": 34, "title": "Approved title",
            "body": "Unchanged proposal and contract", "closed": False,
            "repository": {"nameWithOwner": labels.SOURCE}, "category": {"name": "Ideas"},
            "labels": connection(names)}


class Client:
    clock = staticmethod(lambda: 0)
    sleep = staticmethod(lambda _: None)

    def __init__(self, value=None):
        self.discussion = deepcopy(value if value is not None else discussion())
        self.repository_labels = {name: {"id": "LA_" + name.replace(" ", "_"), "name": name}
                                  for name in labels.MANAGED_LABELS}
        self.calls, self.pages = [], {}
        self.lose_once = set()
        self.fail_read_once = False

    def graphql(self, query, **fields):
        self.calls.append((query, fields))
        if query == labels.LABEL_QUERY:
            if self.fail_read_once:
                self.fail_read_once = False
                raise GitHubTransientError(503, operation="discussion.labels")
            return {"repository": {"nameWithOwner": labels.SOURCE,
                                   "label": deepcopy(self.repository_labels.get(fields["label"]))}}
        if query == labels.LABELS_QUERY:
            return {"node": deepcopy(self.pages[fields["cursor"]])}
        assert query in (labels.ADD_LABEL, labels.REMOVE_LABEL)
        assert fields["labelable"] == self.discussion["id"]
        values = self.discussion["labels"]["nodes"]
        if query == labels.ADD_LABEL:
            if not any(node["id"] == fields["label"] for node in values):
                values.append(deepcopy(next(node for node in self.repository_labels.values()
                                            if node["id"] == fields["label"])))
            result = {"addLabelsToLabelable": {"clientMutationId": None}}
        else:
            self.discussion["labels"]["nodes"] = [node for node in values if node["id"] != fields["label"]]
            result = {"removeLabelsFromLabelable": {"clientMutationId": None}}
        if query in self.lose_once:
            self.lose_once.remove(query)
            raise GitHubTransientError(operation="discussion.labels")
        return result


@pytest.mark.parametrize("desired,current,add,remove", [
    ("science task", [], ["science task"], []),
    ("science task", ["science task", "bug"], [], []),
    ("science task", ["general task", "bug"], ["science task"], ["general task"]),
    ("general task", ["science task", "help wanted"], ["general task"], ["science task"]),
    ("science task", ["science task", "general task"], [], ["general task"]),
])
def test_only_domain_labels_are_managed(desired, current, add, remove):
    assert labels.plan(desired, current) == (desired, add, remove)


def test_sync_adds_before_removing_and_keeps_content_and_other_labels():
    snapshot = discussion(["general task", "bug"])
    before = deepcopy(snapshot)
    digest = canonical_proposal_hash(snapshot["title"], snapshot["body"])
    client = Client(snapshot)
    assert labels.sync_domain_label(client, snapshot, "science task") == (
        "science task", ["science task"], ["general task"])
    assert [query for query, _ in client.calls] == [labels.LABEL_QUERY, labels.ADD_LABEL, labels.REMOVE_LABEL]
    assert {node["name"] for node in client.discussion["labels"]["nodes"]} == {"science task", "bug"}
    assert snapshot == before
    assert canonical_proposal_hash(client.discussion["title"], client.discussion["body"]) == digest
    client.calls.clear()
    assert labels.sync_domain_label(client, deepcopy(client.discussion), "science task") == ("science task", [], [])
    assert client.calls == []


def test_sync_reads_all_label_pages_and_removes_managed_label_after_page_one():
    snapshot = discussion()
    snapshot["labels"] = connection([f"custom{i}" for i in range(100)], True, "page2")
    page2 = discussion(["science task"])
    page2["labels"]["pageInfo"] = {"hasNextPage": True, "endCursor": "page3"}
    page3 = discussion(["general task", "last unrelated"])
    client = Client(snapshot)
    client.pages = {"page2": page2, "page3": page3}
    assert labels.sync_domain_label(client, snapshot, "science task") == ("science task", [], ["general task"])
    assert [fields["cursor"] for query, fields in client.calls if query == labels.LABELS_QUERY] == ["page2", "page3"]
    assert [fields["label"] for query, fields in client.calls if query == labels.REMOVE_LABEL] == ["LA_general_task"]
    assert not any(query == labels.ADD_LABEL for query, _ in client.calls)


@pytest.mark.parametrize("loss", [labels.ADD_LABEL, labels.REMOVE_LABEL])
def test_lost_mutation_response_is_retried_idempotently(loss):
    client = Client(discussion(["general task", "bug"]))
    client.lose_once.add(loss)
    labels.sync_domain_label(client, deepcopy(client.discussion), "science task")
    assert len([query for query, _ in client.calls if query == loss]) == 2
    assert sorted(node["name"] for node in client.discussion["labels"]["nodes"]) == ["bug", "science task"]


def test_read_transient_error_is_retried():
    client = Client()
    client.fail_read_once = True
    labels.sync_domain_label(client, deepcopy(client.discussion), "science task")
    assert len([query for query, _ in client.calls if query == labels.LABEL_QUERY]) == 2


@pytest.mark.parametrize("current", [["general task"], ["science task", "general task"]])
def test_missing_desired_label_never_removes_existing_labels(current):
    client = Client(discussion(current))
    del client.repository_labels["science task"]
    with pytest.raises(labels.MissingLabelError, match="Create.*science task.*OpenRSI-Foundation/OpenRSI-X"):
        labels.sync_domain_label(client, deepcopy(client.discussion), "science task")
    assert [query for query, _ in client.calls] == [labels.LABEL_QUERY]
    assert [node["name"] for node in client.discussion["labels"]["nodes"]] == current


@pytest.mark.parametrize("source,category", [
    ("OpenRSI-Foundation/OpenRSI-Index", "Task Ideas"),
    ("other/OpenRSI-X", "Ideas"),
    (labels.SOURCE, "General"),
])
def test_foreign_sources_are_rejected_without_api_calls(source, category):
    snapshot = discussion()
    snapshot["repository"]["nameWithOwner"] = source
    snapshot["category"]["name"] = category
    client = Client(snapshot)
    with pytest.raises(ValueError, match="X Ideas"):
        labels.sync_domain_label(client, snapshot, "science task")
    assert not client.calls


def test_unmanaged_desired_label_is_rejected_without_api_calls():
    client = Client()
    with pytest.raises(ValueError, match="unsupported"):
        labels.sync_domain_label(client, client.discussion, "arbitrary label")
    assert not client.calls


@pytest.mark.parametrize("bad_page", ["foreign-source", "foreign-id", "cursor-loop", "missing-cursor"])
def test_invalid_later_page_cannot_cause_mutations(bad_page):
    snapshot = discussion(["general task"])
    snapshot["labels"]["pageInfo"] = {"hasNextPage": True, "endCursor": "page2"}
    page2 = discussion([])
    if bad_page == "foreign-source":
        page2["repository"]["nameWithOwner"] = "other/OpenRSI-X"
    elif bad_page == "foreign-id":
        page2["id"] = "D_other"
    else:
        page2["labels"]["pageInfo"] = {"hasNextPage": True,
                                       "endCursor": "page2" if bad_page == "cursor-loop" else None}
    client = Client(snapshot)
    client.pages["page2"] = page2
    with pytest.raises(ValueError):
        labels.sync_domain_label(client, snapshot, "science task")
    assert all(query == labels.LABELS_QUERY for query, _ in client.calls)


def test_wrong_repository_label_identity_cannot_cause_mutations():
    client = Client(discussion(["general task"]))
    client.repository_labels["science task"]["name"] = "general task"
    with pytest.raises(ValueError, match="identity"):
        labels.sync_domain_label(client, client.discussion, "science task")
    assert [query for query, _ in client.calls] == [labels.LABEL_QUERY]
