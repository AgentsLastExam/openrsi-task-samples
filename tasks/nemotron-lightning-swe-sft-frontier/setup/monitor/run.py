"""One harness cluster run as the operator sees it (RSI-Harness ede1e7c).

Everything here is read only and operator side:

* ``<run dir>/RUN_INFO.json``: run id, the run job id, the expected outputs
  (whose parent is the run's log leaf ``<logs>/runs/<run id>/<task id>``),
  written by the cluster adapter (``cluster/bluevela/adapter.py`` ``_manifest``).
* ``<run dir>/control/run.json``: the engine payload (``engine.py``
  ``render_engine_driver`` writes it next to ``run.sh``): the run plan, the
  site profile (Judge binds, Apptainer temp root) and the agent launcher.
* ``<run dir>/leases/<run id>.json``: the coordinator's lease
  (``runtime/recovery.py`` ``ResourceLease``, schema 7): phase, the Work
  pause flag, the coordinator pid, the sandbox journal (``sandbox_envs``),
  the attempt number (``rsi-harness resume`` starts attempt 2 and later;
  a d153 run is never resumed, so attempt 1 is the only one expected) and
  the remote sandbox backend (``sandbox_e2b``, ``sandbox_daytona`` or
  ``sandbox_modal``). Schema 6 leases (harness 6ff60ae) read the same.
* the log leaf: ``started_at``, ``run-plan.json``, ``final_result.json``,
  ``submissions/agent-N/report.json`` and ``test_output.txt`` (a hard link of
  ``feedback/agent-N.log``; ``runtime/artifacts.py``).
* the Judge's operator run record: ``rounds.jsonl`` in the host directory
  that the site profile binds into the Judge alone at ``/run/d153-judge``
  (``tests/judge.py`` ``RunRecord``).

Nothing here reads ``/workspace`` or the agent's home.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .common import iso_ceil, parse_time, read_json, read_jsonl, read_text

# Protocol constants of tests/judge.py (decisions 14, 25 and 28); the tests
# assert they equal the Judge's own values.
RUN_RECORD_TARGET = "/run/d153-judge"
RUN_RECORD_FILE = "rounds.jsonl"
SCORE_INTERVAL_SEC = 8 * 3600
PILOT_FAST_INTERVAL_SEC = 3600  # the unofficial pilot-fast run kind (decision 25)
# The run kinds of a score round the monitor counts. Decision 28 a retired
# the pilot and pilot raw kinds: every pilot rung runs pilot-fast on the mini
# 50 (since decision 30 of 2026-10-09 each item 3 times with the official
# limits), the official run scores the held out subset. Pilot fast rounds report
# raw A and T only (no calibration, no S: the reward is raw A), and every
# public line of such a round ends with the unofficial label. A run record of
# any other kind is refused by the watcher, never counted (``watch.decide``).
RUN_KINDS = ("official", "pilot-fast")
RAW_RUN_KINDS = ("pilot-fast",)
UNOFFICIAL_RUN_KINDS = ("pilot-fast",)
UNOFFICIAL_LABEL = "label=unofficial"
ENGINE_MODULE = "rsi_harness.cluster.bluevela.engine"

NUM = r"-?\d+(?:\.\d+)?"
_KIND = "(" + "|".join(re.escape(k) for k in RUN_KINDS) + ")"
_LABEL = "( " + re.escape(UNOFFICIAL_LABEL) + ")?"
COMPLETE_RE = re.compile(rf"^d153 status=complete mode=score run_kind={_KIND} reward=({NUM})( reward_is=raw_A)?{_LABEL}$")
INTERVAL_RE = re.compile(rf"^d153 interval run_kind={_KIND} interval_sec=(\d+) "
                         rf"next_earliest_utc=(\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}:\d{{2}}:\d{{2}}Z){_LABEL}$")
NOT_SCORED_RE = re.compile(rf"^d153 status=not_scored reason=interval mode=score run_kind={_KIND} "
                           rf"interval_sec=(\d+) earliest_utc=(\S+) wait_sec=(\d+){_LABEL}$")
# Work's check only submission (tests/judge.py CHECK_ONLY_FILE, readiness C3):
# every gate of a round and no score; an invalid candidate prints the usual
# candidate_invalid lines instead.
CHECK_ONLY_RE = re.compile(rf"^d153 status=not_scored reason=check_only mode=score run_kind={_KIND} "
                           rf"candidate=valid manifest_rows=(\d+)(?: environments=(\d+))?{_LABEL}$")
ROUND_RE = re.compile(r"^agent-(\d+)$")


def score_interval(run_kind: str | None) -> int:
    """The scored round interval of a run kind (tests/judge.py ``score_interval``)."""
    return PILOT_FAST_INTERVAL_SEC if run_kind == "pilot-fast" else SCORE_INTERVAL_SEC


TERMINAL = ("completed", "failed", "cancelled", "no_valid_submission")


class RunError(RuntimeError):
    """The run directory does not describe a run this tool can act on."""


@dataclass
class Submission:
    """One harness round (``agent-N``) with its report and feedback lines."""

    round_id: str
    number: int
    report: dict
    lines: list[str]

    @property
    def status(self) -> str | None:
        return self.report.get("status")

    @property
    def score(self) -> float | None:
        value = self.report.get("score")
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    @property
    def submitted_at(self) -> float | None:
        return parse_time(self.report.get("submitted_at"))

    @property
    def runtime(self) -> float | None:
        value = self.report.get("runtime_seconds")
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    @property
    def complete(self) -> tuple[str, float] | None:
        """(run kind, reward) of the Judge's complete line of a score round
        (the reward is raw A in a pilot fast round)."""
        for line in self.lines:
            match = COMPLETE_RE.match(line)
            if match:
                return match.group(1), float(match.group(2))
        return None

    @property
    def interval(self) -> tuple[str, int, str] | None:
        """(run kind, interval seconds, next earliest start) of the round's interval line."""
        for line in self.lines:
            match = INTERVAL_RE.match(line)
            if match:
                return match.group(1), int(match.group(2)), match.group(3)
        return None

    @property
    def next_earliest(self) -> str | None:
        interval = self.interval
        return interval[2] if interval else None

    @property
    def unofficial(self) -> bool:
        """Whether the Judge labeled this round's lines unofficial (a pilot fast round)."""
        return any(line.startswith("d153 ") and line.endswith(" " + UNOFFICIAL_LABEL) for line in self.lines)

    @property
    def not_scored(self) -> bool:
        return any(NOT_SCORED_RE.match(line) for line in self.lines)

    @property
    def check_only(self) -> bool:
        """Work's check only submission whose candidate passed every gate (no score, no interval)."""
        return any(CHECK_ONLY_RE.match(line) for line in self.lines)

    @property
    def judge_lines(self) -> list[str]:
        return [line for line in self.lines if line.startswith(("d153 ", "audit "))]


