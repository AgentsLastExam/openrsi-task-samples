from copy import deepcopy
import json
from pathlib import Path
import subprocess
import threading

import pytest

from automation.runner import discussion_events as relay
from automation.runner import launch_pool


SHA = "a" * 40
START = "2026-10-26T00:00:00Z"
NOW = relay._timestamp("2026-10-26T01:00:00Z")


def config():
    return dict(enabled=True, trusted_sha=SHA, start_at=START, discussion_numbers=[34])


def source(run_id=123, attempt=1, **changes):
    return dict(dict(id=run_id, run_attempt=attempt, event="discussion",
                     status="completed", conclusion="success", head_branch="main",
                     path=".github/workflows/x-science-events.yml", head_sha=SHA,
                     created_at="2026-10-26T00:30:00Z",
                     repository={"full_name": relay.SOURCE},
                     head_repository={"full_name": relay.SOURCE}), **changes)


def target(run_id=123, attempt=1, **changes):
    return dict(dict(id=999, display_title=f"X Science event {run_id}-{attempt}",
                     event="workflow_dispatch", path=".github/workflows/x-science-intake.yml",
                     head_branch="main", repository={"full_name": relay.TARGET},
                     run_attempt=1, status="completed", conclusion="success"), **changes)


class API:
    def __init__(self, runs=None):
        self.runs = [source()] if runs is None else runs
        self.target_runs, self.sent, self.calls = [], [], []
        self.target_detail = target()
        self.jobs = [{"name": "intake", "status": "completed", "conclusion": "success"}]
        self.source_pages, self.target_pages = {}, {}
        self.fail_read = False
        self.uncertain = False
        self.total_count = None
        self.before_dispatch = None

    def __call__(self, endpoint, *, binary=False):
        self.calls.append(endpoint)
        if self.fail_read:
            raise relay.EventTransportError("failed")
        if relay.TARGET in endpoint and "/attempts/" in endpoint:
            return dict(jobs=deepcopy(self.jobs), total_count=len(self.jobs))
        if relay.TARGET in endpoint and "/actions/runs/" in endpoint:
            return deepcopy(self.target_detail)
        from urllib.parse import parse_qs, urlsplit
        page = int(parse_qs(urlsplit(endpoint).query)["page"][0])
        if relay.SOURCE in endpoint:
            rows = self.source_pages.get(page, self.runs if page == 1 else [])
        else:
            rows = self.target_pages.get(page, self.target_runs if page == 1 else [])
        return dict(workflow_runs=deepcopy(rows), total_count=self.total_count or len(rows))

    def dispatch(self, run_id, attempt):
        if self.before_dispatch:
            self.before_dispatch()
        self.sent.append((run_id, attempt))
        if self.uncertain:
            raise relay.EventTransportError("POST response was lost")


def make(tmp_path, api=None, loader=None, settings=None):
    api = api or API()
    loader = loader or (lambda call, run, attempt, sha: {"discussion_number": 34})
    return relay.DiscussionEventBridge(settings or config(), tmp_path, client=api, loader=loader), api


def test_no_config_is_disabled_without_creating_any_state(tmp_path):
    assert relay.configured_bridge(None, tmp_path, repository=relay.TARGET) is None
    assert list(tmp_path.iterdir()) == []
    path = tmp_path / "disabled.json"
    path.write_text('{"enabled": false}')
    assert relay.configured_bridge(path, tmp_path, repository=relay.TARGET) is None
    assert not (tmp_path / "discussion-events").exists()


@pytest.mark.parametrize("changes", [
    {"enabled": "true"}, {"trusted_sha": "main"}, {"trusted_sha": "A" * 40},
    {"start_at": "2026-10-26"}, {"start_at": "yesterdayZ"},
    {"discussion_numbers": []}, {"discussion_numbers": "34"},
    {"discussion_numbers": [True]}, {"discussion_numbers": [0]},
    {"discussion_numbers": [34, 34]}, {"new_field": "ignored?"},
])
def test_opt_in_requires_strict_commit_start_and_allowlist(tmp_path, changes):
    with pytest.raises(ValueError):
        make(tmp_path, settings={**config(), **changes})


