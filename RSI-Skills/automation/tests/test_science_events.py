from copy import deepcopy
import hashlib
import io
import json
import zipfile
from types import SimpleNamespace

import pytest

from automation.discussion_task import science_events as events
from automation.discussion_task import science_intake as intake
from automation.tests.test_science_intake import Client, command, discussion, engine, trusted_review

SHA = "a" * 40


def envelope(**overrides):
    return dict(schema_version=1, source_repository=events.SOURCE,
                source_run_id=123, source_run_attempt=2, event_name="discussion",
                event_action="edited", discussion_number=34,
                discussion_node_id="D_science34", comment_node_id="", **overrides)


def archive(payload=None, name="event.json", extra=None):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as output:
        output.writestr(name, json.dumps(envelope() if payload is None else payload))
        if extra:
            output.writestr(*extra)
    return stream.getvalue()


class Source:
    def __init__(self, payload=None):
        self.run = dict(id=123, run_attempt=2, event="discussion", path=events.WORKFLOW,
                        head_branch="main", head_sha=SHA, repository={"full_name": events.SOURCE},
                        head_repository={"full_name": events.SOURCE}, status="completed", conclusion="success",
                        created_at="2026-10-25T01:00:00Z")
        self.raw = archive(payload)
        self.item = dict(id=88, name="x-science-event-123-2", size_in_bytes=len(self.raw),
                         expired=False, workflow_run={"id": 123, "head_sha": SHA})
        self.digest()
        self.items = [self.item]
        self.calls = []

    def digest(self):
        self.item["digest"] = "sha256:" + hashlib.sha256(self.raw).hexdigest()

    def __call__(self, endpoint, *, binary=False):
        self.calls.append(endpoint)
        if endpoint.endswith("/attempts/2"):
            return deepcopy(self.run)
        if "/artifacts?" in endpoint:
            return {"artifacts": deepcopy(self.items)}
        assert endpoint.endswith("/artifacts/88/zip") and binary
        return self.raw


def test_native_event_requires_verified_workflow_and_immutable_artifact():
    source = Source()
    assert events.load_source_event(source, 123, 2, SHA) == envelope()
    assert len(source.calls) == 3


def test_event_cutoff_applies_to_event_not_original_proposal_creation():
    source = Source()
    with pytest.raises(ValueError):
        events.load_source_event(source, 123, 2, SHA, created_since="2026-10-26T00:00:00Z")
    assert events.load_source_event(source, 123, 2, SHA, created_since="2026-10-25T00:00:00Z")
    assert intake.Policy("2026-10-25T00:00:00Z").accepts(discussion())


@pytest.mark.parametrize("key,value", [
    ("event", "pull_request"), ("event", "workflow_dispatch"), ("event", "schedule"),
    ("path", ".github/workflows/other.yml"), ("head_branch", "feature"),
    ("head_sha", "b" * 40), ("run_attempt", 1), ("id", 124),
    ("repository", {"full_name": "other/X"}), ("head_repository", {"full_name": "other/X"}),
    ("status", "in_progress"), ("conclusion", "failure"),
])
def test_forged_or_unapproved_run_cannot_read_artifact(key, value):
    source = Source(); source.run[key] = value
    with pytest.raises(ValueError): events.load_source_event(source, 123, 2, SHA)
    assert len(source.calls) == 1


@pytest.mark.parametrize("key,value", [
    ("expired", True), ("size_in_bytes", 65537), ("digest", "sha256:bad"),
    ("workflow_run", {"id": 124, "head_sha": SHA}),
    ("workflow_run", {"id": 123, "head_sha": "b" * 40}),
    ("name", "x-science-event-123-1"), ("id", True),
])
def test_artifact_integrity_is_required(key, value):
    source = Source(); source.item[key] = value
    with pytest.raises(ValueError): events.load_source_event(source, 123, 2, SHA)