@dataclass
class ScoredRound:
    """A score round the harness recorded as completed with the Judge's
    complete line, and the run record's ``scored`` event it belongs to."""

    submission: Submission
    event: dict | None

    @property
    def matched(self) -> bool:
        return self.event is not None

    @property
    def run_kind(self) -> str | None:
        complete = self.submission.complete
        return complete[0] if complete else None

    @property
    def raw(self) -> bool:
        """A raw round (pilot fast): the reward is raw A, there is no S."""
        return self.run_kind in RAW_RUN_KINDS


@dataclass
class RoundState:
    scored: list[ScoredRound] = field(default_factory=list)  # completed and matched, in round order
    unmatched: list[Submission] = field(default_factory=list)  # complete line without a run record event
    record_scored: int = 0  # scored events in the run record
    record_not_scored: int = 0
    record_kinds: set = field(default_factory=set)
    submissions: int = 0

    def summary(self) -> dict:
        return {"completed_scored_rounds": len(self.scored), "record_scored": self.record_scored,
                "record_not_scored": self.record_not_scored, "unmatched": [s.round_id for s in self.unmatched],
                "submissions": self.submissions, "run_kinds": sorted(self.record_kinds),
                "rounds": [s.submission.round_id for s in self.scored],
                "raw_rounds": sum(1 for s in self.scored if s.raw),
                "unofficial_rounds": sum(1 for s in self.scored if s.submission.unofficial)}


def _seconds(value) -> int | None:
    return value if type(value) is int and value > 0 else None


def next_earliest_of(event: dict, interval: int | None = None) -> str | None:
    """The event's start plus the interval, rounded up to whole seconds: the
    ``next_earliest_utc`` its round printed. The interval is the one given,
    else the event's own ``interval_sec``, else that of its run kind."""
    started = parse_time(event.get("started"))
    if not started:
        return None
    seconds = interval or _seconds(event.get("interval_sec")) or score_interval(event.get("run_kind"))
    return iso_ceil(started + seconds)