def test_native_event_dispatch_is_write_ahead_and_only_passes_identifiers(tmp_path):
    seen = []
    def load(call, run, attempt, sha):
        seen.append((call, run, attempt, sha))
        return {"discussion_number": 34, "untrusted_body": "DO NOT FORWARD"}
    bridge, api = make(tmp_path, loader=load)
    def check_intent():
        assert bridge._read()["entries"]["123-1"]["status"] == "pending"
    api.before_dispatch = check_intent
    bridge.tick(now=NOW)
    assert api.sent == [(123, 1)]
    assert seen == [(api, 123, 1, SHA)]
    assert bridge._read()["entries"]["123-1"]["status"] == "pending"
    assert bridge._read()["entries"]["123-1"]["dispatch_acknowledged"] is True
    assert "DO NOT FORWARD" not in bridge.path.read_text()
    bridge.tick(now=NOW + 15)
    replacement, _ = make(tmp_path, api)
    replacement.tick(now=NOW + 30)
    assert api.sent == [(123, 1)]


@pytest.mark.parametrize("changes", [
    {"event": "workflow_dispatch"}, {"event": "pull_request"},
    {"status": "in_progress"}, {"conclusion": "failure"},
    {"path": ".github/workflows/other.yml"}, {"head_branch": "untrusted"},
    {"head_sha": "b" * 40}, {"repository": {"full_name": "attacker/X"}},
    {"head_repository": {"full_name": "attacker/X"}},
    {"created_at": "2026-10-25T23:59:59Z"}, {"created_at": "bad"},
    {"id": True}, {"run_attempt": 0}, {"head_repository": None},
])
def test_invalid_source_run_never_reaches_artifact_or_dispatch(tmp_path, changes):
    bridge, api = make(tmp_path, API([source(**changes)]),
                       loader=lambda *args: pytest.fail("untrusted run was downloaded"))
    bridge.tick(now=NOW)
    assert api.sent == []
    assert bridge._read()["entries"] == {}


def test_discussion_comment_native_event_is_accepted(tmp_path):
    bridge, api = make(tmp_path, API([source(event="discussion_comment")]))
    bridge.tick(now=NOW)
    assert api.sent == [(123, 1)]