def test_duplicate_archive_and_untrusted_zip_members_are_rejected():
    source = Source(); source.items.append(deepcopy(source.item))
    with pytest.raises(ValueError): events.load_source_event(source, 123, 2, SHA)
    for raw in (archive(name="../event.json"), archive(extra=("script.py", "bad")),
                archive(payload={"body": "PRIVATE" * 5000})):
        source = Source(); source.raw = raw; source.digest()
        with pytest.raises(ValueError): events.load_source_event(source, 123, 2, SHA)


@pytest.mark.parametrize("key,value", [
    ("source_repository", "OpenRSI-Foundation/OpenRSI-Index"), ("schema_version", True),
    ("discussion_number", True), ("discussion_number", 0), ("source_run_id", 124),
    ("source_run_attempt", 1), ("event_action", "deleted"),
    ("discussion_node_id", "$(touch /tmp/bad)"), ("comment_node_id", "DC_unexpected"),
])
def test_envelope_is_data_and_bound_to_run(key, value):
    payload = envelope(); payload[key] = value
    with pytest.raises(ValueError): events.load_source_event(Source(payload), 123, 2, SHA)


def test_missing_pin_and_bool_identifiers_fail_closed():
    for run, attempt, sha in ((True, 2, SHA), (123, 0, SHA), (123, 2, "")):
        with pytest.raises(ValueError): events.load_source_event(Source(), run, attempt, sha)


def test_binary_source_transport_retries_only_terminal_escape_refusal():
    calls = []
    def runner(args, **kwargs):
        calls.append(args)
        assert kwargs["env"]["GH_TOKEN"] == "source-only"
        assert "source-only" not in " ".join(args)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"terminal escape sequences")
        return SimpleNamespace(returncode=0, stdout=b"ZIP", stderr=b"")
    assert events.source_api("source-only", runner=runner)(f"repos/{events.SOURCE}/actions/artifacts/88/zip", binary=True) == b"ZIP"
    assert "--allow-escape-sequences" in calls[1]


def test_discussion_edit_never_replays_historical_commands():
    client = Client(); command(client, body="/reset")
    processor = intake.Intake(client, engine(client).policy, command_id="")
    assert processor.process(discussion()) == "review_queued"
    assert len(client.sent) == 1
    assert "event_type=discussion_proposal_review" in client.sent[0]


def test_comment_event_only_processes_its_fresh_authorized_command():
    client = Client(); trusted_review(client)
    command(client, body="/reset", node_id="DC_old")
    command(client, node_id="DC_new")
    processor = intake.Intake(client, engine(client).policy, command_id="DC_new")
    assert processor.process(discussion()) == "commands_checked"
    assert len(client.sent) == 1
    assert "event_type=discussion_task_command" in client.sent[0]


def test_untrusted_comment_cannot_start_review_or_generation():
    client = Client(); command(client, actor="stranger")
    processor = intake.Intake(client, engine(client).policy, command_id="DC_command")
    assert processor.process(discussion()) == "command_ignored"
    assert not client.sent


