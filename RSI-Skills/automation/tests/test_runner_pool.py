import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from automation.runner import launch_pool as pool


def _config(tmp_path, api=True):
    auth = []
    for i in range(1, 7):
        path = tmp_path / f"auth-{i}.json"
        path.write_text("{}\n")
        path.chmod(0o600)
        auth.append(path)
    archive = tmp_path / "runs"
    archive.mkdir(mode=0o700)
    provider = tmp_path / "provider.toml"
    provider.write_text('model_provider = "rsi-api"\n')
    provider.chmod(0o644)
    return pool.RunnerPoolConfig(
        "OpenRSI-Foundation/RSI-Skills",
        tuple(auth[:3]),
        archive,
        5,
        api_auth_files=tuple(auth[3:]) if api else (),
        provider_config=provider if api else None,
    )


def _job(i, attempt=1, status="queued"):
    from automation.runner.job_queue import WorkerJob

    return WorkerJob(i, 100 + i, attempt, status, f"2026-09-12T00:00:{i:02d}Z")


class Process:
    def __init__(self, argv):
        self.argv, self.status = argv, None

    def poll(self):
        return self.status


class Queue:
    def __init__(self, jobs):
        self.jobs = {j.id: j for j in jobs}
        self.visible, self.fail = jobs, False

    def discover(self):
        if self.fail:
            raise pool.LauncherError("GitHub polling unavailable")
        return self.visible

    def get_job(self, job):
        if self.fail:
            raise pool.LauncherError("GitHub polling unavailable")
        return self.jobs[job.id]


def _allocator(tmp_path, monkeypatch, count=7, api=True):
    config = _config(tmp_path, api)
    queue = Queue([_job(i) for i in range(1, count + 1)])
    started, stopped = [], []

    def start(argv):
        label = argv[argv.index("--job-label") + 1]
        assert any(a.slot.job_label == label for a in allocator.assignments.values())
        process = Process(argv)
        started.append(process)
        return process

    def stop(assignment):
        stopped.append(assignment.slot.runner_slot)
        if assignment.process:
            assignment.process.status = 143

    monkeypatch.setattr(pool, "_start_process", start)
    monkeypatch.setattr(pool, "_stop_assignment", stop)

    def inspect(argv, **kwargs):
        assert argv[:6] == ["docker", "inspect", "--type", "container", "--format", "{{.State.Running}}"]
        assert argv[-1].endswith(tuple(f"slot-{number}" for number in range(1, 7)))
        assert kwargs["timeout"] == 30
        return subprocess.CompletedProcess(argv, 0, "false\n", "")

    monkeypatch.setattr(pool.subprocess, "run", inspect)
    allocator = pool.JobAllocator(
        pool.prepare_slot_configs(config), queue, restart_delay=5
    )
    return allocator, queue, started, stopped


def _slots(processes):
    return [int(p.argv[p.argv.index("--runner-slot") + 1]) for p in processes]


def test_login_first_six_reservations_and_seventh_waits_then_reuses_login(
    tmp_path, monkeypatch
):
    allocator, queue, started, stopped = _allocator(tmp_path, monkeypatch)
    allocator.tick(now=0)
    allocator.tick(now=1)
    assert _slots(started) == [1, 2, 3, 4, 5, 6]
    queue.jobs[2] = replace(queue.jobs[2], status="completed")
    allocator.tick(now=2)
    assert stopped == [2]
    assert _slots(started) == [1, 2, 3, 4, 5, 6, 2]
    assert len(allocator.assignments) == 6
    for i, p in enumerate(started[:6], 1):
        assert "--skip-build" in p.argv and "--continuous" not in p.argv
        assert ("--provider-config" in p.argv) == (i >= 4)


def test_primary_only_pool_never_allocates_api(tmp_path, monkeypatch):
    allocator, _, started, _ = _allocator(tmp_path, monkeypatch, api=False)
    allocator.tick(now=0)
    assert _slots(started) == [1, 2, 3]


def test_full_disk_keeps_new_jobs_queued_then_resumes(tmp_path, monkeypatch, capsys):
    allocator, _, started, _ = _allocator(tmp_path, monkeypatch, count=1)
    def full():
        raise pool.LauncherError("runner launches paused: Docker storage is full")
    allocator.storage_check = full
    allocator.tick(now=0)
    assert not started and not allocator.assignments
    assert "storage is full" in capsys.readouterr().err
    allocator.storage_check = lambda: None
    allocator.tick(now=15)
    assert _slots(started) == [1]