def test_failed_write_ahead_save_cannot_dispatch(tmp_path, monkeypatch):
    bridge, api = make(tmp_path)
    monkeypatch.setattr(bridge, "_save", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    bridge.tick(now=NOW)
    assert api.sent == []


def test_corrupt_host_journal_is_isolated_and_does_not_make_requests(tmp_path, capsys):
    bridge, api = make(tmp_path)
    bridge.path.write_text("invalid")
    bridge.tick(now=NOW)
    bridge.tick(now=NOW + 15)
    assert api.calls == []
    assert capsys.readouterr().err.count("deferred") == 1


def test_allowlist_checked_before_a_dispatch(tmp_path):
    bridge, api = make(tmp_path, loader=lambda *args: {"discussion_number": 35})
    bridge.tick(now=NOW)
    assert api.sent == []
    assert bridge._read()["entries"]["123-1"] == {
        "status": "ignored", "reason": "discussion_outside_allowlist"}


def test_bad_artifact_does_not_block_normal_queue_or_retry_indefinitely(tmp_path):
    def load(*args):
        raise ValueError("malformed private artifact content")
    bridge, api = make(tmp_path, loader=load)
    bridge.tick(now=NOW)
    bridge.tick(now=NOW + 15)
    assert api.sent == []
    assert bridge._read()["entries"]["123-1"]["reason"] == "source_event_provenance_invalid"


def test_uncertain_post_is_reconciled_after_restart_without_second_post(tmp_path):
    bridge, api = make(tmp_path)
    api.uncertain = True
    bridge.tick(now=NOW)
    assert bridge._read()["entries"]["123-1"]["status"] == "pending"
    api.target_runs = [target()]
    restarted, _ = make(tmp_path, api)
    restarted.tick(now=NOW + 60)
    assert api.sent == [(123, 1)]
    assert restarted._read()["entries"]["123-1"]["target_run_id"] == 999


def test_uncertain_post_is_never_blindly_retried_when_run_is_not_visible(tmp_path):
    bridge, api = make(tmp_path)
    api.uncertain = True
    bridge.tick(now=NOW)
    for delta in (15, 30, 60, 75, 120, 600, 86401):
        bridge.tick(now=NOW + delta)
    assert api.sent == [(123, 1)]
    assert bridge._read()["entries"]["123-1"]["status"] == "operator_attention"


@pytest.mark.parametrize("changes", [
    {"display_title": "X Science event 124-1"}, {"event": "push"},
    {"path": ".github/workflows/other.yml"}, {"head_branch": "feature"},
    {"repository": {"full_name": "attacker/Skills"}},
])
def test_reconciliation_requires_exact_target_run_identity(tmp_path, changes):
    bridge, api = make(tmp_path)
    api.uncertain = True
    bridge.tick(now=NOW)
    api.target_runs = [target(**changes)]
    bridge.tick(now=NOW + 60)
    assert bridge._read()["entries"]["123-1"]["status"] == "pending"
    assert api.sent == [(123, 1)]


def test_target_reconciliation_paginates_without_reposting(tmp_path):
    bridge, api = make(tmp_path)
    api.uncertain = True
    bridge.tick(now=NOW)
    api.target_pages = {1: [target(display_title=f"other {i}") for i in range(100)],
                        2: [target()]}
    bridge.tick(now=NOW + 60)
    assert bridge._read()["entries"]["123-1"]["reconcile_page"] == 2
    bridge.tick(now=NOW + 120)
    bridge.tick(now=NOW + 135)
    assert bridge._read()["entries"]["123-1"]["status"] == "observed"
    assert api.sent == [(123, 1)]


def test_source_discovery_paginates_and_only_processes_one_event_per_tick(tmp_path):
    bridge, api = make(tmp_path)
    api.source_pages = {1: [source(i + 1, event="push") for i in range(100)],
                        2: [source(124), source(123)]}
    bridge.tick(now=NOW)
    assert bridge._read()["page"] == 2
    bridge.tick(now=NOW + 15)
    assert api.sent == [(123, 1)]
    bridge.tick(now=NOW + 30)
    assert api.sent == [(123, 1), (124, 1)]
    bridge.tick(now=NOW + 45)
    assert bridge._read()["page"] == 1


def test_unfiltered_queue_continues_beyond_1000_historical_runs(tmp_path):
    bridge, api = make(tmp_path)
    api.total_count = 10000
    bridge.tick(now=NOW)
    assert api.sent == [(123, 1)]
    assert "status=" not in api.calls[0] and "created=" not in api.calls[0]


def test_transport_failure_backoff_survives_restart_and_never_leaks_details(tmp_path, capsys):
    bridge, api = make(tmp_path)
    api.fail_read = True
    bridge.tick(now=NOW)
    restarted, _ = make(tmp_path, api)
    restarted.tick(now=NOW + 15)
    assert len(api.calls) == 1
    restarted.tick(now=NOW + 60)
    assert len(api.calls) == 2
    assert restarted._read()["next_request_at"] == NOW + 180
    assert "failed" not in capsys.readouterr().err


def test_unexpected_adapter_exception_is_isolated_from_general_worker(tmp_path, capsys):
    def unexpected(*args):
        raise RuntimeError("PRIVATE API PAYLOAD")
    bridge, api = make(tmp_path, loader=unexpected)
    bridge.tick(now=NOW)
    assert "PRIVATE API PAYLOAD" not in capsys.readouterr().err
    assert api.sent == []


def test_invalid_optional_host_config_does_not_prevent_pool_start(tmp_path, capsys):
    path = tmp_path / "config.json"
    path.write_text('{"enabled":true}')
    assert relay.configured_bridge(path, tmp_path, repository=relay.TARGET) is None
    assert "disabled" in capsys.readouterr().err
    path.write_text(json.dumps(config()))
    assert relay.configured_bridge(path, tmp_path, repository="attacker/Skills") is None


def test_gh_transport_reuses_host_login_and_stdin_json(monkeypatch):
    calls = []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, b"", b"")
    monkeypatch.setattr(relay.subprocess, "run", run)
    relay.GitHubEvents().dispatch(123, 2)
    command, kwargs = calls[0]
    assert command == ["gh", "api", f"repos/{relay.TARGET}/actions/workflows/x-science-intake.yml/dispatches",
                       "--method", "POST", "--input", "-"]
    assert json.loads(kwargs["input"]) == {"ref": "main", "inputs": {
        "check_only": "false", "source_run_id": "123", "source_run_attempt": "2"}}
    assert "env" not in kwargs


