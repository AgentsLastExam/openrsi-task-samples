"""Durable, non-sleeping recovery of explicitly transient Discussion workflows.

The ledger belongs to the single pool supervisor, not its untrusted workers.
Only checkpoint storage is mounted into runner containers. HTTP mutations use a
write-ahead intent; an uncertain rerun is never blindly issued a second time.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from automation.github_retry import transient_http_error
from automation.repository_identity import canonical_repository


WORKFLOWS = (
    ("OpenRSI-Foundation/OpenRSI-Index", "discussion-review.yml"),
    ("OpenRSI-Foundation/OpenRSI-Index", "discussion-task-dispatch.yml"),
    ("OpenRSI-Foundation/RSI-Skills", "discussion-task-worker.yml"),
    ("OpenRSI-Foundation/RSI-Skills", "discussion-task-reset.yml"),
)
# Science intake runs inside the existing Skills worker. The retired direct-X
# workflow route is deliberately not discovered by this host adapter.
BACKOFF = (600, 1200, 3600, 7200)
MISSING_RUN_STRIKES = 2  # 404s for one run, with its repository readable, before it is no longer tracked
MODEL_STEP = re.compile(r"(?i)codex|assumption review|initial generation|independent review|correction round|re-review|generated edit|run science proposal review|capture proposal review result")


class RequestFailure(RuntimeError):
    def __init__(self, status=None, *, permanent=False):
        self.status, self.permanent = status, permanent
        super().__init__("Host GitHub authorization/configuration requires operator action" if permanent else "Host GitHub request deferred")


def response_parts(output: str, *, paginated: bool = True):
    """Remove gh --include headers without retaining them in diagnostics."""
    status, headers = None, {}
    if not output.startswith("HTTP/"):
        return status, headers, output
    bodies = []
    for block in re.split(r"(?m)(?=^HTTP/)", output) if paginated else [output]:
        if not block:
            continue
        parts = re.split(r"\r?\n\r?\n", block, maxsplit=1)
        if len(parts) != 2:
            raise ValueError("incomplete GitHub response headers")
        head, body = parts
        status = int(head.splitlines()[0].split()[1])
        headers = dict(line.split(":", 1) for line in head.splitlines()[1:] if ":" in line)
        headers = {key.strip(): value.strip() for key, value in headers.items()}
        bodies.append(body)
    return status, headers, "".join(bodies)


def run_gh(argv, **kwargs):
    """Run a ``gh api`` command whose output is parsed as data, never shown on a terminal.

    gh refuses to print a response containing terminal escape sequences (colored job logs,
    for example), exiting non-zero after a successful HTTP response. Retry such a refusal
    once with escapes allowed; older gh versions never refuse and never take this path.
    """
    result = subprocess.run(argv, **kwargs)
    if result.returncode and "terminal escape sequences" in (result.stderr or ""):
        result = subprocess.run([*argv[:2], "--allow-escape-sequences", *argv[2:]], **kwargs)
    return result


class HostRequestGate:
    """Shared nonblocking host request backoff, persisted across pool restarts.

    Transient backoff (rate limits, server errors, timeouts) is shared by every gate on the
    store. Permanent errors in optional recovery/control endpoints pause only that
    scope: an X permission error must not stop the General job queue.
    """
    def __init__(self, store=None, *, clock=time.time, scope="host"):
        if scope not in {"host", "recovery", "control"}:
            raise ValueError("unknown request gate scope")
        self.store, self.clock, self.scope = store, clock, scope
        self.value = {}

    def _get(self):
        return self.store.load().get("host_transport", {}) if self.store else self.value

    def _put(self, value):
        self.value = value
        if self.store:
            data = self.store.load()
            data["host_transport"] = value
            self.store.save(data)

    def before(self):
        state = self._get()
        if self.clock() < state.get("next_request_at", 0) or (
                self.scope != "host" and self.clock() < state.get(f"{self.scope}_paused_until", 0)):
            raise RequestFailure()

    def failure(self, *, status=None, headers=None, body=None, message=""):
        signal = transient_http_error(status, headers or {}, body or {"message": message}, operation="runner.github", clock=self.clock) if status else None
        # Only an HTTP error is an authorization/configuration answer. A gh failure after a
        # successful response is local and must not block every host request for ten minutes.
        permanent = status is not None and status >= 400 and signal is None
        old = self._get()
        if permanent and self.scope != "host":
            self._put({**old, f"{self.scope}_paused_until": self.clock() + 600})
            return RequestFailure(status, permanent=True)
        count = old.get("failures", 0) + 1
        delay = 600 if permanent else (1, 5, 10, 30, 60)[min(count - 1, 4)]
        delay = max(delay, signal.retry_after or 0) if signal else delay
        kept = {k: v for k, v in old.items() if k in {"recovery_paused_until", "control_paused_until"}}
        self._put({**kept, "failures": count, "next_request_at": self.clock() + delay})
        return RequestFailure(status, permanent=permanent)

    def success(self):
        old = self._get()
        # Success clears only this scope's permanent pause; it says nothing about
        # permissions on another scope's endpoints.
        new = {k: v for k, v in old.items() if k in {"recovery_paused_until", "control_paused_until"}
               and k != f"{self.scope}_paused_until"}
        if old != new:
            self._put(new)


@dataclass(frozen=True)
class Run:
    repository: str
    id: int
    attempt: int
    workflow: str
    status: str
    conclusion: str | None
    created_at: float
    updated_at: float
    discussion_number: int | None = None
    trigger_id: str | None = None
    source_repository: str = "OpenRSI-Foundation/OpenRSI-Index"
    trigger_kind: str = "task"

    @property
    def key(self) -> str:
        return f"{self.repository}/{self.id}"


@dataclass(frozen=True)
class Failure:
    operation: str
    first_failure_at: float
    failed_at: float
    retry_after: float = 0


@dataclass
class Episode:
    id: str
    repository: str
    run_id: int
    workflow: str
    discussion_number: int | None
    operation: str
    first_failure_at: float
    deadline: float
    latest_attempt: int
    failures: int
    next_attempt_at: float
    state: str = "waiting"
    request_attempt: int | None = None
    requested_at: float | None = None
    request_observations: int = 0
    request_failures: int = 0
    notices: dict[str, str] = field(default_factory=lambda: {"retrying": "pending"})
    notice_requested_at: dict[str, float] = field(default_factory=dict)
    source_repository: str = "OpenRSI-Foundation/OpenRSI-Index"


class Store:
    """Atomic JSON store. Must have one writer (the existing pool process lock)."""

    def __init__(self, root: Path, *, enabled_at: float):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.root / "ledger.json"
        if not self.path.exists():
            self.save({"schema": 1, "enabled_at": enabled_at, "tracked": {},
                       "episodes": {}, "handled": {}})
        self.load()

    def load(self) -> dict:
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if value.get("schema") != 1 or not all(isinstance(value.get(k), dict) for k in ("tracked", "episodes", "handled")):
            raise ValueError("invalid recovery ledger")
        # Preserve episode IDs, attempts and mutation intents across renames.
        # Otherwise discovery would treat an already handled run as a new run.
        for section in ("tracked", "episodes", "handled"):
            migrated = {}
            for key, entry in value[section].items():
                repository, separator, run_id = key.rpartition("/")
                new_key = canonical_repository(repository) + separator + run_id
                if section != "handled":
                    entry = dict(entry, repository=canonical_repository(entry["repository"]))
                if new_key in migrated and migrated[new_key] != entry:
                    raise ValueError("conflicting recovery records after repository rename")
                migrated[new_key] = entry
            value[section] = migrated
        return value

    def save(self, value: dict) -> None:
        fd, temporary = tempfile.mkstemp(prefix=".ledger-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, sort_keys=True, allow_nan=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def episodes(self) -> list[Episode]:
        return [Episode(**value) for value in self.load()["episodes"].values()]


class LaunchRecovery:
    """Host-only registration-failure outbox and deferred original queued jobs."""

    def __init__(self, store: Store):
        self.store = store
        self.outbox = store.root / "launch-outbox"
        self.outbox.mkdir(mode=0o700, exist_ok=True)

    @staticmethod
    def key(job) -> str:
        return ":".join(str(value) for value in job.key)

    def failure_path(self, job) -> Path:
        return self.outbox / (self.key(job).replace(":", "-") + ".json")

    def prepare(self, job) -> Path:
        path = self.failure_path(job)
        path.unlink(missing_ok=True)
        return path

    def evidence(self, job) -> dict | None:
        path = self.failure_path(job)
        if not path.exists():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        if (value.get("schema") != 1 or value.get("kind") not in {"transient", "permanent"}
                or not isinstance(value.get("first_failure_at"), (int, float))
                or not math.isfinite(value["first_failure_at"])):
            raise ValueError("invalid launcher recovery evidence")
        return value

    def record(self, job, evidence: dict, *, now: float) -> None:
        data = self.store.load()
        values = data.setdefault("launches", {})
        old = values.get(self.key(job))
        if old and old.get("evidence") == evidence:
            return
        count = old["failures"] + 1 if old else 1
        first = old["first_failure_at"] if old else evidence["first_failure_at"]
        delays = (1, 5, 10, 30, 60, *BACKOFF)
        delay = max(delays[min(count - 1, len(delays) - 1)], evidence.get("retry_after") or 0)
        values[self.key(job)] = {"first_failure_at": first, "deadline": first + 86400,
                                "next_attempt_at": now + delay, "failures": count,
                                "state": "waiting" if evidence["kind"] == "transient" else "stopped",
                                "evidence": evidence}
        self.store.save(data)

    def deferred(self, job, *, now: float) -> bool:
        entry = self.store.load().get("launches", {}).get(self.key(job))
        return bool(entry and (entry["state"] != "waiting" or now >= entry["deadline"]
                               or now < entry["next_attempt_at"]))

    def quarantined(self) -> list[dict]:
        return list(self.store.load().get("unobserved_jobs", {}).values())

    def quarantine(self, job, *, seen_running: bool, released_at: float, queued_observations: int) -> None:
        data = self.store.load()
        data.setdefault("unobserved_jobs", {})[self.key(job)] = {
            "job": asdict(job), "seen_running": seen_running,
            "released_at": released_at, "queued_observations": queued_observations,
        }
        self.store.save(data)

    def release_quarantine(self, job) -> None:
        data = self.store.load()
        data.setdefault("unobserved_jobs", {}).pop(self.key(job), None)
        self.store.save(data)


def classify_failure(step: str, log: str, *, failed_at: float) -> Failure | None:
    # Never promote model-service errors or attacker-authored scientific output.
    if MODEL_STEP.search(step):
        return None
    rubric = "rubric review" in step.lower()
    for line in log.splitlines():
        match = re.search(r"RSI_GITHUB_RETRYABLE (\{.*\})", line)
        if match is None or "[36;1m" in line:
            continue
        try:
            marker = json.loads(match[1])
            first = float(marker["first_failure_at"])
            delay = float(marker.get("retry_after") or 0)
            operation = marker["operation"]
            if rubric and operation != "rubric.github_evidence":
                continue
            if marker.get("schema") != 1 or not isinstance(operation, str):
                continue
            if not math.isfinite(first) or not 0 <= first <= failed_at or not math.isfinite(delay) or delay < 0:
                continue
            return Failure(operation[:120], first, failed_at, delay)
        except (ValueError, TypeError, KeyError):
            continue
    if rubric:
        return None
    if step.lower() == "set up job" and re.search(
        r"The job was not acquired by Runner of type hosted even after multiple attempts", log,
        re.IGNORECASE,
    ):
        return Failure("github.runner-unavailable", failed_at, failed_at)
    dependencies = "prepare pinned rsi-harness compiler environment" in step.lower()
    if not dependencies and not re.search(r"(?i)checkout|token|download.*action|set up job|git(hub)?|state|dispatch|discussion|public.*commit", step):
        return None
    if re.search(r"(?i)non.fast.forward|repository not found|bad credentials|resource not accessible|permission denied|authentication failed", log):
        return None
    transient = re.search(
        r"(?i)(?:status\s*[:=]\s*|HTTP[ /]|returned error:\s*)(?:5\d\d|429)\b|"
        r"Failed to create token.*Server Error|could not resolve host|temporary failure in name resolution|"
        r"connection (?:timed out|reset|refused)|connect ETIMEDOUT|ETIMEDOUT|ENOTFOUND|EAI_AGAIN|"
        r"TLS handshake timeout|operation timed out|API rate limit exceeded|secondary rate limit|"
        r"broken pipe|connection error|connection closed|connection aborted|unexpected EOF", log)
    if transient:
        operation = "dependencies.download" if dependencies else "github." + re.sub(r"[^a-z0-9]+", "-", step.lower()).strip("-")
        return Failure(operation, failed_at, failed_at)
    return None


class RecoveryController:
    def __init__(self, store: Store, github):
        self.store, self.github = store, github
        self.cursor = 0

    def tick(self, *, now: float) -> None:
        """One observation and one tracked run per tick; never sleep or loop retries."""
        try:
            if hasattr(self.github, "begin_tick"):
                self.github.begin_tick()
            self._tick(now)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            # Diagnostics deliberately exclude subprocess output and request headers.
            detail = "host authorization/configuration requires operator action" if isinstance(error, RequestFailure) and error.permanent else type(error).__name__
            print(f"GitHub recovery tick deferred ({detail})", file=sys.stderr)

    def _tick(self, now: float) -> None:
        data = self.store.load()
        try:
            discovered = self.github.discover(data["enabled_at"])
        except RequestFailure:
            raise
        except (OSError, RuntimeError, subprocess.SubprocessError):
            discovered = []
        for run in discovered:
            if (run.repository, run.workflow) not in WORKFLOWS:
                continue
            terminal_attempt = data["handled"].get(run.key, 0)
            saved_episode = data["episodes"].get(run.key)
            if saved_episode:
                terminal_attempt = max(terminal_attempt, saved_episode["latest_attempt"])
                if saved_episode["state"] in {"waiting", "requested"}:
                    continue
            if run.attempt <= terminal_attempt:
                continue
            if terminal_attempt or run.created_at >= data["enabled_at"] or run.status in {"queued", "in_progress"}:
                data["tracked"][run.key] = asdict(run)
        self._save(data)
        keys = list(dict.fromkeys([*data["episodes"], *data["tracked"]]))
        keys = [key for key in keys if key in data["tracked"] or
                data["episodes"][key]["state"] in {"waiting", "requested"} or
                any(value != "sent" for value in data["episodes"][key]["notices"].values())]
        if not keys:
            return
        key = keys[self.cursor % len(keys)]
        self.cursor += 1
        self._advance(data, key, now)

    def _save(self, data: dict) -> None:
        # The request gates write host_transport during the tick; never restore an older copy.
        data["host_transport"] = self.store.load().get("host_transport", {})
        self.store.save(data)

    def _missing(self, data: dict, key: str, repository: str) -> None:
        """GitHub answered 404 for this run: it was deleted, or the host lost its repository.

        A deleted run would otherwise be fetched again on every visit for as long as it is
        tracked. Stop tracking it after a repeat, but only once the repository itself is
        confirmed readable: a host that lost the repository sees every run as missing.
        """
        missing = data.setdefault("missing_runs", {})
        missing[key] = missing.get(key, 0) + 1
        if missing[key] >= MISSING_RUN_STRIKES and self.github.repository_visible(repository):
            del missing[key]
            run = data["tracked"].pop(key, None)
            episode = data["episodes"].get(key)
            data["handled"][key] = max(run["attempt"] if run else 0,
                                       episode["latest_attempt"] if episode else 0, data["handled"].get(key, 0))
            if episode:
                episode["state"] = "stopped"
                episode["notices"] = {k: v for k, v in episode["notices"].items() if v == "sent"}
            print(f"GitHub recovery stopped tracking {key}: the run no longer exists", file=sys.stderr)
        self._save(data)

    def _advance(self, data: dict, key: str, now: float) -> None:
        episode = Episode(**data["episodes"][key]) if key in data["episodes"] else None

        def persist():
            if episode is not None:
                data["episodes"][key] = asdict(episode)
            self._save(data)

        if episode and episode.state not in {"waiting", "requested"} and key not in data["tracked"]:
            self._notice(episode, now, persist)
            return
        saved = data["tracked"].get(key)
        repository = episode.repository if episode else saved["repository"]
        current = self.github.get_run(repository, episode.run_id if episode else saved["id"])
        if current is None:
            self._missing(data, key, repository)
            return
        if data.get("missing_runs", {}).pop(key, None) is not None:
            self._save(data)
        if current.key != key:
            raise ValueError("mismatched recovery run")
        if episode and episode.state not in {"waiting", "requested"} and current.attempt <= max(
                episode.latest_attempt, data["handled"].get(key, 0)):
            # Discovery may see a new manual attempt before this endpoint does.
            # Never revive the previously terminal attempt from a stale response.
            self._notice(episode, now, persist)
            return
        if episode and current.attempt > episode.latest_attempt:
            episode.request_attempt = None
            episode.requested_at = None
            episode.state = "waiting"
        if current.status != "completed":
            if episode:
                persist()
                self._notice(episode, now, persist)
            return
        # A hosted runner allocation failure can mark its job cancelled while
        # the run is failure/cancelled. Only explicit allocation evidence may
        # recover a cancelled run; an ordinary cancellation stays terminal.
        cancelled_failure = self.github.failure(current) if current.conclusion == "cancelled" else None
        if current.conclusion != "failure" and not (
            cancelled_failure and cancelled_failure.operation == "github.runner-unavailable"
        ):
            data["tracked"].pop(key, None)
            data["handled"][key] = current.attempt
            if episode:
                episode.latest_attempt = current.attempt
                episode.state = "succeeded" if current.conclusion == "success" else "stopped"
                episode.notices = {k: v for k, v in episode.notices.items() if v == "sent"}
            persist()
            return
        if episode is None or current.attempt > episode.latest_attempt:
            failure = cancelled_failure or self.github.failure(current)
            if failure is None:
                data["tracked"].pop(key, None)
                data["handled"][key] = current.attempt
                if episode:
                    episode.latest_attempt = current.attempt
                    episode.state = "stopped"
                    episode.notices = {k: v for k, v in episode.notices.items() if v == "sent"}
                persist()
                return
            if episode is None:
                episode = Episode(hashlib.sha256(key.encode()).hexdigest()[:24], current.repository,
                                  current.id, current.workflow, current.discussion_number,
                                  failure.operation, failure.first_failure_at,
                                  failure.first_failure_at + 86400, current.attempt, 0, 0, source_repository=current.source_repository)
            episode.latest_attempt = current.attempt
            episode.failures += 1
            delay = max(BACKOFF[min(episode.failures - 1, len(BACKOFF) - 1)], failure.retry_after)
            episode.next_attempt_at = max(now, failure.failed_at) + delay
            episode.operation = failure.operation
            data["tracked"].pop(key, None)
            persist()
        if now >= episode.deadline:
            episode.state = "exhausted"
            episode.notices.setdefault("exhausted", "pending")
            persist()
        elif episode.request_attempt is not None:
            # Require successful same-attempt observations and visibility grace,
            # then back off before retrying an apparently unaccepted request.
            episode.request_observations += 1
            if episode.request_observations >= 2 and now >= episode.requested_at + 120:
                episode.next_attempt_at = max(now, episode.requested_at + BACKOFF[min(episode.request_failures - 1, 3)])
                episode.request_attempt = None
                episode.state = "waiting"
            persist()
            self._notice(episode, now, persist)
            return
        elif now >= episode.next_attempt_at:
            if self.github.superseded(current):
                episode.state = "superseded"
                episode.notices = {k: v for k, v in episode.notices.items() if v == "sent"}
                persist()
                return
            episode.request_attempt = current.attempt
            episode.requested_at = now
            episode.request_observations = 0
            episode.request_failures += 1
            episode.state = "requested"
            persist()
            # API rerun-failed-jobs preserves successful agent jobs on publisher failure.
            try:
                self.github.rerun_failed(current)
            except RequestFailure as error:
                if error.permanent:
                    episode.state = "stopped"
                    persist()
                raise
            return
        self._notice(episode, now, persist)

    def _notice(self, episode: Episode, now: float, persist) -> None:
        if episode.discussion_number is None:
            return
        for status, state in episode.notices.items():
            if state == "sent":
                continue
            if state in {"uncertain", "blocked"}:
                outcome = self.github.notice_state(episode, status)
                if outcome == "success":
                    episode.notices[status] = "sent"
                    persist()
                elif outcome == "permanent":
                    if state != "blocked":
                        print("Recovery notice requires operator action", file=sys.stderr)
                        episode.notices[status] = "blocked"
                        persist()
                    return
                elif state == "blocked":
                    return
                elif outcome in {"missing", "failure", "cancelled"} and now >= episode.notice_requested_at[status] + 600:
                    # The notice workflow also deduplicates the persistent marker.
                    episode.notices[status] = "pending"
                    persist()
                else:
                    return
                if episode.notices[status] == "sent":
                    return
            episode.notices[status] = "uncertain"
            episode.notice_requested_at[status] = now
            persist()
            try:
                self.github.dispatch_notice(episode, status)
            except RequestFailure as error:
                if error.permanent:
                    episode.notices[status] = "blocked"
                    persist()
                raise
            return


def _epoch(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _iso(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class GitHubAdapter:
    """Bounded gh transport: one page per discovery tick, <=10 requests of 5s.

    Requires Actions read/write in Index and Skills. Uses existing host gh auth;
    no App secrets are read by this process. Every POST is exactly one attempt.
    """

    def __init__(self, request_gate=None):
        self.discovery_cursor = 0
        self.discovery_page = 1
        self.remaining = 10
        self.supersession_pages = {}
        self.notice_pages = {}
        self.request_gate = request_gate or HostRequestGate(scope="recovery")

    def begin_tick(self):
        self.remaining = 10

    def _request(self, endpoint: str, *, method: str = "GET", body=None, text=False, missing_ok=False):
        self.request_gate.before()
        if self.remaining <= 0:
            raise RuntimeError("recovery request budget exhausted")
        self.remaining -= 1
        argv = ["gh", "api", "--include"]
        if method != "GET":
            argv += ["--method", method]
        if body is not None:
            argv += ["--input", "-"]
        argv.append(endpoint)
        try:
            result = run_gh(argv, input=json.dumps(body) if body is not None else None,
                            check=False, capture_output=True, text=True, timeout=5)
        except subprocess.TimeoutExpired:
            raise self.request_gate.failure() from None
        status, headers, output = response_parts(result.stdout, paginated=not text)
        if result.returncode:
            match = re.search(r"HTTP (\d{3})", result.stderr)
            status = status or (int(match[1]) if match else None)
            if missing_ok and method == "GET" and status == 404:
                # Missing job logs or deleted runs are absence, not host auth failure.
                self.request_gate.success()
                return None
            raise self.request_gate.failure(status=status, headers=headers, body=output, message=result.stderr)
        self.request_gate.success()
        if text:
            return output
        return json.loads(output) if output.strip() else None

    @staticmethod
    def _run(repository: str, value: dict) -> Run:
        title = value.get("display_title", "")
        discussion = re.search(r"\bDiscussion #([1-9][0-9]*)\b", title)
        if discussion is None:
            # Older supervisors deliberately cannot identify this X-only title:
            # they stop retries and notices instead of routing them to Index.
            # A bare Science number must never become an Index recovery target.
            discussion = re.fullmatch(
                r"Science #([1-9][0-9]*) (?:task|reset|review):[A-Za-z0-9_-]+"
                r" origin:OpenRSI-Foundation/OpenRSI-X", title)
        trigger = re.search(r"\b(task|reset|review):([A-Za-z0-9_-]+)(?: |$)", title)
        if trigger and trigger[1] == "review" and not re.fullmatch(r"[0-9a-f]{64}", trigger[2]):
            trigger = None
        return Run(repository, int(value["id"]), int(value["run_attempt"]),
                   value["path"].split("@", 1)[0].rsplit("/", 1)[-1],
                   value["status"], value["conclusion"], _epoch(value["created_at"]),
                   _epoch(value["updated_at"]), int(discussion[1]) if discussion else None,
                   trigger[2] if trigger else None,
                   "OpenRSI-Foundation/OpenRSI-X" if repository == "OpenRSI-Foundation/OpenRSI-X"
                   or re.search(r"(?:^| )origin:OpenRSI-Foundation/OpenRSI-X(?: |$)", title)
                   else "OpenRSI-Foundation/OpenRSI-Index",
                   trigger[1] if trigger else "task")

    def discover(self, enabled_at: float) -> list[Run]:
        repository, workflow = WORKFLOWS[self.discovery_cursor // 3]
        mode = (None, "in_progress", "queued")[self.discovery_cursor % 3]
        query = f"status={mode}" if mode else f"created=>={_iso(enabled_at)}"
        value = self._request(f"repos/{repository}/actions/workflows/{workflow}/runs?{query}&per_page=100&page={self.discovery_page}")
        rows = value["workflow_runs"]
        if len(rows) == 100:
            self.discovery_page += 1
        else:
            self.discovery_page = 1
            self.discovery_cursor = (self.discovery_cursor + 1) % (len(WORKFLOWS) * 3)
        return [self._run(repository, row) for row in rows]

    def get_run(self, repository: str, run_id: int) -> Run | None:
        """The run, or None when GitHub answers 404 (deleted, or the repository is not visible)."""
        value = self._request(f"repos/{repository}/actions/runs/{run_id}", missing_ok=True)
        return None if value is None else self._run(repository, value)

    def repository_visible(self, repository: str) -> bool:
        # A 404/403 here is a host problem: it raises and pauses recovery instead.
        return self._request(f"repos/{repository}") is not None

    def failure(self, run: Run) -> Failure | None:
        value = self._request(f"repos/{run.repository}/actions/runs/{run.id}/attempts/{run.attempt}/jobs?per_page=100")
        jobs = value["jobs"]
        if len(jobs) >= 100:
            raise RuntimeError("too many recovery jobs")
        failures = []
        for job in jobs:
            cancelled = job.get("conclusion") == "cancelled"
            if job.get("conclusion") != "failure" and not cancelled:
                continue
            if cancelled and job.get("steps"):
                return None
            failed_steps = [s for s in job.get("steps", []) if s.get("conclusion") == "failure"]
            if not failed_steps:
                failed_steps = [{"name":"Set up job", "started_at":job.get("started_at"),
                                 "completed_at":job.get("completed_at")}]
            # Reject known model failures before fetching or interpreting model logs.
            if any(MODEL_STEP.search(s["name"]) for s in failed_steps):
                return None
            log = self._request(f"repos/{run.repository}/actions/jobs/{job['id']}/logs", text=True, missing_ok=True) or ""
            for step in failed_steps:
                end = _epoch(step["completed_at"]) if step.get("completed_at") else run.updated_at
                start = _epoch(step["started_at"]) if step.get("started_at") else run.created_at
                lines = []
                for line in log.splitlines():
                    try:
                        timestamp = _epoch(line.split(" ", 1)[0])
                    except (ValueError, IndexError):
                        continue
                    if start <= timestamp <= end + 1:
                        lines.append(line)
                evidence = classify_failure(step["name"], "\n".join(lines), failed_at=end)
                if evidence is None:
                    # Annotations can carry setup failures with no usable log body.
                    check_url = job.get("check_run_url", "")
                    prefix = f"https://api.github.com/repos/{run.repository}/check-runs/"
                    if not check_url.startswith(prefix) or not check_url[len(prefix):].isdigit():
                        return None
                    annotations = self._request(check_url.removeprefix("https://api.github.com/") + "/annotations?per_page=100")
                    evidence = classify_failure(step["name"], "\n".join(a.get("message", "") for a in annotations), failed_at=end)
                if evidence is None:
                    return None
                if cancelled and evidence.operation != "github.runner-unavailable":
                    return None
                failures.append(evidence)
        if not failures:
            return None
        first = min(failures, key=lambda item: item.first_failure_at)
        return Failure(first.operation, first.first_failure_at,
                       max(f.failed_at for f in failures), max(f.retry_after for f in failures))

    def superseded(self, run: Run) -> bool:
        if run.discussion_number is None:
            # Missing identity prevents checking for a subsequent reset/feedback.
            return True
        targets = list(dict.fromkeys([(run.repository, run.workflow),
                                     ("OpenRSI-Foundation/RSI-Skills", "discussion-task-reset.yml")]))
        index, page = self.supersession_pages.get(run.key, (0, 1))
        while index < len(targets):
            repository, workflow = targets[index]
            value = self._request(f"repos/{repository}/actions/workflows/{workflow}/runs?created=>={_iso(run.created_at)}&per_page=100&page={page}")
            rows = value["workflow_runs"]
            for row in rows:
                other = self._run(repository, row)
                if other.workflow != workflow:
                    continue
                if (other.source_repository == run.source_repository and other.discussion_number == run.discussion_number and other.key != run.key
                        and (other.created_at, other.id) > (run.created_at, run.id)
                        and (not run.trigger_id or other.trigger_id != run.trigger_id)
                        # A new proposal review has not approved a replacement
                        # task. It must not suppress recovery of a generation.
                        and (other.trigger_kind != "review" or run.trigger_kind == "review")
                        and self._effective_trigger(other)):
                    self.supersession_pages.pop(run.key, None)
                    return True
            if len(rows) == 100:
                self.supersession_pages[run.key] = (index, page + 1)
                raise RuntimeError("supersession observation incomplete")
            index, page = index + 1, 1
            self.supersession_pages[run.key] = (index, page)
        self.supersession_pages.pop(run.key, None)
        return False

    def _effective_trigger(self, run: Run) -> bool:
        if run.repository == "OpenRSI-Foundation/RSI-Skills":
            return run.conclusion not in {"cancelled", "skipped"}
        jobs = self._request(f"repos/{run.repository}/actions/runs/{run.id}/attempts/{run.attempt}/jobs?per_page=100")["jobs"]
        wanted = "Dispatch privately" if run.workflow == "discussion-task-dispatch.yml" else "Run rubric review"
        return any(step.get("name") == wanted and step.get("conclusion") == "success"
                   for job in jobs for step in job.get("steps", []))

    def rerun_failed(self, run: Run) -> None:
        self._request(f"repos/{run.repository}/actions/runs/{run.id}/rerun-failed-jobs", method="POST")

    def notice_state(self, episode: Episode, status: str) -> str:
        since = episode.notice_requested_at[status]
        key = (episode.id, status)
        page, observed = self.notice_pages.get(key, (1, "missing"))
        notice_repository = self._notice_repository(episode)
        value = self._request(f"repos/{notice_repository}/actions/workflows/discussion-recovery-notice.yml/runs?created=>={_iso(since)}&per_page=100&page={page}")
        rows = value["workflow_runs"]
        matching = [row for row in rows if row.get("display_title") == f"rsi-recovery:{episode.id}:{status}"]
        if any(row.get("conclusion") == "success" for row in matching):
            self.notice_pages.pop(key, None)
            return "success"
        if any(row.get("status") != "completed" for row in matching):
            observed = "in_progress"
        elif matching and observed == "missing":
            latest = max(matching, key=lambda row: (row.get("run_attempt", 1), row["id"]))
            notice_run = self._run(notice_repository, latest)
            observed = "failure" if notice_run.conclusion == "failure" and self.failure(notice_run) else "permanent"
        if len(rows) == 100:
            self.notice_pages[key] = (page + 1, observed)
            raise RuntimeError("notice observation incomplete")
        self.notice_pages.pop(key, None)
        return observed

    def dispatch_notice(self, episode: Episode, status: str) -> None:
        inputs = {"source_repository": episode.repository, "source_run_id": str(episode.run_id),
                  "discussion_number": str(episode.discussion_number),
                  "episode_id": episode.id, "status": status}
        self._request(f"repos/{self._notice_repository(episode)}/actions/workflows/discussion-recovery-notice.yml/dispatches",
                      method="POST", body={"ref": "main", "inputs": inputs})

    @staticmethod
    def _notice_repository(episode: Episode) -> str:
        # X intake and its notices share the existing private Skills credentials.
        # Keep the established General/Index route and payload unchanged.
        return ("OpenRSI-Foundation/RSI-Skills" if episode.source_repository == "OpenRSI-Foundation/OpenRSI-X"
                else "OpenRSI-Foundation/OpenRSI-Index")
