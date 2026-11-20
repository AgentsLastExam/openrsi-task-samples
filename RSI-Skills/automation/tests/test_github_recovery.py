from dataclasses import replace
import json
import subprocess

import pytest

from automation.runner.github_recovery import (
    Failure, RecoveryController, Run, Store, classify_failure,
)


def run(**changes):
    value = Run("OpenRSI-Foundation/RSI-Skills", 71, 1, "discussion-task-worker.yml",
                "completed", "failure", 100, 200, 66)
    return replace(value, **changes)


class GitHub:
    def __init__(self, value=None):
        self.current = value or run()
        self.visible = [self.current]
        self.evidence = Failure("github.token", 120, 200)
        self.reruns = []
        self.notices = []
        self.uncertain = False
        self.observed_notices = set()
        self.is_superseded = False
        self.notice_outcome = "success"

    def discover(self, enabled_at):
        return self.visible

    def get_run(self, repository, run_id):
        assert (repository, run_id) == (self.current.repository, self.current.id)
        return self.current

    def failure(self, value):
        return self.evidence

    def superseded(self, value):
        return self.is_superseded

    def rerun_failed(self, value):
        self.reruns.append((value.id, value.attempt))
        if self.uncertain:
            raise TimeoutError("response lost")

    def notice_seen(self, episode, status):
        return (episode.id, status) in self.observed_notices

    def notice_state(self, episode, status):
        if (episode.id, status) in self.observed_notices:
            return self.notice_outcome
        return "missing"

    def dispatch_notice(self, episode, status):
        self.notices.append((episode.id, status))
        self.observed_notices.add((episode.id, status))


def controller(tmp_path, github=None):
    github = github or GitHub()
    store = Store(tmp_path / "recovery", enabled_at=100)
    return RecoveryController(store, github), store, github


def test_transient_failure_waits_without_reserving_a_runner(tmp_path):
    control, store, github = controller(tmp_path)
    control.tick(now=200)
    episode = store.episodes()[0]
    assert (episode.first_failure_at, episode.deadline, episode.next_attempt_at) == (120, 86520, 800)
    control.tick(now=799)
    assert github.reruns == []
    control.tick(now=800)
    assert github.reruns == [(71, 1)]
    control.tick(now=801)
    assert github.reruns == [(71, 1)]
    assert github.notices == [(episode.id, "retrying")]


def test_long_backoff_and_fixed_deadline_survive_restart(tmp_path):
    control, store, github = controller(tmp_path)
    control.tick(now=200)
    control.tick(now=800)
    for attempt, failed_at, due in [(2, 900, 2100), (3, 2200, 5800), (4, 5900, 13100), (5, 13200, 20400)]:
        github.current = run(attempt=attempt, updated_at=failed_at)
        github.evidence = Failure("github.token", failed_at - 20, failed_at)
        control = RecoveryController(Store(tmp_path / "recovery", enabled_at=failed_at), github)
        control.tick(now=failed_at)
        episode = store.episodes()[0]
        assert episode.deadline == 86520
        assert episode.next_attempt_at == due
        control.tick(now=due)
    control.tick(now=86520)
    assert store.episodes()[0].state == "exhausted"
    assert github.notices[-1][1] == "exhausted"
    assert len(github.reruns) == 5


@pytest.mark.parametrize("changes,evidence", [
    ({"conclusion": "cancelled"}, Failure("github.token", 120, 200)),
    ({}, None),
    ({"created_at": 99}, Failure("github.token", 120, 200)),
])
def test_does_not_adopt_cancelled_permanent_or_historical_failures(tmp_path, changes, evidence):
    github = GitHub(run(**changes))
    github.evidence = evidence
    control, store, _ = controller(tmp_path, github)
    control.tick(now=200)
    control.tick(now=1000)
    assert github.reruns == []
    assert store.episodes() == []


def test_old_active_work_can_be_observed_then_recovered(tmp_path):
    github = GitHub(run(created_at=10, status="in_progress", conclusion=None))
    control, store, _ = controller(tmp_path, github)
    control.tick(now=100)
    github.current = replace(github.current, status="completed", conclusion="failure")
    github.visible = []
    control.tick(now=200)
    assert len(store.episodes()) == 1


def test_permanent_next_attempt_stops_old_transient_episode(tmp_path):
    control, store, github = controller(tmp_path)
    control.tick(now=200)
    control.tick(now=800)
    github.current = run(attempt=2, updated_at=850)
    github.evidence = None
    control.tick(now=850)
    control.tick(now=8000)
    assert github.reruns == [(71, 1)]
    assert store.episodes()[0].state == "stopped"


@pytest.mark.parametrize("conclusion,evidence", [
    ("success", Failure("github.token", 120, 200)),
    ("cancelled", Failure("github.token", 120, 200)),
    ("failure", None),
])
def test_new_manual_attempt_after_handled_run_can_recover(tmp_path, conclusion, evidence):
    github = GitHub(run(conclusion=conclusion))
    github.evidence = evidence
    control, store, _ = controller(tmp_path, github)
    control.tick(now=200)
    control.tick(now=250)
    assert github.reruns == []
    assert not store.episodes()
    github.current = run(attempt=2, updated_at=300)
    github.visible = [github.current]
    github.evidence = Failure("github.token", 280, 300)
    control.tick(now=300)
    assert store.episodes()[0].latest_attempt == 2
    control.tick(now=900)
    assert github.reruns == [(71, 2)]


@pytest.mark.parametrize("state", ["succeeded", "stopped", "superseded", "exhausted"])
def test_terminal_episode_only_adopts_new_attempt_without_renewing_deadline(tmp_path, state):
    control, store, github = controller(tmp_path)
    control.tick(now=200)
    data = store.load()
    data["episodes"][github.current.key]["state"] = state
    store.save(data)
    control = RecoveryController(store, github)
    control.tick(now=300)
    assert store.episodes()[0].state == state
    assert not github.reruns
    github.current = run(attempt=2, updated_at=400)
    github.visible = [github.current]
    github.evidence = Failure("github.token", 380, 400)
    control.tick(now=400)
    episode = store.episodes()[0]
    assert episode.latest_attempt == 2
    assert (episode.first_failure_at, episode.deadline) == (120, 86520)
    control.tick(now=1600)
    assert github.reruns == [(71, 2)]


