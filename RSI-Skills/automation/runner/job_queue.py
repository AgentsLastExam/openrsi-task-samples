"""Discover only runnable agent jobs from the Discussion Task Worker workflow."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any

from automation.runner.launch_ephemeral import LauncherError
from automation.runner.github_recovery import RequestFailure, response_parts, run_gh


@dataclass(frozen=True)
class WorkerJob:
    id: int
    run_id: int
    run_attempt: int
    status: str
    created_at: str
    repository: str = ""
    control_job: str = ""

    @property
    def key(self) -> tuple[int, int, int]:
        return self.id, self.run_id, self.run_attempt

    @property
    def label(self) -> str:
        if self.control_job:
            return f"rsi-control-run-{self.run_id}-{self.run_attempt}-{self.control_job}"
        return f"rsi-task-run-{self.run_id}-{self.run_attempt}"


class GitHubQueue:
    def __init__(self, repository: str, request_gate=None) -> None:
        self.repository = repository
        self.request_gate = request_gate

    def _request(self, endpoint: str, collection: str | None = None) -> Any:
        command = ["gh", "api"]
        if self.request_gate is not None:
            try:
                self.request_gate.before()
            except RequestFailure:
                raise LauncherError("GitHub host requests are waiting for retry backoff") from None
            command += ["--include"]
        if collection:
            command += ["--paginate", endpoint, "--jq", f".{collection}[] | @json"]
        else:
            command.append(endpoint)
        try:
            result = run_gh(
                command, check=False, capture_output=True, text=True, timeout=30
            )
        except subprocess.TimeoutExpired:
            if self.request_gate is not None:
                self.request_gate.failure()
            raise LauncherError(
                f"GitHub request timed out after 30 seconds: {endpoint}"
            ) from None
        except OSError as error:
            raise LauncherError(
                f"GitHub request could not start: {endpoint}: {error.strerror}"
            ) from None
        status, headers, output = response_parts(result.stdout) if self.request_gate else (None, {}, result.stdout)
        if result.returncode:
            if self.request_gate is not None:
                import re
                match = re.search(r"HTTP (\d{3})", result.stderr)
                self.request_gate.failure(status=status or (int(match[1]) if match else None), headers=headers, body=output, message=result.stderr)
            detail = " ".join(result.stderr.split())[:500]
            raise LauncherError(
                f"GitHub request failed (exit {result.returncode}): {endpoint}: {detail}"
            )
        if self.request_gate is not None:
            self.request_gate.success()
        try:
            return (
                [
                    json.loads(line)
                    for line in output.splitlines()
                    if line.strip()
                ]
                if collection
                else json.loads(output)
            )
        except (ValueError, TypeError):
            raise LauncherError(f"GitHub returned invalid JSON: {endpoint}") from None

    @staticmethod
    def _job(payload: dict[str, Any]) -> WorkerJob:
        try:
            job = WorkerJob(
                int(payload["id"]),
                int(payload["run_id"]),
                int(payload["run_attempt"]),
                payload["status"],
                payload["created_at"],
            )
            if min(job.id, job.run_id, job.run_attempt) < 1 or not isinstance(
                job.created_at, str
            ):
                raise ValueError
            return job
        except (KeyError, TypeError, ValueError):
            raise LauncherError("GitHub returned invalid job metadata") from None

    def discover(self) -> list[WorkerJob]:
        runs: dict[int, int] = {}
        for status in ("queued", "in_progress"):
            endpoint = (
                f"repos/{self.repository}/actions/workflows/discussion-task-worker.yml/runs"
                f"?status={status}&per_page=100"
            )
            for run in self._request(endpoint, "workflow_runs"):
                try:
                    run_id, attempt = int(run["id"]), int(run["run_attempt"])
                except (KeyError, TypeError, ValueError):
                    raise LauncherError(
                        "GitHub returned invalid run metadata"
                    ) from None
                runs[run_id] = max(runs.get(run_id, 0), attempt)
        jobs: dict[tuple[int, int, int], WorkerJob] = {}
        for run_id, attempt in runs.items():
            endpoint = (
                f"repos/{self.repository}/actions/runs/{run_id}/attempts/{attempt}/jobs"
                "?per_page=100"
            )
            for payload in self._request(endpoint, "jobs"):
                job = self._job(payload)
                labels = payload.get("labels", [])
                if not isinstance(labels, list) or any(
                    not isinstance(label, str) for label in labels
                ):
                    raise LauncherError("GitHub returned invalid job labels")
                if (
                    job.run_id == run_id
                    and job.run_attempt == attempt
                    and job.status == "queued"
                    and payload.get("name") == "agent"
                    and {
                        "self-hosted",
                        "Linux",
                        "X64",
                        "rsi-task-worker",
                        job.label,
                    }.issubset(labels)
                ):
                    jobs[job.key] = job
        return sorted(
            jobs.values(),
            key=lambda job: (job.created_at, job.run_id, job.run_attempt, job.id),
        )

    def get_job(self, job: WorkerJob) -> WorkerJob:
        current = self._job(
            self._request(f"repos/{self.repository}/actions/jobs/{job.id}")
        )
        if current.key != job.key:
            raise LauncherError(
                f"GitHub returned a mismatched job identity for {job.id}"
            )
        return current
