import json
import subprocess

import pytest


def test_shared_host_rate_limit_gate_prevents_queue_poll_hammering(tmp_path,monkeypatch):
    from automation.runner import job_queue
    from automation.runner.github_recovery import HostRequestGate,Store
    from automation.runner.launch_ephemeral import LauncherError
    now=[100]
    gate=HostRequestGate(Store(tmp_path / "recovery",enabled_at=100),clock=lambda:now[0])
    calls=[]
    def run(argv,**kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv,1,'HTTP/2.0 403 Forbidden\r\nX-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: 300\r\n\r\n{"message":"API rate limit exceeded"}',"gh: rate limit (HTTP 403)")
    monkeypatch.setattr(job_queue.subprocess,"run",run)
    queue=job_queue.GitHubQueue("OpenRSI-Foundation/RSI-Skills",request_gate=gate)
    with pytest.raises(LauncherError): queue.discover()
    now[0]=299
    with pytest.raises(LauncherError): queue.discover()
    assert len(calls)==1


def _job(id, run, attempt=1, status="queued", name="agent", labels=None):
    return {
        "id": id,
        "run_id": run,
        "run_attempt": attempt,
        "run_url": f"https://api.github.com/repos/OpenRSI-Foundation/RSI-Skills/actions/runs/{run}",
        "node_id": f"CR_{id}",
        "head_sha": "a" * 40,
        "head_branch": "main",
        "url": f"https://api.github.com/repos/OpenRSI-Foundation/RSI-Skills/actions/jobs/{id}",
        "html_url": f"https://github.com/OpenRSI-Foundation/RSI-Skills/actions/runs/{run}/job/{id}",
        "status": status,
        "conclusion": None,
        "created_at": f"2026-09-12T00:00:{id:02d}Z",
        "started_at": None,
        "completed_at": None,
        "name": name,
        "steps": [],
        "check_run_url": f"https://api.github.com/repos/OpenRSI-Foundation/RSI-Skills/check-runs/{id}",
        "labels": labels
        if labels is not None
        else [
            "self-hosted",
            "Linux",
            "X64",
            "rsi-task-worker",
            f"rsi-task-run-{run}-{attempt}",
        ],
        "runner_id": 0,
        "runner_name": "",
        "runner_group_id": 0,
        "runner_group_name": "",
        "workflow_name": "Discussion Task Worker",
    }


def _run(id, attempt=1, status="queued"):
    return {
        "id": id,
        "run_attempt": attempt,
        "status": status,
        "conclusion": None,
        "name": "Discussion Task Worker",
        "workflow_id": 123,
        "path": ".github/workflows/discussion-task-worker.yml",
        "run_number": id,
        "event": "workflow_dispatch",
        "head_branch": "main",
        "head_sha": "a" * 40,
        "created_at": "2026-09-12T00:00:00Z",
        "updated_at": "2026-09-12T00:00:00Z",
    }


def test_discovery_paginates_active_runs_and_current_attempt_jobs(monkeypatch):
    from automation.runner import job_queue

    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert 0 < kwargs["timeout"] <= 60
        endpoint = argv[argv.index("--paginate") + 1]
        if "status=queued" in endpoint:
            objects = [_run(101), _run(103)]
        elif "status=in_progress" in endpoint:
            objects = [_run(102, 2, "in_progress")]
        elif "/101/attempts/1/jobs" in endpoint:
            objects = [
                _job(7, 101),
                _job(
                    8,
                    101,
                    status="completed",
                    name="publisher",
                    labels=["ubuntu-latest"],
                ),
            ]
        elif "/102/attempts/2/jobs" in endpoint:
            objects = [
                _job(2, 102, 2),
                _job(3, 102, 1),
                _job(4, 102, 2, labels=["rsi-task-worker", "rsi-task-run-102-1"]),
            ]
        elif "/103/attempts/1/jobs" in endpoint:
            objects = []
        else:
            pytest.fail(endpoint)
        return subprocess.CompletedProcess(
            argv, 0, "\n".join(json.dumps(o) for o in objects), ""
        )

    monkeypatch.setattr(job_queue.subprocess, "run", run)
    jobs = job_queue.GitHubQueue("OpenRSI-Foundation/RSI-Skills").discover()
    assert [(j.id, j.run_id, j.run_attempt, j.label) for j in jobs] == [
        (2, 102, 2, "rsi-task-run-102-2"),
        (7, 101, 1, "rsi-task-run-101-1"),
    ]
    assert len(calls) == 5
    assert all("per_page=100" in c[c.index("--paginate") + 1] for c in calls)
    assert all(
        c[-2:] in (["--jq", ".jobs[] | @json"], ["--jq", ".workflow_runs[] | @json"])
        for c in calls
    )