def test_manual_attempt_after_exhaustion_does_not_extend_recovery_window(tmp_path):
    control, store, github = controller(tmp_path)
    control.tick(now=200)
    control.tick(now=86520)
    github.current = run(attempt=2, updated_at=87000)
    github.visible = [github.current]
    github.evidence = Failure("github.token", 86900, 87000)
    control.tick(now=87000)
    assert store.episodes()[0].latest_attempt == 2
    assert store.episodes()[0].deadline == 86520
    assert store.episodes()[0].state == "exhausted"
    assert not github.reruns


def test_ambiguous_rerun_response_reconciles_attempt_without_duplicate(tmp_path):
    control, store, github = controller(tmp_path)
    control.tick(now=200)
    github.uncertain = True
    control.tick(now=800)
    control = RecoveryController(Store(tmp_path / "recovery", enabled_at=850), github)
    control.tick(now=850)
    assert github.reruns == [(71, 1)]
    github.current = run(attempt=2, status="in_progress", conclusion=None, updated_at=860)
    control.tick(now=860)
    assert store.episodes()[0].request_attempt is None
    control.tick(now=900)
    assert github.reruns == [(71, 1)]


def test_superseded_work_and_success_do_not_rerun(tmp_path):
    control, store, github = controller(tmp_path)
    control.tick(now=200)
    github.is_superseded = True
    control.tick(now=800)
    assert github.reruns == []
    assert store.episodes()[0].state == "superseded"


def test_retry_after_is_lower_bound_not_new_deadline(tmp_path):
    github = GitHub()
    github.evidence = Failure("github.token", 120, 200, retry_after=3600)
    control, store, _ = controller(tmp_path, github)
    control.tick(now=200)
    assert store.episodes()[0].next_attempt_at == 3800
    assert store.episodes()[0].deadline == 86520


@pytest.mark.parametrize("name,log,want", [
    ("Create Public read token", "Failed to create token: Server Error\nstatus: 500", True),
    ("Checkout private Skills", "fatal: unable to access https://github.com/example/repo: Could not resolve host: github.com", True),
    ("Create Public read token", "Resource not accessible by integration (HTTP 403)", False),
    ("Checkout private Skills", "Repository not found (HTTP 404)", False),
    ("Run assumption review", "Server Error status: 500 RSI_GITHUB_RETRYABLE {}", False),
    ("Run initial generation", "Connection timed out", False),
    ("Validate generated edit", "AssertionError", False),
])
def test_only_github_transport_failures_are_classified(name, log, want):
    value = classify_failure(name, log, failed_at=200)
    assert (value is not None) is want


def test_marker_carries_original_failure_clock():
    marker = 'RSI_GITHUB_RETRYABLE {"schema":1,"status":429,"operation":"github.state.push","first_failure_at":123,"retry_after":900}'
    value = classify_failure("Reconcile and push private State", marker, failed_at=200)
    assert value == Failure("github.state.push", 123, 200, retry_after=900)


@pytest.mark.parametrize("step,log,operation", [
    ("Set up job", "The job was not acquired by Runner of type hosted even after multiple attempts", "github.runner-unavailable"),
    ("Prepare pinned RSI-Harness compiler environment", "Failed to download package from files.pythonhosted.org: broken pipe", "dependencies.download"),
    ("Prepare pinned RSI-Harness compiler environment", "connection reset by peer", "dependencies.download"),
    ("Prepare pinned RSI-Harness compiler environment", "No matching distribution found", None),
    ("Run initial generation", "broken pipe", None),
])
def test_recovery_classifies_setup_and_dependency_transport_only(step, log, operation):
    failure = classify_failure(step, log, failed_at=200)
    assert (failure.operation if failure else None) == operation


def test_explicit_hosted_allocation_failure_can_recover_cancelled_run(tmp_path):
    github = GitHub(run(conclusion="cancelled"))
    github.evidence = Failure("github.runner-unavailable", 200, 200)
    control, store, _ = controller(tmp_path, github)
    control.tick(now=200)
    assert store.episodes()[0].operation == "github.runner-unavailable"
    control.tick(now=800)
    assert github.reruns == [(71, 1)]


@pytest.mark.parametrize("started,annotation,want", [
    (False, "The job was not acquired by Runner of type hosted even after multiple attempts", True),
    (False, "Cancelled by user", False),
    (False, "GitHub request returned error: 503", False),
    (True, "The job was not acquired by Runner of type hosted even after multiple attempts", False),
])
def test_cancelled_job_requires_allocation_annotation_and_no_started_steps(monkeypatch, started, annotation, want):
    from automation.runner.github_recovery import GitHubAdapter

    def invoke(argv, **kwargs):
        endpoint = argv[-1]
        if endpoint.endswith("jobs?per_page=100"):
            value = {"jobs": [{"id": 1, "name": "agent", "conclusion": "success", "steps": []},
                              {"id": 2, "conclusion": "cancelled", "steps": [{"name": "checkout", "conclusion": "success"}] if started else [],
                               "check_run_url": "https://api.github.com/repos/OpenRSI-Foundation/RSI-Skills/check-runs/777"}]}
        elif endpoint.endswith("jobs/2/logs"):
            return subprocess.CompletedProcess(argv, 0, "", "")
        else:
            assert endpoint.endswith("check-runs/777/annotations?per_page=100")
            value = [{"message": annotation}]
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr(subprocess, "run", invoke)
    evidence = GitHubAdapter().failure(run())
    assert (evidence is not None) is want
    if want:
        assert evidence.operation == "github.runner-unavailable"


