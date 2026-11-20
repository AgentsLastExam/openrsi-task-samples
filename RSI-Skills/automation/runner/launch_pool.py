from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from collections.abc import Callable
from pathlib import Path
from types import FrameType

from automation.runner.job_queue import GitHubQueue, WorkerJob
from automation.runner.github_recovery import GitHubAdapter, HostRequestGate, LaunchRecovery, RecoveryController, Store
from automation.runner.storage import RunnerStorageGuard, minimum_free_gib
from automation.runner.discussion_events import configured_bridge
from automation.runner.control_queue import configured_queue
from automation.runner.launch_ephemeral import (
    LauncherError,
    RunnerConfig,
    _acquire_lock,
    _log_path,
    _restart_delay,
    _runner_name,
    _stream_command,
    docker_build_command,
    validate_config,
)

_POOL_SIZE = 3


@dataclass(frozen=True)
class RunnerPoolConfig:
    repository: str
    auth_files: tuple[Path, ...]
    archive_root: Path
    restart_delay: float
    api_auth_files: tuple[Path, ...] = ()
    provider_config: Path | None = None
    poll_interval: float = 15.0
    recovery_root: Path | None = None
    minimum_free_gib: float = 20
    discussion_events_config: Path | None = None
    control_jobs_config: Path | None = None


def prepare_slot_configs(config: RunnerPoolConfig) -> tuple[RunnerConfig, ...]:
    if len(config.auth_files) != _POOL_SIZE:
        raise LauncherError("runner pool requires exactly three auth files")
    if len(config.api_auth_files) not in (0, _POOL_SIZE):
        raise LauncherError("API runner pool requires exactly three auth files or none")
    if config.api_auth_files and config.provider_config is None:
        raise LauncherError("API runner pool requires a provider configuration")
    auth_files = config.auth_files + config.api_auth_files
    identities = {str(path.resolve()) for path in auth_files}
    if len(identities) != len(auth_files):
        raise LauncherError("runner pool auth files must be distinct")
    # Distinct paths to one inode would still share writable credentials.
    try:
        inodes = {(path.stat().st_dev, path.stat().st_ino) for path in auth_files}
    except OSError:
        raise LauncherError("Codex auth file was missing") from None
    if len(inodes) != len(auth_files):
        raise LauncherError("runner pool auth files must be distinct")

    validate_config(
        RunnerConfig(config.repository, config.auth_files[0], config.archive_root)
    )
    recovery_root = config.recovery_root or config.archive_root / "recovery" / "checkpoints"
    try:
        recovery_root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not recovery_root.exists():
            recovery_root.mkdir(mode=0o770)
            recovery_root.chmod(0o770)  # Service UMask=0077 must not remove runner group access.
    except OSError:
        raise LauncherError("shared recovery root could not be created") from None
    slots: list[RunnerConfig] = []
    for slot, auth_file in enumerate(auth_files, start=1):
        archive_root = config.archive_root / f"slot-{slot}"
        try:
            archive_root.mkdir(mode=0o700, exist_ok=True)
        except OSError:
            raise LauncherError("slot archive root could not be created") from None
        slot_config = RunnerConfig(
            repository=config.repository,
            auth_file=auth_file,
            archive_root=archive_root,
            runner_slot=slot,
            provider_config=config.provider_config if slot > _POOL_SIZE else None,
            recovery_root=recovery_root,
        )
        validate_config(slot_config)
        slots.append(slot_config)
    return tuple(slots)


def child_command(config: RunnerConfig) -> list[str]:
    assert config.runner_slot is not None
    assert config.job_label is not None
    command = [
        sys.executable,
        "-m",
        "automation.runner.launch_ephemeral",
        "--repository",
        config.repository,
        "--archive-root",
        str(config.archive_root),
        "--runner-slot",
        str(config.runner_slot),
        "--job-label",
        config.job_label,
        "--skip-build",
    ]
    if config.control_only:
        command += ["--control-only"]
    else:
        command += ["--auth-file", str(config.auth_file)]
    if config.provider_config is not None:
        command += ["--provider-config", str(config.provider_config)]
    if config.recovery_root is not None:
        command += ["--recovery-root", str(config.recovery_root)]
    if config.launch_failure_file is not None:
        command += ["--launch-failure-file", str(config.launch_failure_file)]
    return command


def _start_process(argv: list[str]) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(argv, start_new_session=True)
    except OSError:
        raise LauncherError("slot launcher could not be started") from None


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    # Include the docker client even if its Python parent has already exited.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=10)


@dataclass
class Assignment:
    job: WorkerJob
    slot: RunnerConfig
    process: subprocess.Popen[bytes] | None = None
    seen_running: bool = False
    retry_at: float = 0.0


@dataclass(frozen=True)
class UnobservedJob:
    job: WorkerJob
    seen_running: bool
    released_at: float
    queued_observations: int = 0


