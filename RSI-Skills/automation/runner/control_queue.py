"""Opt-in X control jobs on the existing AWS pool, without model credentials.

Only reviewed workflow bytes on main may use these runners. Workflow and job
allowlists are code-owned; configuration supplies pins, never arbitrary paths.

The pin is the reviewed workflow. A later edit on main is still accepted when the
parts that run on the control runner match the pinned version exactly: the
triggers, permissions, env and defaults, and the allowlisted control jobs
themselves (names and concurrency only order or label runs).
Any other change waits for a maintainer to review it and update the pin.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
from dataclasses import replace
from pathlib import Path

import yaml

from automation.runner.job_queue import GitHubQueue, WorkerJob
from automation.runner.github_recovery import HostRequestGate
from automation.runner.launch_ephemeral import LauncherError

SKILLS = "OpenRSI-Foundation/RSI-Skills"
X = "OpenRSI-Foundation/OpenRSI-X"
# key -> (repository, workflow, allowed job names, allowed events)
SOURCES = {
    "x_events": (X, "x-science-events.yml", {"event"}, {"discussion", "discussion_comment"}),
    "intake": (SKILLS, "x-science-intake.yml", {"intake"}, {"workflow_dispatch"}),
    "worker": (SKILLS, "discussion-task-worker.yml", {"proposal_handoff", "publisher"},
               {"repository_dispatch", "workflow_dispatch"}),
    "reset": (SKILLS, "discussion-task-reset.yml", {"reset"}, {"repository_dispatch"}),
    "notice": (SKILLS, "discussion-recovery-notice.yml", {"notice"}, {"workflow_dispatch"}),
}
SHA = re.compile(r"[0-9a-f]{40}\Z")
# Top-level keys that do not change what runs on the control runner.
COSMETIC = {"jobs", "name", "run-name", "concurrency"}


def load_pins(path: Path) -> dict[str, str] | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        raise LauncherError("X control configuration cannot be read") from None
    if value == {"enabled": False}:
        return None
    if (not isinstance(value, dict) or set(value) != {"enabled", "workflow_blobs"}
            or value["enabled"] is not True or not isinstance(value["workflow_blobs"], dict)
            or set(value["workflow_blobs"]) != set(SOURCES)
            or any(not isinstance(v, str) or not SHA.fullmatch(v)
                   for v in value["workflow_blobs"].values())):
        raise LauncherError("X control configuration needs exactly the five approved workflow blobs")
    return value["workflow_blobs"]


def control_parts(raw: bytes, names: set[str]):
    """What runs on the control runner: top-level settings and the allowlisted jobs (None if unreadable)."""
    try:
        document = yaml.safe_load(raw)
    except yaml.YAMLError:
        return None
    if not isinstance(document, dict) or not isinstance(document.get("jobs"), dict):
        return None
    jobs = document["jobs"]
    if not all(isinstance(jobs.get(name), dict) for name in names):
        return None
    return {**{key: value for key, value in document.items() if key not in COSMETIC},
            "jobs": {name: jobs[name] for name in sorted(names)}}


def blob_sha(raw: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


class ControlQueue(GitHubQueue):
    def __init__(self, pins: dict[str, str], request_gate=None):
        super().__init__(SKILLS, request_gate)
        self.pins = pins
        self.reviewed: dict[str, object] = {}
        self.verified: set[tuple[str, str]] = set()
        self.rejected: set[tuple[str, str]] = set()

    def _decode(self, data) -> bytes | None:
        if (not isinstance(data, dict) or data.get("encoding") != "base64"
                or not isinstance(data.get("content"), str) or len(data["content"]) > 1000000):
            return None
        try:
            return base64.b64decode(data["content"].replace("\n", ""), validate=True)
        except ValueError:
            return None

    def _equivalent(self, key: str, repository: str, sha: str, raw: bytes) -> bool:
        """An edited workflow whose control-runner parts equal the pinned (reviewed) version."""
        if (key, sha) in self.rejected:
            return False
        names = SOURCES[key][2]
        if key not in self.reviewed:
            pinned = self._decode(self._request(f"repos/{repository}/git/blobs/{self.pins[key]}"))
            parts = control_parts(pinned, names) if pinned is not None and blob_sha(pinned) == self.pins[key] else None
            if parts is None:
                return False  # not cached: a transient fetch failure is retried on the next poll
            self.reviewed[key] = parts
        after = control_parts(raw, names)
        if after is None or after != self.reviewed[key]:
            self.rejected.add((key, sha))
            print(f"X control: {SOURCES[key][1]} {sha[:7]} changed parts that run on the control runner "
                  f"(pinned {self.pins[key][:7]}); its jobs wait until a maintainer reviews it and updates the pin",
                  file=sys.stderr)
            return False
        return True

    def _trusted(self, key: str, run: dict) -> bool:
        repository, workflow, _, events = SOURCES[key]
        path = f".github/workflows/{workflow}"
        commit = run.get("head_sha")
        if (not isinstance(run.get("repository"), dict)
                or run.get("head_branch") != "main" or run.get("path") != path
                or run.get("event") not in events or not isinstance(commit, str)
                or not SHA.fullmatch(commit)
                or run.get("repository", {}).get("full_name") != repository):
            return False
        if (key, commit) in self.verified:
            return True
        data = self._request(f"repos/{repository}/contents/{path}?ref={commit}")
        if not isinstance(data, dict) or data.get("type") != "file" or data.get("path") != path:
            return False
        raw = self._decode(data)
        if raw is None or not isinstance(data.get("sha"), str) or blob_sha(raw) != data["sha"]:
            return False
        if data["sha"] != self.pins[key] and not self._equivalent(key, repository, data["sha"], raw):
            return False
        self.verified.add((key, commit))
        return True

    def discover(self) -> list[WorkerJob]:
        jobs = {}
        for key, (repository, workflow, names, _) in SOURCES.items():
            runs = {}
            for status in ("queued", "in_progress"):
                endpoint = f"repos/{repository}/actions/workflows/{workflow}/runs?status={status}&per_page=100"
                for run in self._request(endpoint, "workflow_runs"):
                    if self._trusted(key, run):
                        run_id, attempt = run.get("id"), run.get("run_attempt")
                        if type(run_id) is not int or type(attempt) is not int or min(run_id, attempt) < 1:
                            raise LauncherError("invalid X control run identity")
                        runs[run_id] = max(attempt, runs.get(run_id, 0))
            for run_id, attempt in runs.items():
                endpoint = f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
                for payload in self._request(endpoint, "jobs"):
                    name = payload.get("name")
                    if name not in names:
                        continue
                    job = replace(self._job(payload), repository=repository, control_job=name)
                    expected = {"self-hosted", "Linux", "X64", "rsi-x-control", job.label}
                    labels = payload.get("labels")
                    if (job.run_id == run_id and job.run_attempt == attempt and job.status == "queued"
                            and isinstance(labels, list) and all(isinstance(v, str) for v in labels)
                            and set(labels) == expected):
                        jobs[job.key] = job
        return sorted(jobs.values(), key=lambda j: (j.created_at, j.run_id, j.run_attempt, j.id))

    def get_job(self, job: WorkerJob) -> WorkerJob:
        if not any(job.repository == repo and job.control_job in names
                   for repo, _, names, _ in SOURCES.values()):
            raise LauncherError("unknown X control assignment")
        payload = self._request(f"repos/{job.repository}/actions/jobs/{job.id}")
        current = replace(self._job(payload), repository=job.repository, control_job=job.control_job)
        if current.key != job.key or payload.get("name") != job.control_job:
            raise LauncherError("mismatched X control job identity")
        return current


class CombinedQueue:
    """One allocator/slot limit; failure of optional discovery cannot block General."""
    def __init__(self, task_queue: GitHubQueue, control_queue: ControlQueue):
        self.tasks, self.controls = task_queue, control_queue

    def discover(self) -> list[WorkerJob]:
        import sys
        jobs, errors = [], []
        for queue in (self.tasks, self.controls):
            try:
                jobs.extend(queue.discover())
            except LauncherError as error:
                errors.append(error)
                print(str(error), file=sys.stderr)
        if len(errors) == 2:
            raise errors[0]
        return sorted(jobs, key=lambda j: (j.created_at, j.run_id, j.run_attempt, j.id))

    def get_job(self, job: WorkerJob) -> WorkerJob:
        return (self.controls if job.control_job else self.tasks).get_job(job)


def configured_queue(path: Path | None, task_queue: GitHubQueue):
    if path is None:
        return task_queue
    if task_queue.repository != SKILLS:
        raise LauncherError("X control jobs require the existing RSI-Skills pool")
    pins = load_pins(path)
    if pins is None:
        return task_queue
    gate = task_queue.request_gate
    control_gate = HostRequestGate(gate.store, clock=gate.clock, scope="control") if gate else None
    return CombinedQueue(task_queue, ControlQueue(pins, control_gate))