def test_full_disk_does_not_interrupt_running_jobs_or_terminal_cleanup(tmp_path, monkeypatch):
    allocator, queue, started, stopped = _allocator(tmp_path, monkeypatch, count=1)
    allocator.tick(now=0)
    queue.jobs[1] = replace(queue.jobs[1], status="in_progress")
    queue.visible = [_job(2)]
    queue.jobs[2] = queue.visible[0]
    def full():
        raise pool.LauncherError("runner launches paused: Docker storage is full")
    allocator.storage_check = full
    allocator.tick(now=15)
    assert _slots(started) == [1] and stopped == []
    queue.jobs[1] = replace(queue.jobs[1], status="completed")
    allocator.tick(now=30)
    assert stopped == [1] and not allocator.assignments


def test_confirmed_container_exit_releases_slot_without_retrying_running_job(
    tmp_path, monkeypatch
):
    allocator, queue, started, stopped = _allocator(tmp_path, monkeypatch, count=1)
    allocator.tick(now=0)
    started[0].status = 1
    queue.jobs[1] = replace(queue.jobs[1], status="in_progress")
    queue.visible = []
    allocator.tick(now=50)
    assert not allocator.assignments and stopped == [1]
    assert _slots(started) == [1]
    queue.jobs[1] = replace(queue.jobs[1], status="completed")
    allocator.tick(now=60)
    queue.visible = [_job(1)]
    allocator.tick(now=70)
    assert not allocator.assignments
    assert _slots(started) == [1] and stopped == [1]


def test_pre_pickup_retry_keeps_api_slot_even_when_login_frees(tmp_path, monkeypatch):
    allocator, queue, started, stopped = _allocator(tmp_path, monkeypatch, count=4)
    allocator.tick(now=0)
    started[3].status = 1
    queue.jobs[1] = replace(queue.jobs[1], status="completed")
    allocator.tick(now=1)
    allocator.tick(now=5)
    assert _slots(started) == [1, 2, 3, 4]
    allocator.tick(now=6)
    assert _slots(started) == [1, 2, 3, 4, 4]
    assert stopped == [1, 4]


def test_start_failure_retains_reservation_and_retry_delay(tmp_path, monkeypatch):
    allocator, _, started, _ = _allocator(tmp_path, monkeypatch, count=1)
    original = pool._start_process

    def fail(argv):
        raise pool.LauncherError("could not start")

    monkeypatch.setattr(pool, "_start_process", fail)
    allocator.tick(now=0)
    assert len(allocator.assignments) == 1
    monkeypatch.setattr(pool, "_start_process", original)
    allocator.tick(now=4)
    assert not started
    allocator.tick(now=5)
    assert _slots(started) == [1]


def test_absence_and_api_errors_preserve_jobs_cancellation_stops_only_match(
    tmp_path, monkeypatch
):
    allocator, queue, started, stopped = _allocator(tmp_path, monkeypatch, count=2)
    allocator.tick(now=0)
    queue.visible = []
    allocator.tick(now=1)
    queue.fail = True
    allocator.tick(now=2)
    assert len(allocator.assignments) == 2 and stopped == []
    queue.fail = False
    queue.jobs[1] = replace(queue.jobs[1], status="completed")
    allocator.tick(now=3)
    assert stopped == [1] and len(allocator.assignments) == 1
    assert started[1].status is None


@pytest.mark.parametrize("outage", ["discovery", "job_lookup"])
def test_exited_container_releases_slot_offline_but_keeps_job_quarantined(
    tmp_path, monkeypatch, outage
):
    from automation.runner.github_recovery import LaunchRecovery, Store
    allocator, queue, started, stopped = _allocator(tmp_path, monkeypatch, count=2)
    recovery = LaunchRecovery(Store(tmp_path / "recovery", enabled_at=100))
    allocator.launch_recovery = recovery
    allocator.tick(now=0)
    started[0].status = 75
    original = getattr(queue, "discover" if outage == "discovery" else "get_job")

    def unavailable(*args):
        raise pool.LauncherError("GitHub unavailable")

    method = "discover" if outage == "discovery" else "get_job"
    monkeypatch.setattr(queue, method, unavailable)
    monkeypatch.setattr(pool.subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(
        argv, 0, "false\n", ""))
    allocator.tick(now=1)
    assert stopped == [1]
    assert list(allocator.assignments) == [_job(2).key]
    assert started[1].status is None
    monkeypatch.setattr(queue, method, original)
    queue.jobs[3] = _job(3)
    queue.visible = [_job(1), _job(3)]  # Stale queued state must not relaunch job 1.
    allocator.tick(now=2)
    assert _slots(started) == [1, 2, 1]
    assert _job(1).key not in allocator.assignments
    # Non-slot uncertainty is durable even if a new supervisor sees stale queued state.
    restarted = pool.JobAllocator(allocator.slots, queue, restart_delay=5,
                                  launch_recovery=LaunchRecovery(recovery.store))
    queue.visible = [_job(1)]
    restarted.tick(now=3)
    assert not restarted.assignments