@pytest.mark.parametrize("returncode,stdout", [(1, b"PRIVATE ERROR"), (0, b"not json"),
                                               (0, b"[]"), (0, b"x" * (relay._MAX_RESPONSE + 1))])
def test_gh_transport_errors_do_not_expose_response_bodies(monkeypatch, returncode, stdout):
    monkeypatch.setattr(relay.subprocess, "run", lambda *a, **k:
                        subprocess.CompletedProcess(a, returncode, stdout, b"SECRET"))
    with pytest.raises(relay.EventTransportError) as raised:
        relay.GitHubEvents()("repos/test/actions/runs")
    assert "PRIVATE" not in str(raised.value)
    assert "SECRET" not in str(raised.value)


def test_pool_cli_defaults_to_no_bridge_and_can_take_explicit_config():
    required = ["--repository", relay.TARGET, "--auth-file", "/tmp/auth", "--archive-root", "/tmp/runs"]
    assert launch_pool._parser().parse_args(required).discussion_events_config is None
    parsed = launch_pool._parser().parse_args(required + ["--discussion-events-config", "/tmp/events.json"])
    assert parsed.discussion_events_config == Path("/tmp/events.json")


def finish(bridge, now=NOW):
    for delta in range(60, 360, 15):
        bridge.tick(now=now + delta)
        if bridge._read()["entries"]["123-1"]["status"] in {"completed", "operator_attention"}:
            break
    return bridge._read()["entries"]["123-1"]


def test_204_only_completes_after_real_target_run_and_intake_job_succeed(tmp_path):
    bridge, api = make(tmp_path)
    api.target_runs = [target()]
    bridge.tick(now=NOW)
    assert bridge._read()["entries"]["123-1"]["status"] == "pending"
    entry = finish(bridge)
    assert entry["status"] == "completed"
    assert entry["target_run_id"] == 999
    assert entry["target_run_attempt"] == 1
    assert api.sent == [(123, 1)]
    assert any("/attempts/1/jobs?" in call for call in api.calls)


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", "timed_out", "action_required", "neutral"])
def test_failed_or_skipped_target_is_visible_and_never_reposted(tmp_path, capsys, conclusion):
    bridge, api = make(tmp_path)
    api.target_runs = [target()]
    api.target_detail["conclusion"] = conclusion
    bridge.tick(now=NOW)
    entry = finish(bridge)
    assert entry["status"] == "operator_attention"
    assert entry["reason"] == "target_run_did_not_succeed"
    assert "needs operator attention" in capsys.readouterr().err
    assert api.sent == [(123, 1)]


@pytest.mark.parametrize("jobs", [[], [{"name": "other", "status": "completed", "conclusion": "success"}],
    [{"name": "intake", "status": "completed", "conclusion": "skipped"}],
    [{"name": "intake", "status": "completed", "conclusion": "failure"}]])
def test_successful_run_with_disabled_or_failed_intake_is_not_completed(tmp_path, jobs):
    bridge, api = make(tmp_path)
    api.target_runs = [target()]
    api.jobs = jobs
    bridge.tick(now=NOW)
    entry = finish(bridge)
    assert entry["status"] == "operator_attention"
    assert entry["reason"] == "target_intake_did_not_succeed"


def test_running_target_is_polled_at_most_once_per_minute(tmp_path):
    bridge, api = make(tmp_path)
    api.target_runs = [target()]
    api.target_detail.update(status="in_progress", conclusion=None)
    bridge.tick(now=NOW)
    finish(bridge)
    entry = bridge._read()["entries"]["123-1"]
    assert entry["status"] == "observed"
    assert len([call for call in api.calls if call.endswith("/actions/runs/999")]) <= 4
    assert api.sent == [(123, 1)]


def test_many_pending_targets_and_new_event_do_not_starve(tmp_path):
    bridge, api = make(tmp_path, API([source(200)]))
    state = bridge._read()
    for run_id in range(1, 7):
        state["entries"][f"{run_id}-1"] = dict(status="pending", source_run_id=run_id,
            source_run_attempt=1, requested_at=NOW - 10, next_check_at=NOW)
    bridge._save(state)
    for step in range(12):
        bridge.tick(now=NOW + 15 * step)
    state = bridge._read()
    assert all(state["entries"][f"{run_id}-1"]["next_check_at"] > NOW for run_id in range(1, 7))
    assert api.sent == [(200, 1)]