def match_rounds(submissions: list[Submission], events: list[dict]) -> RoundState:
    """Completed score rounds of the harness, each matched to the run record.

    A score round prints, with its score, the earliest start of the next one:
    its own start (the run record's ``started``) plus the interval of its run
    kind (8 h; 1 h for pilot fast rounds; the line names it) rounded up to
    whole seconds. That line ties a harness report to its run record event of
    the same run kind. Official and pilot fast rounds count, raw and
    unofficial rounds included; lines of another kind do not match.
    """
    state = RoundState(submissions=len(submissions))
    scored = [e for e in events if e.get("event") == "scored"]
    state.record_scored = len(scored)
    state.record_not_scored = sum(1 for e in events if e.get("event") == "not_scored")
    state.record_kinds = {e.get("run_kind") for e in events if e.get("run_kind")}
    used: set[int] = set()
    for sub in sorted(submissions, key=lambda s: s.number):
        complete, interval = sub.complete, sub.interval
        if sub.status != "completed" or complete is None:
            continue
        event = None
        if interval is not None and interval[0] == complete[0]:
            kind, seconds, key = interval
            event = next((e for e in scored if id(e) not in used and e.get("run_kind") == kind
                          and next_earliest_of(e, seconds) == key), None)
        if event is None:
            state.unmatched.append(sub)
            continue
        used.add(id(event))
        state.scored.append(ScoredRound(sub, event))
    return state


class Run:
    """A harness run directory and the operator records around it."""

    def __init__(self, run_dir: Path | str, *, run_record: Path | str | None = None,
                 logs_leaf: Path | str | None = None, node_tmp: Path | str | None = None) -> None:
        self.run_dir = Path(run_dir)
        self.info = read_json(self.run_dir / "RUN_INFO.json") or {}
        self.payload = read_json(self.run_dir / "control" / "run.json") or {}
        self.run_id = self.info.get("run_id") or self.payload.get("run_id") or self._lease_run_id()
        plan = self.payload.get("run_plan") or {}
        task = plan.get("task") or {}
        self.task_id = task.get("task_id")
        self.job_id = str(self.info["run_job_id"]) if self.info.get("run_job_id") else None
        self.multi_node = bool(self.info.get("multi_node") or self.payload.get("multi_node"))
        self.agent_launcher = self.payload.get("agent_launcher")
        agent = task.get("agent") or {}
        self.agent_timeout = agent.get("timeout_seconds")
        profile = self.payload.get("profile") or {}
        apptainer = profile.get("apptainer") or {}
        self.apptainer_binary = apptainer.get("binary")
        self.temp_root = Path(apptainer["temp_root"]) if apptainer.get("temp_root") else None
        self.logs_leaf = Path(logs_leaf) if logs_leaf else self._logs_leaf(plan)
        self.run_record_dir = Path(run_record) if run_record else self._run_record(apptainer)
        self.node_tmp = Path(node_tmp) if node_tmp else None
        self.sandbox_grant = plan.get("sandbox") or {}

    # discovery

    def _lease_run_id(self) -> str | None:
        leases = sorted((self.run_dir / "leases").glob("*.json")) if (self.run_dir / "leases").is_dir() else []
        return leases[0].stem if len(leases) == 1 else None

    def _logs_leaf(self, plan: dict) -> Path | None:
        for item in self.info.get("expected_outputs") or []:
            if str(item).endswith("/final_result.json"):
                return Path(item).parent
        logs = (plan.get("paths") or {}).get("logs")
        if logs and self.run_id and self.task_id:
            return Path(logs) / "runs" / self.run_id / self.task_id
        return None

    @staticmethod
    def _run_record(apptainer: dict) -> Path | None:
        for bind in apptainer.get("judge_binds") or []:
            if isinstance(bind, dict) and str(bind.get("target", "")).rstrip("/") == RUN_RECORD_TARGET:
                return Path(bind["source"])
        return None

    @property
    def lease_path(self) -> Path | None:
        return self.run_dir / "leases" / f"{self.run_id}.json" if self.run_id else None

    @property
    def agent_home(self) -> Path:
        return self.run_dir / "agent-home"

    @property
    def workspace(self) -> Path:
        return self.run_dir / "workspace"

    @property
    def payload_path(self) -> Path:
        return self.run_dir / "control" / "run.json"

    def describe(self) -> dict:
        return {"run_dir": str(self.run_dir), "run_id": self.run_id, "task_id": self.task_id, "job_id": self.job_id,
                "logs_leaf": str(self.logs_leaf) if self.logs_leaf else None,
                "run_record": str(self.run_record_dir) if self.run_record_dir else None,
                "lease": str(self.lease_path) if self.lease_path else None, "multi_node": self.multi_node,
                "agent_launcher": self.agent_launcher, "agent_timeout": self.agent_timeout,
                "node_tmp": str(self.node_tmp) if self.node_tmp else None}

    def find_node_tmp(self) -> Path | None:
        """The run's node local scratch (``RSI_HARNESS_NODE_TMP``) on this node.

        The engine driver makes it with ``mktemp -d <temp root>/rsi-harness-engine.XXXXXX``;
        among those owned by this user, the newest one holding ``work`` is taken.
        """
        if self.node_tmp is not None:
            return self.node_tmp
        if self.temp_root is None or not self.temp_root.is_dir():
            return None
        best = None
        uid = os.getuid() if hasattr(os, "getuid") else None
        for candidate in self.temp_root.glob("rsi-harness-engine.*"):
            try:
                info = candidate.stat()
            except OSError:
                continue
            if uid is not None and info.st_uid != uid:
                continue
            if not (candidate / "work").is_dir():
                continue
            if best is None or info.st_mtime > best[0]:
                best = (info.st_mtime, candidate)
        return best[1] if best else None

    # state

    def lease(self) -> dict | None:
        return read_json(self.lease_path) if self.lease_path else None

    def final_result(self) -> dict | None:
        return read_json(self.logs_leaf / "final_result.json") if self.logs_leaf else None

    def started_at(self) -> float | None:
        text = read_text(self.logs_leaf / "started_at") if self.logs_leaf else None
        if not text:
            return None
        for line in text.splitlines()[::-1]:
            value = parse_time(line.strip())
            if value:
                return value
        return None

    def ended(self) -> str | None:
        """The terminal status when the run is over, else None."""
        final = self.final_result()
        if isinstance(final, dict) and final.get("status"):
            return str(final["status"])
        lease = self.lease() or {}
        status = lease.get("status")
        if status in TERMINAL:
            return str(status)
        if lease.get("phase") in TERMINAL:
            return str(lease["phase"])
        return None

    def submissions(self) -> list[Submission]:
        root = self.logs_leaf / "submissions" if self.logs_leaf else None
        if root is None or not root.is_dir():
            return []
        out = []
        for path in root.iterdir():
            match = ROUND_RE.match(path.name)
            if not match or not path.is_dir():
                continue
            report = read_json(path / "report.json")
            if not isinstance(report, dict):
                continue  # written atomically; absent until the round is recorded
            text = read_text(path / "test_output.txt")
            if text is None and self.logs_leaf is not None:
                text = read_text(self.logs_leaf / "feedback" / f"{path.name}.log")
            lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
            out.append(Submission(path.name, int(match.group(1)), report, lines))
        return sorted(out, key=lambda s: s.number)

    def run_record_events(self) -> list[dict] | None:
        """The run record's events; None when its directory is unknown or missing."""
        if self.run_record_dir is None or not self.run_record_dir.is_dir():
            return None
        return read_jsonl(self.run_record_dir / RUN_RECORD_FILE)

    def rounds(self) -> RoundState:
        return match_rounds(self.submissions(), self.run_record_events() or [])