def test_offline_parent_exit_does_not_stop_running_container(tmp_path, monkeypatch):
    allocator, queue, started, stopped = _allocator(tmp_path, monkeypatch, count=1)
    allocator.tick(now=0)
    started[0].status = 1
    queue.fail = True
    monkeypatch.setattr(pool.subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(
        argv, 0, "true\n", ""))
    allocator.tick(now=1)
    assert list(allocator.assignments) == [_job(1).key]
    assert stopped == []


def test_offline_exited_container_cleanup_failure_retains_physical_slot(tmp_path, monkeypatch):
    allocator, queue, started, _ = _allocator(tmp_path, monkeypatch, count=1)
    allocator.tick(now=0)
    started[0].status = 1
    queue.fail = True
    monkeypatch.setattr(pool.subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(
        argv, 0, "false\n", ""))

    def failed_cleanup(assignment):
        raise pool.LauncherError("Docker cleanup unavailable")

    monkeypatch.setattr(pool, "_stop_assignment", failed_cleanup)
    allocator.tick(now=1)
    assert list(allocator.assignments) == [_job(1).key]


@pytest.mark.parametrize("seen_running", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_quarantine_only_retries_unpicked_job_after_fresh_observations_and_grace(
    tmp_path, monkeypatch, seen_running, restart
):
    from automation.runner.github_recovery import LaunchRecovery, Store
    allocator, queue, started, stopped = _allocator(tmp_path, monkeypatch, count=1)
    allocator.launch_recovery = LaunchRecovery(Store(tmp_path / "recovery", enabled_at=100))
    clock = [100]
    monkeypatch.setattr(pool.time, "time", lambda: clock[0])
    allocator.tick(now=0)
    if seen_running:
        queue.jobs[1] = replace(_job(1), status="in_progress")
        allocator.tick(now=1)
    started[0].status = 75
    queue.fail = True
    clock[0] = 200
    allocator.tick(now=2)
    assert stopped == [1]
    assert not allocator.assignments
    if restart:
        allocator = pool.JobAllocator(
            allocator.slots, queue, restart_delay=5,
            launch_recovery=LaunchRecovery(allocator.launch_recovery.store),
        )

        def start_after_restart(argv):
            process = Process(argv)
            started.append(process)
            return process

        monkeypatch.setattr(pool, "_start_process", start_after_restart)
    queue.fail = False
    queue.jobs[1] = _job(1)
    clock[0] = 250
    allocator.tick(now=3)
    assert len(started) == 1
    clock[0] = 321
    allocator.tick(now=4)
    assert len(started) == (1 if seen_running else 2)


def test_non_slot_job_reconciliation_is_bounded_and_fair(tmp_path, monkeypatch):
    allocator, queue, _, _ = _allocator(tmp_path, monkeypatch, count=2)
    allocator._quarantine(_job(1))
    allocator._quarantine(_job(2))
    queue.visible = []
    queue.jobs[1] = replace(_job(1), status="in_progress")
    queue.jobs[2] = replace(_job(2), status="completed")
    lookups = []

    def lookup(job):
        lookups.append(job.id)
        return queue.jobs[job.id]

    monkeypatch.setattr(queue, "get_job", lookup)
    allocator.tick(now=0)
    assert lookups == [1]
    allocator.tick(now=1)
    assert lookups == [1, 2]
    assert allocator.unobserved[_job(2).key].job.status == "completed"


def test_cleanup_failure_does_not_release_slot(tmp_path, monkeypatch):
    allocator, queue, started, _ = _allocator(tmp_path, monkeypatch)
    allocator.tick(now=0)
    queue.jobs[1] = replace(queue.jobs[1], status="completed")

    def fail(assignment):
        raise pool.LauncherError("container cleanup failed")

    monkeypatch.setattr(pool, "_stop_assignment", fail)
    allocator.tick(now=1)
    assert len(allocator.assignments) == 6
    assert _slots(started) == [1, 2, 3, 4, 5, 6]


def test_attempt_two_distinct_and_seen_running_job_never_retries_stale_queued_status(
    tmp_path, monkeypatch
):
    allocator, queue, started, _ = _allocator(tmp_path, monkeypatch, count=1)
    allocator.tick(now=0)
    queue.jobs[1] = replace(queue.jobs[1], status="in_progress")
    allocator.tick(now=1)
    started[0].status = 1
    queue.jobs[1] = _job(1)
    allocator.tick(now=20)
    assert len(started) == 1
    queue.jobs[1] = replace(queue.jobs[1], status="completed")
    allocator.tick(now=21)
    retry = replace(_job(8, attempt=2), run_id=101)
    queue.visible, queue.jobs[8] = [retry], retry
    allocator.tick(now=22)
    assert _slots(started) == [1, 1]
    assert (
        started[-1].argv[started[-1].argv.index("--job-label") + 1]
        == "rsi-task-run-101-2"
    )


@pytest.mark.parametrize(
    "change,message",
    [
        ({"auth_files": ()}, "exactly three"),
        ({"api_auth_files": (Path("/missing"),)}, "exactly three"),
        ({"provider_config": None}, "provider"),
    ],
)
def test_pool_rejects_partial_configuration(tmp_path, change, message):
    with pytest.raises(pool.LauncherError, match=message):
        pool.prepare_slot_configs(replace(_config(tmp_path), **change))


def test_pool_rejects_shared_auth_across_backends(tmp_path):
    config = _config(tmp_path)
    with pytest.raises(pool.LauncherError, match="distinct"):
        pool.prepare_slot_configs(replace(config, api_auth_files=config.auth_files))


def test_cleanup_stops_process_group_then_exact_container(tmp_path, monkeypatch):
    from automation.runner.launch_ephemeral import RunnerConfig

    events = []
    slot = RunnerConfig("OpenRSI-Foundation/RSI-Skills", Path("/auth"), tmp_path, runner_slot=4)
    process = Process([])
    monkeypatch.setattr(pool, "_stop_process", lambda p: events.append(("process", p)))
    monkeypatch.setattr(pool, "_runner_name", lambda c: "rsi-task-worker-NSL-W2-slot-4")

    def run(argv, **kwargs):
        events.append(("docker", argv))
        assert 0 < kwargs["timeout"] <= 60
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(pool.subprocess, "run", run)
    pool._stop_assignment(pool.Assignment(_job(1), slot, process=process))
    assert events == [
        ("process", process),
        ("docker", ["docker", "rm", "--force", "rsi-task-worker-NSL-W2-slot-4"]),
    ]


def test_cleanup_process_timeout_is_recoverable_and_keeps_container_reserved(
    tmp_path, monkeypatch
):
    slot = pool.prepare_slot_configs(_config(tmp_path))[0]

    def timeout(process):
        raise subprocess.TimeoutExpired("launcher", 10)

    monkeypatch.setattr(pool, "_stop_process", timeout)
    with pytest.raises(pool.LauncherError, match="cleanup"):
        pool._stop_assignment(pool.Assignment(_job(1), slot, process=Process([])))


def test_supervisor_builds_once_reserves_on_demand_and_cleans_up_on_interrupt(
    tmp_path, monkeypatch
):
    config = _config(tmp_path)
    builds, started, stopped, sleeps = [], [], [], []
    queue = Queue([_job(1)])
    monkeypatch.setattr(pool, "GitHubQueue", lambda repository: queue)
    monkeypatch.setattr(pool, "RunnerStorageGuard", lambda *args, **kwargs: lambda: None)
    recovery_ticks = []
    class Recovery:
        def __init__(self, store, adapter):
            pass
        def tick(self, *, now):
            recovery_ticks.append(now)
    monkeypatch.setattr(pool, "RecoveryController", Recovery)

    def build(argv, **kwargs):
        builds.append(argv)
        return 0

    monkeypatch.setattr(pool, "_stream_command", build)

    def start(argv):
        process = Process(argv)
        started.append(process)
        return process

    monkeypatch.setattr(pool, "_start_process", start)
    monkeypatch.setattr(
        pool, "_stop_assignment", lambda a: stopped.append(a.slot.runner_slot)
    )

    def sleep(seconds):
        sleeps.append(seconds)
        raise KeyboardInterrupt

    monkeypatch.setattr(pool.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        pool.run_pool(config)
    assert len(builds) == 1
    assert _slots(started) == [1] and stopped == [1]
    assert sleeps == [15]
    assert len(recovery_ticks) == 1
    # The pool lock must be released after shutdown.
    import os

    os.close(pool._acquire_lock(config.archive_root))


def test_all_slots_mount_one_shared_checkpoint_root(tmp_path):
    import os
    from automation.runner.launch_ephemeral import docker_run_command
    config = _config(tmp_path)
    previous = os.umask(0o077)
    try:
        slots = pool.prepare_slot_configs(config)
    finally:
        os.umask(previous)
    root = config.archive_root / "recovery" / "checkpoints"
    assert root.is_dir()
    assert root.stat().st_mode & 0o777 == 0o770
    for slot in slots:
        argv = docker_run_command(slot)
        assert f"{root}:/rsi-recovery:rw" in argv
        assert "RSI_RECOVERY_ROOT=/rsi-recovery" in argv
        child = pool.child_command(replace(slot, job_label="rsi-task-run-71-1"))
        assert child[child.index("--recovery-root") + 1] == str(root)


def test_recovery_backoff_does_not_block_another_queued_job(tmp_path, monkeypatch):
    from automation.runner.github_recovery import RecoveryController, Store
    from automation.tests.test_github_recovery import GitHub
    allocator, queue, started, stopped = _allocator(tmp_path, monkeypatch, count=4)
    allocator.tick(now=0)
    queue.jobs[1] = replace(queue.jobs[1], status="completed")
    github = GitHub()
    recovery = RecoveryController(Store(tmp_path / "ledger", enabled_at=100), github)
    recovery.tick(now=200)
    queue.jobs[5] = _job(5)
    queue.visible = [_job(5)]
    allocator.tick(now=1)
    assert _slots(started) == [1, 2, 3, 4, 1]
    assert github.reruns == []


def test_registration_network_failure_releases_slot_during_durable_delay(tmp_path,monkeypatch):
    import json
    from automation.runner.github_recovery import LaunchRecovery,Store
    allocator,queue,started,stopped=_allocator(tmp_path,monkeypatch,count=1)
    recovery=LaunchRecovery(Store(tmp_path / "recovery",enabled_at=100))
    allocator.launch_recovery=recovery
    monkeypatch.setattr(pool.time,"time",lambda:200)
    allocator.tick(now=0)
    status_file=recovery.failure_path(_job(1))
    status_file.write_text(json.dumps({"schema":1,"kind":"transient","first_failure_at":200,"retry_after":600}))
    started[0].status=75
    queue.jobs[2]=_job(2)
    queue.visible=[_job(1),_job(2)]
    allocator.tick(now=1)
    assert stopped==[1]
    assert _slots(started)==[1,1]
    assert list(allocator.assignments)==[_job(2).key]
    assert recovery.deferred(_job(1),now=799)


def test_recovery_gets_its_own_gate_scope_on_the_shared_store(tmp_path, monkeypatch):
    """Recovery's permanent errors must pause only recovery, never queue polling."""
    config = _config(tmp_path)
    queue = Queue([])
    monkeypatch.setattr(pool, "GitHubQueue", lambda repository: queue)
    monkeypatch.setattr(pool, "RunnerStorageGuard", lambda *args, **kwargs: lambda: None)
    adapters = []
    class Recovery:
        def __init__(self, store, adapter):
            adapters.append(adapter)
        def tick(self, *, now):
            pass
    monkeypatch.setattr(pool, "RecoveryController", Recovery)
    monkeypatch.setattr(pool, "_stream_command", lambda argv, **kwargs: 0)
    def sleep(seconds):
        raise KeyboardInterrupt
    monkeypatch.setattr(pool.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        pool.run_pool(config)
    recovery_gate = adapters[0].request_gate
    assert queue.request_gate.scope == "host" and recovery_gate.scope == "recovery"
    assert queue.request_gate.store.path == recovery_gate.store.path  # transient backoff stays shared
    import os
    os.close(pool._acquire_lock(config.archive_root))