def test_idle_discovery_only_lists_active_worker_runs(monkeypatch):
    from automation.runner import job_queue

    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert "workflows/discussion-task-worker.yml/runs?" in " ".join(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(job_queue.subprocess, "run", run)
    assert job_queue.GitHubQueue("OpenRSI-Foundation/RSI-Skills").discover() == []
    assert len(calls) == 2


@pytest.mark.parametrize("failure", ["http", "timeout", "malformed"])
def test_discovery_handles_api_failures_without_response_leak(monkeypatch, failure):
    from automation.runner import job_queue
    from automation.runner.launch_ephemeral import LauncherError

    def run(argv, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(
            argv,
            1 if failure == "http" else 0,
            "private response",
            "gh: Resource not accessible (HTTP 403)",
        )

    monkeypatch.setattr(job_queue.subprocess, "run", run)
    with pytest.raises(LauncherError, match="GitHub") as error:
        job_queue.GitHubQueue("OpenRSI-Foundation/RSI-Skills").discover()
    assert "private response" not in str(error.value)
    if failure == "http":
        assert "HTTP 403" in str(error.value)
    if failure == "timeout":
        assert "30 seconds" in str(error.value)


def test_assigned_job_reconciles_exact_endpoint_after_run_disappears(monkeypatch):
    from automation.runner import job_queue

    payload = _job(9, 109, status="completed")
    payload["conclusion"] = "cancelled"

    def run(argv, **kwargs):
        assert argv == ["gh", "api", "repos/OpenRSI-Foundation/RSI-Skills/actions/jobs/9"]
        assert 0 < kwargs["timeout"] <= 60
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    monkeypatch.setattr(job_queue.subprocess, "run", run)
    job = job_queue.WorkerJob(9, 109, 1, "queued", payload["created_at"])
    assert (
        job_queue.GitHubQueue("OpenRSI-Foundation/RSI-Skills").get_job(job).status == "completed"
    )


def test_malformed_job_labels_report_error_instead_of_crashing_supervisor(monkeypatch):
    from automation.runner import job_queue
    from automation.runner.launch_ephemeral import LauncherError

    def run(argv, **kwargs):
        payload = _job(1, 101)
        payload["labels"] = None
        objects = [_run(101)] if "workflow_runs" in argv[-1] else [payload]
        return subprocess.CompletedProcess(
            argv, 0, "\n".join(json.dumps(o) for o in objects), ""
        )

    monkeypatch.setattr(job_queue.subprocess, "run", run)
    with pytest.raises(LauncherError, match="GitHub"):
        job_queue.GitHubQueue("OpenRSI-Foundation/RSI-Skills").discover()


def test_queue_reads_a_response_gh_refuses_for_terminal_escapes(tmp_path, monkeypatch):
    from automation.runner import job_queue
    from automation.runner.github_recovery import HostRequestGate, Store
    gate = HostRequestGate(Store(tmp_path / "recovery", enabled_at=100), clock=lambda: 100)
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        if "--allow-escape-sequences" not in argv:
            return subprocess.CompletedProcess(argv, 1, "HTTP/2.0 200 OK\r\n\r\n",
                                               "the response contains terminal escape sequences")
        return subprocess.CompletedProcess(argv, 0, 'HTTP/2.0 200 OK\r\n\r\n{"id": 7, "title": "\\u001b[1m"}', "")
    monkeypatch.setattr(job_queue.subprocess, "run", run)
    queue = job_queue.GitHubQueue("OpenRSI-Foundation/RSI-Skills", request_gate=gate)
    assert queue._request("repos/OpenRSI-Foundation/RSI-Skills/actions/runs/7")["id"] == 7
    assert len(calls) == 2 and gate._get() == {}