def _stop_assignment(assignment: Assignment) -> None:
    name = _runner_name(assignment.slot)
    try:
        if assignment.process is not None:
            _stop_process(assignment.process)
        result = subprocess.run(
            ["docker", "rm", "--force", name],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise LauncherError(
            f"container cleanup could not complete for {name}"
        ) from None
    if result.returncode and f"No such container: {name}" not in result.stderr:
        raise LauncherError(
            f"container cleanup failed for {name} (exit {result.returncode})"
        )


def _container_stopped(assignment: Assignment) -> bool:
    """Parent exit alone cannot prove an orphaned Docker container is stopped."""
    name = _runner_name(assignment.slot)
    try:
        result = subprocess.run(
            ["docker", "inspect", "--type", "container", "--format", "{{.State.Running}}", name],
            check=False, capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise LauncherError(f"container state unavailable for {name}") from None
    if result.returncode:
        if any(f"No such {kind}: {name}" in result.stderr for kind in ("object", "container")):
            return True
        raise LauncherError(f"container state unavailable for {name}")
    if result.stdout.strip() not in {"true", "false"}:
        raise LauncherError(f"container state invalid for {name}")
    return result.stdout.strip() == "false"


class JobAllocator:
    """One serialized owner of up to six reservations; no workflow retries."""

    def __init__(
        self,
        slots: tuple[RunnerConfig, ...],
        queue: GitHubQueue,
        *,
        restart_delay: float,
        launch_recovery: LaunchRecovery | None = None,
        storage_check: Callable[[], None] | None = None,
    ) -> None:
        self.slots = slots
        self.queue = queue
        self.restart_delay = restart_delay
        self.assignments: dict[tuple[int, int, int], Assignment] = {}
        self.finished: set[tuple[int, int, int]] = set()
        self.launch_recovery = launch_recovery
        self.storage_check = storage_check
        self.unobserved = {
            record.job.key: record for record in (
                UnobservedJob(**{**value, "job": WorkerJob(**value["job"])})
                for value in launch_recovery.quarantined())
        } if launch_recovery else {}
        self.unobserved_cursor = 0

    def _save_unobserved(self, record: UnobservedJob) -> None:
        # Write before releasing the slot; a restart must not trust stale queued state.
        if self.launch_recovery is not None:
            self.launch_recovery.quarantine(
                record.job, seen_running=record.seen_running, released_at=record.released_at,
                queued_observations=record.queued_observations,
            )
        self.unobserved[record.job.key] = record

    def _quarantine(self, job: WorkerJob, *, seen_running: bool = False) -> None:
        prior = self.unobserved.get(job.key)
        record = (replace(prior, job=job, seen_running=prior.seen_running or seen_running)
                  if prior else UnobservedJob(job, seen_running, time.time()))
        self._save_unobserved(record)

    def _launch(self, assignment: Assignment, now: float) -> None:
        try:
            if self.storage_check is not None:
                self.storage_check()
            if self.launch_recovery is not None:
                assignment.slot = replace(assignment.slot, launch_failure_file=self.launch_recovery.prepare(assignment.job))
            assignment.process = _start_process(child_command(assignment.slot))
            print(
                f"job {assignment.job.id} attempt {assignment.job.run_attempt} reserved slot "
                f"{assignment.slot.runner_slot}",
                file=sys.stderr,
            )
        except LauncherError as error:
            assignment.retry_at = now + self.restart_delay
            print(str(error), file=sys.stderr)

    def tick(self, *, now: float) -> None:
        listing_available = True
        try:
            queued = self.queue.discover()
        except LauncherError as error:
            print(str(error), file=sys.stderr)
            queued, listing_available = [], False
        pending = [record for key, record in self.unobserved.items()
                   if record.job.status != "completed" and key not in self.assignments]
        if pending:
            record = pending[self.unobserved_cursor % len(pending)]
            self.unobserved_cursor += 1
            try:
                current = self.queue.get_job(record.job)
                record = replace(record, job=current,
                                 seen_running=record.seen_running or current.status == "in_progress",
                                 queued_observations=record.queued_observations + 1 if current.status == "queued" else 0)
                if (current.status == "queued" and not record.seen_running
                        and record.queued_observations >= 2 and time.time() >= record.released_at + 120):
                    if self.launch_recovery is not None:
                        self.launch_recovery.release_quarantine(current)
                    del self.unobserved[current.key]
                else:
                    # Running observations and terminal tombstones survive restarts.
                    self._save_unobserved(record)
            except (LauncherError, OSError, ValueError) as error:
                print(str(error), file=sys.stderr)
        for key, assignment in list(self.assignments.items()):
            try:
                try:
                    current = self.queue.get_job(assignment.job)
                except LauncherError as error:
                    print(str(error), file=sys.stderr)
                    current = None
                if current is not None and current.status == "completed":
                    # Remember terminal state even when Docker cleanup needs a retry.
                    self.finished.add(key)
                if key in self.finished:
                    _stop_assignment(assignment)
                    del self.assignments[key]
                    continue
                if current is not None and current.status == "in_progress":
                    assignment.seen_running = True
                if (
                    assignment.process is not None
                    and assignment.process.poll() is not None
                ):
                    if not _container_stopped(assignment):
                        continue
                    evidence = self.launch_recovery.evidence(assignment.job) if self.launch_recovery else None
                    if evidence is not None and not assignment.seen_running:
                        self.launch_recovery.record(assignment.job, evidence, now=time.time())
                        _stop_assignment(assignment)
                        del self.assignments[key]
                        continue
                    if (current is None or not listing_available or assignment.seen_running or key in self.unobserved
                            or current.status != "queued"):
                        self._quarantine(assignment.job, seen_running=assignment.seen_running)
                        _stop_assignment(assignment)
                        del self.assignments[key]
                        continue
                    _stop_assignment(assignment)
                    assignment.process = None
                    assignment.retry_at = now + self.restart_delay
                if current is None or current.status != "queued" or assignment.seen_running:
                    continue
                if assignment.process is None and now >= assignment.retry_at:
                    self._launch(assignment, now)
            except (LauncherError, OSError, ValueError) as error:
                print(str(error), file=sys.stderr)
        occupied = {a.slot.runner_slot for a in self.assignments.values()}
        for job in queued:
            if job.key in self.assignments or job.key in self.finished or job.key in self.unobserved:
                continue
            if self.launch_recovery is not None and self.launch_recovery.deferred(job, now=time.time()):
                continue
            slot = next((s for s in self.slots if s.runner_slot not in occupied), None)
            if slot is None:
                break
            try:
                if self.storage_check is not None:
                    self.storage_check()
            except LauncherError as error:
                print(str(error), file=sys.stderr)
                break
            assigned_slot = replace(slot, job_label=job.label)
            if job.control_job:
                assigned_slot = replace(assigned_slot, repository=job.repository, control_only=True,
                                        auth_file=None, provider_config=None, recovery_root=None)
            assignment = Assignment(job, assigned_slot)
            self.assignments[job.key] = assignment
            occupied.add(slot.runner_slot)
            self._launch(assignment, now)

    def shutdown(self) -> None:
        for assignment in self.assignments.values():
            try:
                _stop_assignment(assignment)
            except LauncherError as error:
                print(str(error), file=sys.stderr)


def run_pool(config: RunnerPoolConfig) -> int:
    slots = prepare_slot_configs(config)
    lock_descriptor = _acquire_lock(config.archive_root)
    store = Store(config.archive_root / "recovery", enabled_at=time.time())
    request_gate = HostRequestGate(store)
    queue = GitHubQueue(config.repository)
    queue.request_gate = request_gate
    queue = configured_queue(config.control_jobs_config, queue)
    storage_check = RunnerStorageGuard(
        config.archive_root, minimum_free_gib=config.minimum_free_gib,
        recovery_root=slots[0].recovery_root,
    )
    allocator = JobAllocator(
        slots, queue, restart_delay=config.restart_delay,
        launch_recovery=LaunchRecovery(store),
        storage_check=storage_check,
    )
    recovery = RecoveryController(store, GitHubAdapter(HostRequestGate(store, scope="recovery")))
    discussion_events = configured_bridge(
        config.discussion_events_config, config.archive_root, repository=config.repository,
    )
    previous_sigterm = signal.getsignal(signal.SIGTERM)

    def terminate(signum: int, frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    try:
        storage_check()
        build_status = _stream_command(
            docker_build_command(slots[0]),
            log_path=_log_path(config.archive_root),
        )
        if build_status != 0:
            return build_status

        while True:
            allocator.tick(now=time.monotonic())
            recovery.tick(now=time.time())
            if discussion_events is not None:
                discussion_events.tick(now=time.time())
            time.sleep(config.poll_interval)
    finally:
        if discussion_events is not None:
            discussion_events.close()
        allocator.shutdown()
        signal.signal(signal.SIGTERM, previous_sigterm)
        os.close(lock_descriptor)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Allocate login-first ephemeral RSI task runners to queued worker jobs."
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--auth-file", required=True, type=Path, action="append")
    parser.add_argument("--api-auth-file", type=Path, action="append", default=[])
    parser.add_argument("--provider-config", type=Path)
    parser.add_argument("--archive-root", required=True, type=Path)
    parser.add_argument("--recovery-root", type=Path)
    parser.add_argument("--restart-delay", type=_restart_delay, default=5.0)
    parser.add_argument("--poll-interval", type=_restart_delay, default=15.0)
    parser.add_argument("--minimum-free-gib", type=minimum_free_gib, default=20.0)
    parser.add_argument("--discussion-events-config", type=Path)
    parser.add_argument("--control-jobs-config", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        return run_pool(
            RunnerPoolConfig(
                repository=arguments.repository,
                auth_files=tuple(arguments.auth_file),
                archive_root=arguments.archive_root,
                restart_delay=arguments.restart_delay,
                api_auth_files=tuple(arguments.api_auth_file),
                provider_config=arguments.provider_config,
                poll_interval=arguments.poll_interval,
                recovery_root=arguments.recovery_root,
                minimum_free_gib=arguments.minimum_free_gib,
                discussion_events_config=arguments.discussion_events_config,
                control_jobs_config=arguments.control_jobs_config,
            )
        )
    except KeyboardInterrupt:
        return 0
    except LauncherError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