# The lease schema of the bundled harness (runtime/recovery.py ResourceLease)
# and the remote sandbox backends a lease names, one field each.
LEASE_SCHEMA = 7
REMOTE_BACKENDS = ("e2b", "modal", "daytona")


def lease_summary(lease: dict | None) -> dict[str, Any]:
    """Phase, pause flag, Judge round, live sandbox envs per phase, attempt
    and remote backend of a lease."""
    if not isinstance(lease, dict):
        return {}
    work = lease.get("work") or {}
    judge = lease.get("judge") or {}
    envs: dict[str, int] = {}
    for env in lease.get("sandbox_envs") or []:
        if not isinstance(env, dict) or env.get("state") == "removed":
            continue
        phase = ((env.get("owner") or {}).get("phase")) or "unknown"
        envs[phase] = envs.get(phase, 0) + 1
    remote = next((name for name in REMOTE_BACKENDS if lease.get(f"sandbox_{name}") is not None), None)
    attempt = lease.get("attempt", 1)
    return {"phase": lease.get("phase"), "status": lease.get("status"), "paused": bool(work.get("paused")),
            "stopped": bool(work.get("stopped")), "judge_round": judge.get("round_id"),
            "coordinator_pid": lease.get("coordinator_pid"), "recovery_required": bool(lease.get("recovery_required")),
            "envs": envs, "schema": lease.get("schema_version"),
            "attempt": attempt if isinstance(attempt, int) else None, "remote": remote}