def test_background_bridge_does_not_block_allocation_or_overlap_writers():
    class SlowBridge:
        stop_event = threading.Event()
        started = threading.Event()
        finished = threading.Event()
        calls = 0
        def tick(self, *, now):
            self.calls += 1
            self.started.set()
            assert self.stop_event.wait(timeout=2)
            self.finished.set()
    bridge = SlowBridge()
    worker = relay.BackgroundDiscussionEvents(bridge)
    worker.tick(now=NOW)
    assert bridge.started.wait(timeout=1)
    # Main thread remains free to allocate General work while I/O is pending.
    allocations = []
    for i in range(10):
        allocations.append(i)
        worker.tick(now=NOW + i)
    assert allocations == list(range(10))
    assert bridge.calls == 1
    worker.close()
    assert bridge.finished.is_set()
    worker.tick(now=NOW + 100)
    assert bridge.calls == 1


def test_transport_stop_prevents_a_new_post(monkeypatch):
    event = threading.Event()
    event.set()
    monkeypatch.setattr(relay.subprocess, "run", lambda *a, **k: pytest.fail("request started after shutdown"))
    with pytest.raises(relay.EventTransportError, match="shutdown"):
        relay.GitHubEvents(event).dispatch(123, 1)


def test_binary_artifact_read_handles_gh_terminal_guard_without_replaying_posts(monkeypatch):
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        if "--allow-escape-sequences" in command:
            return subprocess.CompletedProcess(command, 0, b"ZIP BYTES", b"")
        return subprocess.CompletedProcess(command, 1, b"", b"response contains terminal escape sequences")
    monkeypatch.setattr(relay.subprocess, "run", run)
    api = relay.GitHubEvents()
    assert api("repos/X/actions/artifacts/1/zip", binary=True) == b"ZIP BYTES"
    assert len(calls) == 2
    calls.clear()
    with pytest.raises(relay.EventTransportError):
        api.dispatch(123, 1)
    assert len(calls) == 1


def test_all_scope_and_workflow_blob_dispatch_new_discussion_with_real_verifier(tmp_path):
    from automation.tests.test_science_events import BlobSource, BLOB, archive, envelope
    from automation.discussion_task.science_events import load_source_event
    evidence = BlobSource()
    evidence.run.update(id=123, run_attempt=2, created_at='2026-10-26T00:30:00Z', head_sha='b' * 40)
    evidence.item['workflow_run']['head_sha'] = 'b' * 40
    payload = envelope(); payload['discussion_number'] = 123456
    evidence.raw = archive(payload); evidence.digest()
    api = API([source(attempt=2, head_sha='b' * 40)])
    def load(client, run, attempt, sha, **kwargs):
        event = load_source_event(evidence, run, attempt, sha, **kwargs)
        return event
    settings = dict(enabled=True, trusted_workflow_blob=BLOB, start_at=START, discussion_numbers='*')
    bridge, api = make(tmp_path, api, loader=load, settings=settings)
    bridge.tick(now=NOW)
    assert api.sent == [(123, 2)]
    restarted, _ = make(tmp_path, api, loader=load, settings=settings)
    restarted.tick(now=NOW + 15)
    assert api.sent == [(123, 2)]


def test_old_event_pages_stop_scanning_without_replaying_history(tmp_path):
    api = API([source(i, created_at='2026-10-25T00:00:00Z') for i in range(1, 101)])
    bridge, _ = make(tmp_path, api)
    bridge.tick(now=NOW)
    assert bridge._read()['page'] == 1
    assert not api.sent


def test_paginated_queue_reaches_events_after_first_thousand(tmp_path):
    api = API([]); api.total_count = 2000
    for page in range(1, 12):
        api.source_pages[page] = [source(page * 100 + i, status='in_progress') for i in range(100)]
    api.source_pages[12] = [source(9999)]
    bridge, _ = make(tmp_path, api)
    for i in range(12): bridge.tick(now=NOW + 15 * i)
    assert api.sent == [(9999, 1)]