def test_timeout_before_acceptance_retries_after_observation_and_backoff(tmp_path):
    control, store, github = controller(tmp_path)
    control.tick(now=200)
    github.uncertain = True
    control.tick(now=800)
    control.tick(now=850)
    control.tick(now=920)
    assert github.reruns == [(71, 1)]
    github.uncertain = False
    control.tick(now=1400)
    assert github.reruns == [(71, 1), (71, 1)]
    assert store.episodes()[0].deadline == 86520


def test_notice_lost_response_is_observed_before_resubmit(tmp_path):
    control, store, github = controller(tmp_path)
    def unavailable(episode, status):
        github.notices.append((episode.id, status))
        raise TimeoutError()
    github.dispatch_notice = unavailable
    control.tick(now=200)
    episode = store.episodes()[0]
    github.observed_notices.add((episode.id, "retrying"))
    control.tick(now=400)
    assert len(github.notices) == 1
    assert store.episodes()[0].notices["retrying"] == "sent"


def test_notice_never_accepted_eventually_resubmits(tmp_path):
    control, store, github = controller(tmp_path)
    def unavailable(episode, status):
        raise TimeoutError()
    original = github.dispatch_notice
    github.dispatch_notice = unavailable
    control.tick(now=200)
    github.dispatch_notice = original
    control.tick(now=799)
    control.tick(now=801)
    control.tick(now=802)
    assert len(github.notices) == 1


def test_rubric_model_failure_is_not_github_failure():
    assert classify_failure("Run rubric review", "RSI_GITHUB_RETRYABLE {\"schema\":1,\"first_failure_at\":100,\"operation\":\"github.token\",\"status\":500}", failed_at=200) is None


def test_rubric_trusted_evidence_marker_can_recover():
    marker='RSI_GITHUB_RETRYABLE {"schema":1,"first_failure_at":100,"operation":"rubric.github_evidence","status":503}'
    assert classify_failure("Run rubric review",marker,failed_at=200) == Failure("rubric.github_evidence",100,200)


@pytest.mark.parametrize("status,conclusion",[("completed","success"),("in_progress",None)])
def test_deadline_observes_success_or_running_attempt_before_exhaustion(tmp_path,status,conclusion):
    control,store,github=controller(tmp_path)
    control.tick(now=200)
    control.tick(now=800)
    github.current=run(attempt=2,status=status,conclusion=conclusion,updated_at=86000)
    control.tick(now=87000)
    assert store.episodes()[0].state != "exhausted"
    assert all(status != "exhausted" for _,status in github.notices)


def payload(**changes):
    value = {"id":71,"run_attempt":1,"path":".github/workflows/discussion-task-worker.yml",
             "status":"completed","conclusion":"failure","created_at":"1970-01-01T00:01:40Z",
             "updated_at":"1970-01-01T00:03:20Z","display_title":"Discussion #66 task:C_12"}
    value.update(changes)
    return value