def setup_cli(monkeypatch, client):
    for key, value in {"GITHUB_REPOSITORY": "OpenRSI-Foundation/RSI-Skills",
                       "RSI_X_BOT_ENABLED": "true", "RSI_SCIENCE_PIPELINE_ENABLED": "true",
                       "RSI_X_INTAKE_START_AT": "2026-10-25T00:00:00Z",
                       "RSI_X_INTAKE_DISCUSSIONS": "34", "RSI_X_EVENTS_TRUSTED_SHA": SHA,
                       "SOURCE_GITHUB_TOKEN": "existing-source"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(intake, "SafeGitHubClient", lambda: client)
    monkeypatch.setattr(intake, "discussions", lambda _: pytest.fail("no repository scanning"))


def test_targeted_recovery_and_native_event_use_same_current_policy(monkeypatch):
    client = Client(); setup_cli(monkeypatch, client)
    assert intake.main(["--discussion-id", "D_science34", "--check"]) == 0
    assert not client.sent and not client.label_writes
    monkeypatch.setattr(events, "source_api", lambda _: Source())
    assert intake.main(["--source-run-id", "123", "--source-run-attempt", "2"]) == 0
    assert len(client.sent) == 1
    client = Client(); client.discussion["number"] = 35
    setup_cli(monkeypatch, client)
    assert intake.main(["--discussion-id", "D_science34"]) == 0
    assert not client.sent and not client.label_writes


def test_cli_rejects_unspecified_or_ambiguous_targets(monkeypatch):
    client = Client(); setup_cli(monkeypatch, client)
    assert intake.main([]) == 1
    assert intake.main(["--source-run-id", "123"]) == 1
    assert intake.main(["--source-run-id", "123", "--source-run-attempt", "2", "--discussion-id", "D34"]) == 1
    assert not client.sent


def test_read_only_check_needs_no_live_enablement(monkeypatch):
    client = Client(); setup_cli(monkeypatch, client)
    monkeypatch.setenv("RSI_X_BOT_ENABLED", "false")
    monkeypatch.setenv("RSI_SCIENCE_PIPELINE_ENABLED", "false")
    assert intake.main(["--discussion-id", "D_science34", "--check"]) == 0
    assert not client.sent and not client.label_writes and not client.items


def test_intake_workflow_has_no_schedule_and_cannot_read_arbitrary_source():
    from pathlib import Path
    import yaml
    path = Path(__file__).parents[2] / ".github/workflows/x-science-intake.yml"
    data = yaml.safe_load(path.read_text())
    trigger = data.get("on", data.get(True))
    assert set(trigger) == {"workflow_dispatch"}
    assert data["concurrency"]["queue"] == "max"
    assert "source_run_id" in trigger["workflow_dispatch"]["inputs"]
    assert "permission-actions: read" in path.read_text()


WORKFLOW_BYTES = b'name: trusted native producer\non: discussion\n'
BLOB = hashlib.sha1(b'blob ' + str(len(WORKFLOW_BYTES)).encode() + b'\0' + WORKFLOW_BYTES).hexdigest()


class BlobSource(Source):
    def __init__(self):
        import base64
        super().__init__()
        self.file = dict(type='file', path=events.WORKFLOW, sha=BLOB,
                         encoding='base64', content=base64.b64encode(WORKFLOW_BYTES).decode())

    def __call__(self, endpoint, *, binary=False):
        if '/contents/' in endpoint:
            self.calls.append(endpoint)
            assert endpoint == f'repos/{events.SOURCE}/contents/{events.WORKFLOW}?ref={self.run["head_sha"]}'
            return deepcopy(self.file)
        return super().__call__(endpoint, binary=binary)


def test_unrelated_main_changes_keep_approved_workflow_usable():
    for commit in (SHA, 'b' * 40):
        source = BlobSource()
        source.run['head_sha'] = source.item['workflow_run']['head_sha'] = commit
        assert events.load_source_event(source, 123, 2, trusted_workflow_blob=BLOB) == envelope()


@pytest.mark.parametrize('changes', [
    {'sha': 'c' * 40}, {'content': 'not-base64'}, {'content': ''},
    {'type': 'symlink'}, {'path': 'other.yml'}, {'encoding': 'none'},
    {'content': 'X' * 100001},
])
def test_changed_or_forged_workflow_never_reaches_event_artifact(changes):
    source = BlobSource(); source.file.update(changes)
    with pytest.raises(ValueError):
        events.load_source_event(source, 123, 2, trusted_workflow_blob=BLOB)
    assert not any('/artifacts' in path for path in source.calls)


def test_workflow_pin_does_not_relax_artifact_commit_binding():
    source = BlobSource(); source.item['workflow_run']['head_sha'] = 'b' * 40
    with pytest.raises(ValueError):
        events.load_source_event(source, 123, 2, trusted_workflow_blob=BLOB)


@pytest.mark.parametrize('sha,blob', [('', ''), (SHA, BLOB), ('', 'main'), ('', True)])
def test_source_pin_is_explicit_and_unambiguous(sha, blob):
    with pytest.raises(ValueError):
        events.load_source_event(BlobSource(), 123, 2, sha, trusted_workflow_blob=blob)


def test_blob_read_permission_is_limited_to_fixed_workflow_and_commit():
    def runner(args, **kwargs):
        return SimpleNamespace(returncode=0, stdout=b'{}', stderr=b'')
    call = events.source_api('existing-source', runner=runner)
    prefix = f'repos/{events.SOURCE}/contents/'
    assert call(prefix + events.WORKFLOW + '?ref=' + SHA) == {}
    for path in (prefix + 'private.txt?ref=' + SHA, prefix + events.WORKFLOW + '?ref=main',
                 prefix + events.WORKFLOW + '?ref=' + SHA + '&path=other'):
        with pytest.raises(ValueError): call(path)


def test_native_event_cli_can_use_blob_pin_with_actual_verifier(monkeypatch):
    client = Client(); setup_cli(monkeypatch, client)
    monkeypatch.setenv('RSI_X_EVENTS_TRUSTED_SHA', '')
    monkeypatch.setenv('RSI_X_EVENTS_TRUSTED_WORKFLOW_BLOB', BLOB)
    monkeypatch.setattr(events, 'source_api', lambda _: BlobSource())
    assert intake.main(['--source-run-id', '123', '--source-run-attempt', '2', '--check']) == 0
    assert not client.sent and not client.label_writes


@pytest.mark.parametrize('scope', ['', ' ', '*,34', 'all', '0', '34, 35'])
def test_environment_scope_never_opens_implicitly(monkeypatch, scope):
    monkeypatch.setenv('RSI_X_INTAKE_START_AT', '2026-10-25T00:00:00Z')
    monkeypatch.setenv('RSI_X_INTAKE_DISCUSSIONS', scope)
    with pytest.raises(ValueError): intake.policy_from_environment()


def test_all_ideas_uses_current_science_review_and_immediate_generation(monkeypatch):
    client = Client(); setup_cli(monkeypatch, client)
    monkeypatch.setenv('RSI_X_INTAKE_DISCUSSIONS', '*')
    client.discussion['number'] = 123456
    assert intake.main(['--discussion-id', 'D_science34']) == 0
    assert len(client.sent) == 1 and 'event_type=discussion_proposal_review' in client.sent[0]
    client.sent.clear(); trusted_review(client)
    assert intake.main(['--discussion-id', 'D_science34']) == 0
    assert len(client.sent) == 1 and 'event_type=discussion_task_command' in client.sent[0]
    assert intake.main(['--discussion-id', 'D_science34']) == 0
    assert len(client.sent) == 1


@pytest.mark.parametrize('domain,training,label', [
    ('AI4AI', 'Yes', 'general task'), ('AI4AI', 'No', 'general task'),
    ('AI4Sci', 'Yes', 'science task'),
])
def test_all_scope_preserves_general_routing_without_spending_science_review(monkeypatch, domain, training, label):
    from automation.tests.test_science_intake import intake_rows
    client = Client(); setup_cli(monkeypatch, client)
    monkeypatch.setenv('RSI_X_INTAKE_DISCUSSIONS', '*')
    client.discussion.update(number=34567, body=intake_rows(domain, training))
    assert intake.main(['--discussion-id', 'D_science34']) == 0
    assert not client.sent
    assert [x['name'] for x in client.discussion['labels']['nodes']] == [label]


@pytest.mark.parametrize('changes', [{'closed': True}, {'category': {'name': 'Announcements'}},
                                    {'repository': {'nameWithOwner': 'someone/X'}}])
def test_all_scope_still_rejects_ineligible_discussions(monkeypatch, changes):
    client = Client(); setup_cli(monkeypatch, client)
    monkeypatch.setenv('RSI_X_INTAKE_DISCUSSIONS', '*')
    client.discussion.update(changes)
    assert intake.main(['--discussion-id', 'D_science34']) == 0
    assert not client.sent and not client.label_writes and not client.items