def test_adapter_reruns_only_failed_jobs_and_notice_contract(monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter
    calls = []
    def invoke(argv, **kwargs):
        assert 0 < kwargs["timeout"] <= 5
        calls.append((argv, kwargs.get("input")))
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(subprocess, "run", invoke)
    github = GitHubAdapter()
    github.rerun_failed(run())
    assert calls[0][0][-1] == "repos/OpenRSI-Foundation/RSI-Skills/actions/runs/71/rerun-failed-jobs"
    from automation.runner.github_recovery import Episode
    episode = Episode("ab12",run().repository,71,run().workflow,66,"github.token",120,86520,1,1,800)
    github.dispatch_notice(episode,"retrying")
    assert json.loads(calls[1][1]) == {"ref":"main","inputs":{
        "source_repository":"OpenRSI-Foundation/RSI-Skills","source_run_id":"71",
        "discussion_number":"66","episode_id":"ab12","status":"retrying"}}
    assert "discussion-recovery-notice.yml/dispatches" in " ".join(calls[1][0])


def test_adapter_superseded_detects_newer_feedback_and_reset(monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter
    def invoke(argv, **kwargs):
        newer = payload(id=72,created_at="1970-01-01T00:04:00Z",display_title="Discussion #66 reset:C_13",path=".github/workflows/discussion-task-reset.yml")
        return subprocess.CompletedProcess(argv,0,json.dumps({"workflow_runs":[newer]}),"")
    monkeypatch.setattr(subprocess,"run",invoke)
    assert GitHubAdapter().superseded(run())


def test_adapter_failed_publisher_keeps_successful_agent_out_of_failure_analysis(monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter
    def invoke(argv, **kwargs):
        endpoint = argv[-1]
        if endpoint.endswith("jobs?per_page=100"):
            value = {"jobs":[{"id":1,"name":"agent","conclusion":"success","steps":[]},
                             {"id":2,"name":"publisher","conclusion":"failure","completed_at":"1970-01-01T00:03:20Z",
                              "steps":[{"name":"Create target repository token","conclusion":"failure","started_at":"1970-01-01T00:03:00Z","completed_at":"1970-01-01T00:03:20Z"}]}]}
            return subprocess.CompletedProcess(argv,0,json.dumps(value),"")
        assert endpoint.endswith("jobs/2/logs")
        return subprocess.CompletedProcess(argv,0,"1970-01-01T00:03:19Z Failed to create token: Server Error\n1970-01-01T00:03:19Z status: 500\n","")
    monkeypatch.setattr(subprocess,"run",invoke)
    evidence = GitHubAdapter().failure(run())
    assert evidence is not None


def test_adapter_uses_check_run_url_for_setup_annotations(monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter
    def invoke(argv,**kwargs):
        endpoint=argv[-1]
        if endpoint.endswith("jobs?per_page=100"):
            value={"jobs":[{"id":2,"conclusion":"failure","steps":[],"started_at":"1970-01-01T00:03:00Z","completed_at":"1970-01-01T00:03:20Z","check_run_url":"https://api.github.com/repos/OpenRSI-Foundation/RSI-Skills/check-runs/777"}]}
        elif endpoint.endswith("jobs/2/logs"):
            return subprocess.CompletedProcess(argv,0,"","")
        else:
            assert endpoint=="repos/OpenRSI-Foundation/RSI-Skills/check-runs/777/annotations?per_page=100"
            value=[{"message":"GitHub request returned error: 503"}]
        return subprocess.CompletedProcess(argv,0,json.dumps(value),"")
    monkeypatch.setattr(subprocess,"run",invoke)
    assert GitHubAdapter().failure(run()) is not None


@pytest.mark.parametrize('status,permanent', [(404, None), (403, True), (503, False)])
def test_missing_setup_logs_allow_annotations_without_poisoning_host_gate(monkeypatch, status, permanent):
    from automation.runner.github_recovery import GitHubAdapter, HostRequestGate, RequestFailure
    gate = HostRequestGate(clock=lambda: 100)
    calls = []

    def invoke(argv, **kwargs):
        endpoint = argv[-1]
        calls.append(endpoint)
        if endpoint.endswith('jobs?per_page=100'):
            value = {'jobs': [{'id': 2, 'conclusion': 'failure', 'steps': [],
                              'started_at': '1970-01-01T00:03:00Z',
                              'completed_at': '1970-01-01T00:03:20Z',
                              'check_run_url': 'https://api.github.com/repos/OpenRSI-Foundation/RSI-Skills/check-runs/777'}]}
            return subprocess.CompletedProcess(argv, 0, json.dumps(value), '')
        if endpoint.endswith('jobs/2/logs'):
            return subprocess.CompletedProcess(argv, 1, f'HTTP/2.0 {status} Error\r\n\r\n', f'gh: Error (HTTP {status})')
        assert endpoint == 'repos/OpenRSI-Foundation/RSI-Skills/check-runs/777/annotations?per_page=100'
        return subprocess.CompletedProcess(argv, 0, '[{"message":"GitHub request returned error: 503"}]', '')

    monkeypatch.setattr(subprocess, 'run', invoke)
    adapter = GitHubAdapter(gate)
    if status == 404:
        assert adapter.failure(run()).operation == 'github.set-up-job'
        assert len(calls) == 3
        assert gate._get() == {}
    else:
        with pytest.raises(RequestFailure) as caught:
            adapter.failure(run())
        assert caught.value.status == status and caught.value.permanent is permanent
        assert len(calls) == 2
        assert gate._get()['next_request_at'] == (700 if permanent else 101)


@pytest.mark.parametrize('status,headers,permanent,due', [
    (429, 'Retry-After: 3600\r\n', False, 3700),
    (403, 'X-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: 3700\r\n', False, 3700),
    (403, '', True, 700),
])
def test_log_download_headers_control_host_gate(monkeypatch, status, headers, permanent, due):
    from automation.runner.github_recovery import GitHubAdapter, HostRequestGate, RequestFailure
    now = [100]
    gate = HostRequestGate(clock=lambda: now[0])
    calls = []

    def invoke(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, f'HTTP/2.0 {status} Error\r\n{headers}\r\n', f'gh: Error (HTTP {status})')

    monkeypatch.setattr(subprocess, 'run', invoke)
    adapter = GitHubAdapter(gate)
    with pytest.raises(RequestFailure) as caught:
        adapter._request('repos/OpenRSI-Foundation/RSI-Skills/actions/jobs/2/logs', text=True)
    assert '--include' in calls[0]
    assert caught.value.permanent is permanent
    assert gate._get()['next_request_at'] == due
    now[0] = due - 1
    with pytest.raises(RequestFailure):
        adapter._request('repos/OpenRSI-Foundation/RSI-Skills/actions/jobs/2/logs', text=True)
    assert len(calls) == 1


def test_text_log_headers_are_removed_without_changing_body(monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter
    body = '2026-09-13T00:00:00Z log\r\nHTTP/1.1 503 fixture, not transport headers\n\nlast line\n'
    monkeypatch.setattr(subprocess, 'run', lambda argv, **kwargs: subprocess.CompletedProcess(
        argv, 0, 'HTTP/2.0 200 OK\r\nContent-Type: text/plain\r\n\r\n' + body, ''))
    assert GitHubAdapter()._request('repos/OpenRSI-Foundation/RSI-Skills/actions/jobs/2/logs', text=True) == body


def test_private_child_does_not_supersede_public_source_notice(monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter
    def invoke(argv,**kwargs):
        rows=[payload(id=72,created_at="1970-01-01T00:04:00Z")]
        return subprocess.CompletedProcess(argv,0,json.dumps({"workflow_runs":rows}),"")
    monkeypatch.setattr(subprocess,"run",invoke)
    public=run(repository="OpenRSI-Foundation/OpenRSI-Index",workflow="discussion-task-dispatch.yml")
    assert not GitHubAdapter().superseded(public)


def test_supersession_scan_makes_progress_past_100_rows(monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter
    calls=[]
    def invoke(argv,**kwargs):
        endpoint=argv[-1]
        calls.append(endpoint)
        if "&page=1" in endpoint and "discussion-task-worker.yml" in endpoint:
            rows=[payload(id=i+100,display_title="Discussion #99 task:X",created_at="1970-01-01T00:04:00Z") for i in range(100)]
        else:
            rows=[]
        return subprocess.CompletedProcess(argv,0,json.dumps({"workflow_runs":rows}),"")
    monkeypatch.setattr(subprocess,"run",invoke)
    github=GitHubAdapter()
    with pytest.raises(RuntimeError,match="incomplete"):
        github.superseded(run())
    assert not github.superseded(run())
    assert any("page=2" in endpoint for endpoint in calls)


def test_adapter_discovery_advances_pages_with_a_bounded_request(monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter
    calls = []
    def invoke(argv, **kwargs):
        calls.append(argv)
        values = [payload(id=i,path=".github/workflows/discussion-review.yml") for i in range(100)]
        return subprocess.CompletedProcess(argv,0,json.dumps({"workflow_runs":values}),"")
    monkeypatch.setattr(subprocess,"run",invoke)
    github = GitHubAdapter()
    github.discover(100)
    github.discover(100)
    assert len(calls) == 2
    assert "page=2" in calls[1][-1]
    assert all("--paginate" not in item for item in calls)


def test_notice_failed_after_dispatch_is_resubmitted_but_active_notice_is_not(tmp_path):
    control, store, github = controller(tmp_path)
    github.notice_outcome = "in_progress"
    control.tick(now=200)
    control.tick(now=500)
    control.tick(now=790)
    assert store.episodes()[0].notices["retrying"] != "sent"
    github.notice_outcome = "failure"
    control.tick(now=800)
    control.tick(now=801)
    assert len(github.notices) == 2


def test_adapter_request_budget_prevents_unbounded_tick(monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter
    calls=[]
    def invoke(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv,0,"{}","")
    monkeypatch.setattr(subprocess,"run",invoke)
    github=GitHubAdapter()
    for _ in range(10):
        github._request("repos/OpenRSI-Foundation/RSI-Skills/actions/runs/71")
    with pytest.raises(RuntimeError,match="budget"):
        github._request("repos/OpenRSI-Foundation/RSI-Skills/actions/runs/71")
    assert len(calls)==10


def test_launch_failure_defers_original_job_with_fixed_deadline(tmp_path):
    from automation.runner.github_recovery import LaunchRecovery
    from automation.runner.job_queue import WorkerJob
    job=WorkerJob(9,71,1,"queued","1970-01-01T00:01:40Z")
    store=Store(tmp_path / "recovery",enabled_at=100)
    launches=LaunchRecovery(store)
    for failure_time,due in [(200,201),(202,207),(208,218),(219,249),(250,310),(311,911),(912,2112)]:
        launches.record(job,{"schema":1,"kind":"transient","first_failure_at":failure_time,"retry_after":0},now=failure_time)
        assert launches.deferred(job,now=due-0.1)
        assert not launches.deferred(job,now=due)
    restarted=LaunchRecovery(Store(tmp_path / "recovery",enabled_at=5000))
    assert restarted.deferred(job,now=86600)
    assert store.load()["launches"]["9:71:1"]["deadline"]==86600


def test_permanent_registration_failure_is_not_retried(tmp_path):
    from automation.runner.github_recovery import LaunchRecovery
    from automation.runner.job_queue import WorkerJob
    job=WorkerJob(9,71,1,"queued","1970-01-01T00:01:40Z")
    launches=LaunchRecovery(Store(tmp_path / "recovery",enabled_at=100))
    launches.record(job,{"schema":1,"kind":"permanent","first_failure_at":200,"retry_after":0},now=200)
    assert launches.deferred(job,now=1000000)


def test_host_retry_after_gate_persists_without_sleeping(tmp_path,monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter,HostRequestGate,RequestFailure
    now=[200]
    store=Store(tmp_path / "recovery",enabled_at=100)
    calls=[]
    def invoke(argv,**kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv,1,'HTTP/2.0 429 Too Many Requests\r\nRetry-After: 120\r\n\r\n{"message":"rate limit"}',"gh: rate limit (HTTP 429)")
    monkeypatch.setattr(subprocess,"run",invoke)
    adapter=GitHubAdapter(HostRequestGate(store,clock=lambda:now[0]))
    with pytest.raises(RequestFailure): adapter.get_run(run().repository,71)
    restarted=GitHubAdapter(HostRequestGate(Store(tmp_path / "recovery",enabled_at=300),clock=lambda:now[0]))
    now[0]=319
    with pytest.raises(RequestFailure): restarted.get_run(run().repository,71)
    assert len(calls)==1
    now[0]=320
    with pytest.raises(RequestFailure): restarted.get_run(run().repository,71)
    assert len(calls)==2


def test_included_headers_are_removed_from_each_paginated_response():
    from automation.runner.github_recovery import response_parts
    output='HTTP/2.0 200 OK\r\nX-Request: one\r\n\r\n{"id":1}\nHTTP/2.0 200 OK\r\nX-Request: two\r\n\r\n{"id":2}\n'
    status,headers,body=response_parts(output)
    assert [json.loads(line) for line in body.splitlines() if line]==[{"id":1},{"id":2}]
    assert headers=={"X-Request":"two"}


def test_permanent_rerun_auth_failure_stops_further_posts(tmp_path):
    from automation.runner.github_recovery import RequestFailure
    control,store,github=controller(tmp_path)
    control.tick(now=200)
    def forbidden(value):
        github.reruns.append((value.id,value.attempt))
        raise RequestFailure(403,permanent=True)
    github.rerun_failed=forbidden
    control.tick(now=800)
    control.tick(now=9000)
    assert github.reruns==[(71,1)]
    assert store.episodes()[0].state=="stopped"


def test_permanent_notice_failure_keeps_intent_without_redispatch(tmp_path):
    control,store,github=controller(tmp_path)
    github.notice_outcome="permanent"
    control.tick(now=200)
    control.tick(now=700)
    control.tick(now=800)
    control.tick(now=9000)
    assert len(github.notices)==1
    assert store.episodes()[0].notices["retrying"]=="blocked"


ESCAPE_REFUSAL = ('the response contains terminal escape sequences; '
                  'pass --allow-escape-sequences to output it anyway')


def test_colored_job_log_is_read_without_blocking_the_host_gate(monkeypatch):
    """gh 2.102 refuses colored logs after HTTP 200; that once blocked the pool for hours."""
    from automation.runner.github_recovery import GitHubAdapter, HostRequestGate
    gate = HostRequestGate(clock=lambda: 100)
    log = ('1970-01-01T00:03:10Z \x1b[31m##[error]fatal: unable to access: '
           'Could not resolve host: github.com\x1b[0m\n')
    calls = []

    def invoke(argv, **kwargs):
        endpoint = argv[-1]
        calls.append(argv)
        if endpoint.endswith('jobs?per_page=100'):
            value = {'jobs': [{'id': 2, 'conclusion': 'failure', 'started_at': '1970-01-01T00:03:00Z',
                              'completed_at': '1970-01-01T00:03:20Z',
                              'steps': [{'name': 'Checkout private Skills', 'conclusion': 'failure',
                                         'started_at': '1970-01-01T00:03:00Z',
                                         'completed_at': '1970-01-01T00:03:20Z'}]}]}
            return subprocess.CompletedProcess(argv, 0, json.dumps(value), '')
        assert endpoint.endswith('jobs/2/logs')
        if '--allow-escape-sequences' not in argv:
            return subprocess.CompletedProcess(argv, 1, 'HTTP/1.1 200 OK\r\n\r\n', ESCAPE_REFUSAL)
        return subprocess.CompletedProcess(argv, 0, 'HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\n' + log, '')

    monkeypatch.setattr(subprocess, 'run', invoke)
    failure = GitHubAdapter(gate).failure(run())
    assert failure is not None and failure.operation == 'github.checkout-private-skills'
    retry = calls[-1]
    assert retry[:3] == ['gh', 'api', '--allow-escape-sequences'] and retry[3:] == calls[-2][2:]
    assert gate._get() == {}


def test_gh_failure_after_a_successful_response_is_a_short_transient_backoff(monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter, HostRequestGate, RequestFailure
    gate = HostRequestGate(clock=lambda: 100)
    monkeypatch.setattr(subprocess, 'run', lambda argv, **kwargs: subprocess.CompletedProcess(
        argv, 1, 'HTTP/2.0 200 OK\r\n\r\n{}', 'gh: could not write output'))
    with pytest.raises(RequestFailure) as caught:
        GitHubAdapter(gate)._request('repos/OpenRSI-Foundation/RSI-Skills/actions/runs/71')
    assert caught.value.status == 200 and caught.value.permanent is False
    assert gate._get()['next_request_at'] == 101  # not the ten-minute authorization backoff


def test_recovery_permanent_error_pauses_only_recovery_never_the_job_queue(tmp_path):
    from automation.runner.github_recovery import HostRequestGate, RequestFailure
    now = [100]
    store = Store(tmp_path / "recovery", enabled_at=100)
    queue = HostRequestGate(store, clock=lambda: now[0])
    recovery = HostRequestGate(store, clock=lambda: now[0], scope="recovery")
    assert recovery.failure(status=404, message="gh: Not Found (HTTP 404)").permanent is True
    queue.before()  # task pickup is unaffected
    with pytest.raises(RequestFailure):
        recovery.before()
    queue.success()  # a queue success says nothing about recovery's endpoints
    with pytest.raises(RequestFailure):
        recovery.before()
    now[0] = 700
    recovery.before()
    recovery.success()
    assert store.load()["host_transport"] == {}


def test_transient_backoff_is_still_shared_by_queue_and_recovery(tmp_path):
    from automation.runner.github_recovery import HostRequestGate, RequestFailure
    store = Store(tmp_path / "recovery", enabled_at=100)
    queue = HostRequestGate(store, clock=lambda: 100)
    recovery = HostRequestGate(store, clock=lambda: 100, scope="recovery")
    recovery.failure(status=429, headers={"Retry-After": "300"}, message="rate limited")
    for gate in (queue, recovery):
        with pytest.raises(RequestFailure):
            gate.before()
    recovery.failure(status=403, message="Forbidden")
    queue.success()
    assert set(store.load()["host_transport"]) == {"recovery_paused_until"}


class DeletedRunGitHub(GitHub):
    """The tracked run's own endpoint answers 404, as GitHubAdapter.get_run reports it (None)."""
    def __init__(self):
        super().__init__(run(status="in_progress", conclusion=None))
        self.deleted = False
        self.repository_readable = True
        self.visibility_checks = []

    def discover(self, enabled_at):
        return [] if self.deleted else self.visible

    def get_run(self, repository, run_id):
        return None if self.deleted else super().get_run(repository, run_id)

    def repository_visible(self, repository):
        from automation.runner.github_recovery import RequestFailure
        self.visibility_checks.append(repository)
        if not self.repository_readable:
            raise RequestFailure(404, permanent=True)
        return True


KEY = "OpenRSI-Foundation/RSI-Skills/71"


def test_a_deleted_tracked_run_is_dropped_instead_of_fetched_forever(tmp_path, capsys):
    github = DeletedRunGitHub()
    control, store, _ = controller(tmp_path, github)
    control.tick(now=200)
    assert KEY in store.load()["tracked"]
    github.deleted = True
    control.tick(now=300)
    assert KEY in store.load()["tracked"] and store.load()["missing_runs"] == {KEY: 1}
    assert github.visibility_checks == []  # one 404 alone is not trusted
    control.tick(now=400)
    data = store.load()
    assert KEY not in data["tracked"] and data["handled"][KEY] == 1 and data["missing_runs"] == {}
    assert github.visibility_checks == ["OpenRSI-Foundation/RSI-Skills"]
    assert "stopped tracking OpenRSI-Foundation/RSI-Skills/71" in capsys.readouterr().err


def test_runs_are_kept_when_their_repository_is_not_readable(tmp_path):
    """A host that lost the repository sees every run as missing; none may be dropped."""
    github = DeletedRunGitHub()
    control, store, _ = controller(tmp_path, github)
    control.tick(now=200)
    github.deleted, github.repository_readable = True, False
    for now in (300, 400, 1100, 1800):
        control.tick(now=now)
    assert KEY in store.load()["tracked"]


def test_a_run_found_again_clears_its_missing_count(tmp_path):
    github = DeletedRunGitHub()
    control, store, _ = controller(tmp_path, github)
    control.tick(now=200)
    github.deleted = True
    control.tick(now=300)
    github.deleted = False
    control.tick(now=400)
    assert store.load()["missing_runs"] == {} and KEY in store.load()["tracked"]


def test_notice_errors_never_stop_a_recoverable_episode(tmp_path):
    """The notice workflow is shared by every run; its errors are not a run's fault."""
    from automation.runner.github_recovery import RequestFailure
    class NoticeDenied(GitHub):
        def dispatch_notice(self, episode, status):
            raise RequestFailure(403, permanent=True)
        def notice_state(self, episode, status):
            raise RequestFailure(403, permanent=True)
    github = NoticeDenied()
    control, store, _ = controller(tmp_path, github)
    for now in (200, 300, 400, 500):
        control.tick(now=now)
    control.tick(now=800)
    assert github.reruns == [(71, 1)]
    assert store.episodes()[0].state == "requested"


def test_a_tick_never_restores_gate_state_its_own_requests_cleared(tmp_path, monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter, HostRequestGate
    store = Store(tmp_path / "recovery", enabled_at=100)
    store.save({**store.load(), "host_transport": {"failures": 4, "next_request_at": 150,
                                                   "recovery_paused_until": 190}})
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(
        argv, 0, 'HTTP/2.0 200 OK\r\n\r\n{"workflow_runs": []}', ""))
    control = RecoveryController(store, GitHubAdapter(HostRequestGate(store, clock=lambda: 200, scope="recovery")))
    control.tick(now=200)
    assert store.load()["host_transport"] == {}


def test_deleted_run_through_the_real_adapter_never_blocks_pickup_or_pauses_recovery(tmp_path, monkeypatch):
    from automation.runner import job_queue
    from automation.runner.github_recovery import GitHubAdapter, HostRequestGate
    store = Store(tmp_path / "recovery", enabled_at=100)
    store.save({**store.load(), "tracked": {KEY: {
        "attempt": 1, "conclusion": "failure", "created_at": 150.0, "discussion_number": 66, "id": 71,
        "repository": "OpenRSI-Foundation/RSI-Skills", "status": "completed", "trigger_id": None,
        "updated_at": 160.0, "workflow": "discussion-task-worker.yml"}}})
    calls = []

    def invoke(argv, **kwargs):
        calls.append(argv[-1])
        if argv[-1].endswith("/actions/runs/71"):
            return subprocess.CompletedProcess(argv, 1, 'HTTP/2.0 404 Not Found\r\n\r\n{"message":"Not Found"}',
                                               "gh: Not Found (HTTP 404)")
        if argv[-1] == "repos/OpenRSI-Foundation/RSI-Skills":
            return subprocess.CompletedProcess(argv, 0, 'HTTP/2.0 200 OK\r\n\r\n{"full_name": "x"}', "")
        return subprocess.CompletedProcess(argv, 0, 'HTTP/2.0 200 OK\r\n\r\n{"workflow_runs": []}', "")

    monkeypatch.setattr(subprocess, "run", invoke)
    gate = HostRequestGate(store, clock=lambda: 200, scope="recovery")
    control = RecoveryController(store, GitHubAdapter(gate))
    queue_gate = HostRequestGate(store, clock=lambda: 200)
    control.tick(now=200)
    queue_gate.before()
    gate.before()  # a deleted run is absence, not an authorization answer
    control.tick(now=215)
    assert KEY not in store.load()["tracked"] and "repos/OpenRSI-Foundation/RSI-Skills" in calls


@pytest.mark.parametrize('prefix', ['Discussion', 'Science'])
def test_x_origin_survives_recovery_and_notice_routing(tmp_path, monkeypatch, prefix):
    from automation.runner.github_recovery import GitHubAdapter
    value = dict(id=71, run_attempt=1, path='.github/workflows/discussion-task-worker.yml',
                 status='completed', conclusion='failure', created_at='2026-10-24T00:00:00Z',
                 updated_at='2026-10-24T00:01:00Z',
                 display_title=f'{prefix} #66 task:DC_x origin:OpenRSI-Foundation/OpenRSI-X')
    parsed = GitHubAdapter._run('OpenRSI-Foundation/RSI-Skills', value)
    assert parsed.source_repository == 'OpenRSI-Foundation/OpenRSI-X'
    control, store, github = controller(tmp_path, GitHub(replace(run(), source_repository=parsed.source_repository)))
    control.tick(now=200)
    episode=store.episodes()[0]
    assert episode.source_repository == parsed.source_repository
    requests=[]
    adapter=GitHubAdapter()
    monkeypatch.setattr(adapter,'_request',lambda endpoint,**kwargs: requests.append((endpoint,kwargs)))
    adapter.dispatch_notice(episode,'retrying')
    assert requests[0][0] == 'repos/OpenRSI-Foundation/RSI-Skills/actions/workflows/discussion-recovery-notice.yml/dispatches'
    assert 'discussion_repository' not in requests[0][1]['body']['inputs']
    assert requests[0][1]['body']['inputs']['source_repository'] == 'OpenRSI-Foundation/RSI-Skills'


@pytest.mark.parametrize('kind', ['task', 'reset', 'review'])
def test_science_title_requires_exact_x_origin(monkeypatch, kind):
    from automation.runner.github_recovery import GitHubAdapter
    trigger = 'a' * 64 if kind == 'review' else 'DC_x'
    title = f'Science #66 {kind}:{trigger}'
    adapter = GitHubAdapter()
    monkeypatch.setattr(adapter, '_request', lambda *a, **kw: pytest.fail('unidentified run queried GitHub'))
    for suffix in ('', ' origin:OpenRSI-Foundation/OpenRSI-Index',
                   ' origin:OpenRSI-Foundation/OpenRSI-X-extra',
                   ' origin:OpenRSI-Foundation/OpenRSI-X extra'):
        parsed = GitHubAdapter._run('OpenRSI-Foundation/RSI-Skills', payload(display_title=title + suffix))
        assert parsed.discussion_number is None
        assert adapter.superseded(parsed) is True
    parsed = GitHubAdapter._run('OpenRSI-Foundation/RSI-Skills',
                               payload(display_title=title + ' origin:OpenRSI-Foundation/OpenRSI-X'))
    assert (parsed.discussion_number, parsed.trigger_kind, parsed.trigger_id,
            parsed.source_repository) == (66, kind, trigger, 'OpenRSI-Foundation/OpenRSI-X')


def test_x_notice_reconciliation_observes_skills_without_x_actions_access(tmp_path, monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter
    control, store, _ = controller(tmp_path, GitHub(run(source_repository='OpenRSI-Foundation/OpenRSI-X')))
    control.tick(now=200)
    episode = store.episodes()[0]
    requests = []
    adapter = GitHubAdapter()
    def request(endpoint, **kwargs):
        requests.append(endpoint)
        return {'workflow_runs': [{'id': 999, 'display_title': f'rsi-recovery:{episode.id}:retrying',
                                  'status': 'completed', 'conclusion': 'success'}]}
    monkeypatch.setattr(adapter, '_request', request)
    assert adapter.notice_state(episode, 'retrying') == 'success'
    assert all(endpoint.startswith('repos/OpenRSI-Foundation/RSI-Skills/') for endpoint in requests)


def test_index_reset_cannot_supersede_x_same_number(monkeypatch):
    from automation.runner.github_recovery import GitHubAdapter
    row=dict(id=99,run_attempt=1,path='.github/workflows/discussion-task-reset.yml',status='completed',
             conclusion='success',created_at='2026-10-24T00:00:00Z',updated_at='2026-10-24T00:01:00Z',
             display_title='Discussion #66 reset:DC_new origin:OpenRSI-Foundation/OpenRSI-Index')
    adapter=GitHubAdapter()
    monkeypatch.setattr(adapter,'_request',lambda *a,**kw: dict(workflow_runs=[row]))
    assert not adapter.superseded(run(source_repository='OpenRSI-Foundation/OpenRSI-X'))


@pytest.mark.parametrize('prefix', ['Discussion', 'Science'])
def test_science_review_run_identity_survives_recovery_store(tmp_path, prefix):
    from automation.runner.github_recovery import GitHubAdapter
    row = payload(display_title=f'{prefix} #66 review:' + 'a' * 64 + ' origin:OpenRSI-Foundation/OpenRSI-X')
    value = GitHubAdapter._run('OpenRSI-Foundation/RSI-Skills', row)
    assert (value.trigger_kind, value.trigger_id, value.source_repository) == ('review', 'a' * 64, 'OpenRSI-Foundation/OpenRSI-X')
    control, store, github = controller(tmp_path, GitHub(replace(value, created_at=100, updated_at=200)))
    control.tick(now=200)
    assert store.episodes()[0].source_repository == 'OpenRSI-Foundation/OpenRSI-X'


@pytest.mark.parametrize('original,later,expected', [
    ('task', 'review', False), ('review', 'review', True),
    ('review', 'task', True), ('review', 'reset', True), ('task', 'reset', True),
])
def test_review_supersession_preserves_generation_and_reset(monkeypatch, original, later, expected):
    from automation.runner.github_recovery import GitHubAdapter
    workflow = 'discussion-task-reset.yml' if later == 'reset' else 'discussion-task-worker.yml'
    trigger = 'b' * 64 if later == 'review' else 'DC_later'
    row = payload(id=99, created_at='1970-01-01T00:04:00Z',
                  path='.github/workflows/' + workflow,
                  display_title=f'Discussion #66 {later}:{trigger} origin:OpenRSI-Foundation/OpenRSI-X')
    adapter = GitHubAdapter()
    monkeypatch.setattr(adapter, '_request', lambda *a, **kw: dict(workflow_runs=[row]))
    current = run(source_repository='OpenRSI-Foundation/OpenRSI-X', trigger_kind=original,
                  trigger_id='a' * 64 if original == 'review' else 'DC_before')
    assert adapter.superseded(current) is expected


@pytest.mark.parametrize('step', ['Run Science proposal review', 'Capture proposal review result',
                                 'Run Codex Science proposal review', 'Capture Codex proposal review result'])
def test_science_model_output_cannot_request_github_recovery(step):
    marker = 'RSI_GITHUB_RETRYABLE ' + json.dumps(dict(schema=1, first_failure_at=100, operation='github.fake'))
    assert classify_failure(step, 'HTTP 503\n' + marker, failed_at=200) is None


@pytest.mark.parametrize('step', ['Run Codex Science proposal review', 'Capture Codex proposal review result'])
def test_science_model_failure_does_not_read_model_logs(monkeypatch, step):
    from automation.runner.github_recovery import GitHubAdapter
    adapter = GitHubAdapter()
    requests = []

    def request(endpoint, **kwargs):
        requests.append(endpoint)
        assert endpoint.endswith('/attempts/1/jobs?per_page=100')
        return {'jobs': [{'id': 2, 'conclusion': 'failure',
                          'steps': [{'name': step, 'conclusion': 'failure'}]}]}

    monkeypatch.setattr(adapter, '_request', request)
    assert adapter.failure(run()) is None
    assert len(requests) == 1


def test_science_publish_github_failure_is_recoverable():
    marker = 'RSI_GITHUB_RETRYABLE ' + json.dumps(dict(schema=1, first_failure_at=100, operation='github.graphql.write'))
    assert classify_failure('Publish current Science decision', marker, failed_at=200).operation == 'github.graphql.write'
