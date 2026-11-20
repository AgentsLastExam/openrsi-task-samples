"""Stop a harness run cleanly after its Nth scored round (decision 17 b).

What counts as the Nth scored round
-----------------------------------
A score round counts once (1) the harness recorded it as completed
(``submissions/agent-K/report.json`` with status ``completed``) with the
Judge's ``d153 status=complete mode=score`` line in its feedback, (2) the
Judge's own operator run record (``rounds.jsonl``) holds the ``scored``
event of that round (its start plus the interval is the
``next_earliest_utc`` the round printed), and (3) the round is over: the
lease is back in phase ``agent_running`` with Work no longer paused.
Rounds of both run kinds count: ``official`` and ``pilot-fast`` (the
unofficial fast rounds of decision 25 on the mini 50, since decision 30 of
2026-10-09 each item 3 times with the official limits, a 1 h interval,
every pilot rung since decision 28 a), whose complete line says
``reward_is=raw_A`` and ends with ``label=unofficial`` like every line of
such a round (``run.py``). A run record that holds another run kind (the
retired ``pilot`` and ``pilot-raw``) is refused, never counted. Interval
refusals (``not_scored``) never count; a round whose complete line has no
run record event is reported and not counted.

How the run is ended
--------------------
With the harness's own normal end of a run. The RSI Loop stop hook blocks
voluntary exits, so a run ends when its Agent process ends: at the Agent
deadline the runtime sends SIGTERM to the Agent's process group and SIGKILL
10 seconds later (``cluster/bluevela/runtime.py`` ``_run``); the coordinator
then closes the submission service (draining an accepted round), retires
Work's sandboxes, finalizes the artifacts and ends the run as ``completed``
when a round completed (``runtime/coordinator.py``, "exhausting the Agent
budget is the normal end of a run"). The watcher sends the same signals to
the same process group, at a moment when no Judge round runs, and only to a
process it identified unambiguously (``procs.find_agent``). It never
cancels the Slurm job (an interruption: the run would end ``cancelled``),
never writes to the run, the workspace or the agent's home, and only reads
operator side records.

The harness's run option ``max_submissions`` is not the tool for this: it
only refuses further submissions (HTTP 429, ``runtime/submissions.py``)
while the Agent keeps running to its deadline, and it counts every
submission, interval refusals and invalid candidates included.

Where it runs
-------------
The decision needs only shared storage; the signal must be sent on the
run's node. ``watch`` therefore runs anywhere and, unless it already runs
inside the run's job, executes ``stop`` there through the site profile's
remote launcher (``srun --jobid=<run job> --overlap ...``, the same
arguments the harness uses for its own node steps). ``stop`` checks every
condition again before it signals. ``--dry-run`` does all of it except the
signals.

A submission can still slip in between the last check and the signal (a
short window, two file reads and one process read). When the round pauses
Work after the SIGTERM, ``stop`` sends no SIGKILL: the pending SIGTERM ends
the Agent when the harness resumes Work after that round, so such a run
ends after N + 1 rounds, which the ``ended`` line reports (INFERRED from
the signal semantics; not provoked on the cluster).
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import procs
from .common import iso
from .run import RUN_KINDS, Run, lease_summary

KILL_GRACE_SEC = 10.0  # the harness's own wait between SIGTERM and SIGKILL at the Agent deadline
MAIN = Path(__file__).resolve().parent


class WatchError(RuntimeError):
    pass


@dataclass
class Decision:
    """Whether the run may be stopped now, and why."""

    ready: bool
    reason: str
    rounds: dict = field(default_factory=dict)
    lease: dict = field(default_factory=dict)
    ended: str | None = None
    refused: bool = False  # never acts on this run (the run record is of another or an uncounted run kind)

    def as_dict(self) -> dict:
        return {"ready": self.ready, "reason": self.reason, "rounds": self.rounds, "lease": self.lease,
                "ended": self.ended, "refused": self.refused}


def decide(run: Run, after: int, run_kind: str | None = None) -> Decision:
    """The watcher's condition, from operator side records only."""
    ended = run.ended()
    if ended:
        return Decision(False, f"the run already ended ({ended})", ended=ended)
    events = run.run_record_events()
    if events is None:
        return Decision(False, "the Judge's operator run record directory is unknown or missing")
    state = run.rounds()
    summary = state.summary()
    lease = lease_summary(run.lease())
    other = sorted(str(k) for k in state.record_kinds if k not in RUN_KINDS)
    if other:
        return Decision(False, f"the run record holds run kind {other}, which the watcher does not count "
                               f"(only {', '.join(RUN_KINDS)})", summary, lease, refused=True)
    if run_kind and state.record_kinds and state.record_kinds != {run_kind}:
        return Decision(False, f"the run record holds run kind {sorted(state.record_kinds)}, not {run_kind}",
                        summary, lease, refused=True)
    if len(state.scored) < after:
        return Decision(False, f"{len(state.scored)} of {after} scored rounds completed", summary, lease)
    if not lease:
        return Decision(False, "the lease is not readable", summary, lease)
    if lease.get("phase") != "agent_running" or lease.get("paused"):
        return Decision(False, f"a round is in progress (phase {lease.get('phase')}, paused {lease.get('paused')})",
                        summary, lease)
    if lease.get("recovery_required"):
        return Decision(False, "the lease says recovery_required: leave the run to the operator", summary, lease)
    return Decision(True, f"{len(state.scored)} scored rounds completed (target {after}); Work is running",
                    summary, lease)


@dataclass
class StopResult:
    acted: bool
    dry_run: bool
    detail: dict

    def as_dict(self) -> dict:
        return {"acted": self.acted, "dry_run": self.dry_run, **self.detail}


def stop_agent(run: Run, *, dry_run: bool, after: int, run_kind: str | None = None,
               proc_root: Path | str = "/proc", grace: float = KILL_GRACE_SEC,
               killpg: Callable[[int, int], None] | None = None, sleep: Callable[[float], None] = time.sleep,
               clock: Callable[[], float] = time.time) -> StopResult:
    """On the run's node: check again, find the Agent, end it as the deadline does.

    Never raises for a state it cannot act on: the result says why (``error``
    names the kind), so a watcher retries or gives up on its own terms.
    """
    killpg = killpg or os.killpg
    if run.multi_node:
        return StopResult(False, dry_run, {"reason": "multi node runs are not supported (the Agent runs on a "
                                                     "remote worker)", "error": "multi_node"})
    decision = decide(run, after, run_kind)
    if decision.refused:
        return StopResult(False, dry_run, {"reason": decision.reason, "error": "run_kind",
                                           "decision": decision.as_dict()})
    if not decision.ready:
        return StopResult(False, dry_run, {"reason": decision.reason, "decision": decision.as_dict()})
    lease = decision.lease
    engine_pid = lease.get("coordinator_pid")
    if not isinstance(engine_pid, int) or isinstance(engine_pid, bool):
        return StopResult(False, dry_run, {"reason": "the lease names no coordinator pid", "error": "lease"})
    launcher = run.agent_launcher or "claude"
    table = procs.process_table(proc_root)
    try:
        agent, marks = procs.find_agent(table, engine_pid, launcher, run.payload_path, root=proc_root)
    except procs.AgentNotFound as error:
        return StopResult(False, dry_run, {"reason": str(error), "error": "agent_not_found",
                                           "decision": decision.as_dict()})
    if marks["stopped"]:
        return StopResult(False, dry_run, {"reason": "the Agent process group is stopped (a round is starting)",
                                           "agent": marks})
    detail = {"engine_pid": engine_pid, "agent": marks, "pgrp": agent.pgrp, "decision": decision.as_dict(),
              "signals": []}
    if dry_run:
        detail["reason"] = (f"dry run: would send SIGTERM to process group {agent.pgrp}, "
                            f"then SIGKILL after {grace:.0f} s if it is still running")
        return StopResult(False, True, detail)
    # The last check right before the signal: a submission between the two
    # reads pauses Work (state T), and a paused Agent is never signalled.
    again = decide(run, after, run_kind)
    current = procs.read_proc(Path(proc_root), agent.pid)
    if not again.ready or current is None or current.state == "T" or current.pgrp != agent.pgrp:
        return StopResult(False, False, {"reason": "the state changed before the signal: " + again.reason,
                                         "decision": again.as_dict()})
    killpg(agent.pgrp, signal.SIGTERM)
    detail["signals"].append({"signal": "SIGTERM", "utc": iso(clock())})
    waited = 0.0
    while waited < grace and procs.alive(proc_root, agent.pid):
        if _paused(proc_root, agent.pid):
            # A round paused Work right after the signal. A SIGKILL now would
            # kill a paused Agent, which the harness reports as an error when
            # it resumes Work; the pending SIGTERM ends the Agent at resume.
            detail["paused_after_signal"] = True
            detail["reason"] = ("a round paused the Agent right after the SIGTERM; the pending signal ends it when "
                                "the harness resumes Work after that round")
            return StopResult(True, False, detail)
        sleep(0.5)
        waited += 0.5
    if procs.alive(proc_root, agent.pid) and not _paused(proc_root, agent.pid):
        try:
            killpg(agent.pgrp, signal.SIGKILL)
            detail["signals"].append({"signal": "SIGKILL", "utc": iso(clock())})
        except ProcessLookupError:
            pass
    detail["reason"] = "the Agent was ended as at its deadline; the harness now drains, finalizes and ends the run"
    return StopResult(True, False, detail)


def _paused(proc_root: Path | str, pid: int) -> bool:
    current = procs.read_proc(Path(proc_root), pid)
    return current is not None and current.state == "T"


def remote_argv(run: Run, args: list[str]) -> list[str]:
    """``srun --jobid=<run job> <profile remote args>`` running this tool's ``stop`` on the run's node."""
    if not run.job_id:
        raise WatchError("RUN_INFO.json names no run job id")
    scheduler = (run.payload.get("profile") or {}).get("scheduler") or {}
    binary = scheduler.get("remote_binary") or "srun"
    remote = list(scheduler.get("remote_args") or ("--overlap", "--nodes=1", "--ntasks=1", "--export=ALL"))
    if "--overlap" not in remote:
        remote.insert(0, "--overlap")
    return [binary, f"--jobid={run.job_id}", *remote, sys.executable, "-B", str(MAIN), "stop", *args]


def inside_job(run: Run) -> bool:
    return bool(run.job_id) and os.environ.get("SLURM_JOB_ID") == run.job_id


# Exit codes of ``watch`` (and of ``stop`` where they apply).
EXIT_OK = 0            # stopped and finalized, a dry run that found the Agent, or the run ended after the target
EXIT_FAILED = 1        # a dry run or a single attempt that could not act
EXIT_REFUSED = 2       # refused: multi node run, a run record of another run kind, or bad arguments
EXIT_NOT_READY = 3     # --once: the condition does not hold yet
EXIT_FINAL_STATUS = 4  # the run ended, but not as completed
EXIT_TIMEOUT = 5       # the run did not finalize within --final-wait after the signal
EXIT_GAVE_UP = 6       # --max-attempts stop attempts failed
EXIT_SHORT = 7         # the run ended before the target round


class Watcher:
    """Polls the records; when the condition holds, stops the run once."""

    def __init__(self, run: Run, after: int, *, dry_run: bool, run_kind: str | None = None, poll: float = 30.0,
                 mode: str = "auto", log: Callable[[dict], None] | None = None, proc_root: str = "/proc",
                 runner=subprocess.run, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time, final_wait: float = 7200.0, max_attempts: int = 10,
                 killpg: Callable[[int, int], None] | None = None) -> None:
        if after < 1:
            raise WatchError("--after must be at least 1")
        if mode not in ("auto", "local", "remote"):
            raise WatchError("--mode is auto, local or remote")
        self.run, self.after, self.dry_run, self.run_kind = run, after, dry_run, run_kind
        self.poll, self.mode, self.proc_root = poll, mode, proc_root
        self.runner, self.sleep, self.clock, self.final_wait = runner, sleep, clock, final_wait
        self.max_attempts = max(1, int(max_attempts))
        self.killpg = killpg
        self.log = log or (lambda record: print(json.dumps(record, sort_keys=True), flush=True))
        self.last_reason = None
        self.failures = 0

    def emit(self, event: str, **fields) -> None:
        self.log({"utc": iso(self.clock()), "event": event, **fields})

    def stop_args(self) -> list[str]:
        args = ["--run-dir", str(self.run.run_dir), "--after", str(self.after)]
        if self.run.run_record_dir:
            args += ["--run-record", str(self.run.run_record_dir)]
        if self.run.logs_leaf:
            args += ["--logs-leaf", str(self.run.logs_leaf)]
        if self.run_kind:
            args += ["--run-kind", self.run_kind]
        if self.dry_run:
            args.append("--dry-run")
        return args

    def act(self) -> dict:
        mode = self.mode
        if mode == "auto":
            mode = "local" if inside_job(self.run) else "remote"
        if mode == "local":
            try:
                result = stop_agent(self.run, dry_run=self.dry_run, after=self.after, run_kind=self.run_kind,
                                    proc_root=self.proc_root, killpg=self.killpg)
            except OSError as error:
                return {"mode": "local", "acted": False, "dry_run": self.dry_run, "error": "os",
                        "reason": f"{type(error).__name__}: {error}"}
            return {"mode": "local", **result.as_dict()}
        try:
            argv = remote_argv(self.run, self.stop_args())
            done = self.runner(argv, capture_output=True, text=True, timeout=600)
        except (WatchError, OSError, subprocess.SubprocessError) as error:
            return {"mode": "remote", "exit": None, "result": None, "error": f"{type(error).__name__}: {error}"}
        parsed = None
        for line in reversed((done.stdout or "").strip().splitlines()):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                parsed = value
                break
        return {"mode": "remote", "exit": done.returncode, "result": parsed,
                "stderr": (done.stderr or "").strip()[-2000:] or None}

    @staticmethod
    def result_of(outcome: dict) -> dict:
        return outcome if outcome.get("mode") == "local" else (outcome.get("result") or {})

    def watch(self, once: bool = False) -> int:
        self.emit("start", run=self.run.describe(), after=self.after, dry_run=self.dry_run, mode=self.mode,
                  run_kind=self.run_kind)
        if self.run.multi_node:
            self.emit("refused", reason="multi node runs are not supported")
            return EXIT_REFUSED
        while True:
            decision = decide(self.run, self.after, self.run_kind)
            if decision.ended:
                rounds = self.run.rounds().summary()
                self.emit("ended", status=decision.ended, rounds=rounds)
                return EXIT_OK if rounds["completed_scored_rounds"] >= self.after else EXIT_SHORT
            if decision.refused:
                self.emit("refused", **decision.as_dict())
                return EXIT_REFUSED
            if decision.reason != self.last_reason:
                self.emit("waiting" if not decision.ready else "ready", **decision.as_dict())
                self.last_reason = decision.reason
            if decision.ready:
                outcome = self.act()
                self.emit("stop", **outcome)
                result = self.result_of(outcome)
                # A remote step that could not run (srun failed, no JSON line
                # from stop) is a failed attempt like a stop that reports an error.
                failed = bool(result.get("error") or outcome.get("error")
                              or (outcome.get("mode") == "remote" and not outcome.get("result")))
                if self.dry_run:
                    found = bool(result.get("pgrp")) and not failed
                    return EXIT_OK if found else EXIT_FAILED
                if result.get("acted"):
                    return self.await_end(round_running=bool(result.get("paused_after_signal")))
                if failed:
                    self.failures += 1
                    if self.failures >= self.max_attempts:
                        self.emit("gave_up", attempts=self.failures,
                                  reason=result.get("reason") or outcome.get("error") or outcome.get("stderr"))
                        return EXIT_GAVE_UP
                if once:
                    return EXIT_FAILED
            elif once:
                return EXIT_NOT_READY
            self.sleep(self.poll)

    def verifier_timeout(self) -> float:
        """The task's Judge round timeout from the engine payload (0 when unknown)."""
        task = (self.run.payload.get("run_plan") or {}).get("task") or {}
        value = (task.get("verifier") or {}).get("timeout_seconds")
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0

    def await_end(self, round_running: bool = False) -> int:
        """After the signal: wait for the harness to finalize the run (and,
        when a round paused the Agent right after the signal, for that round)."""
        started = self.clock()
        wait = self.final_wait + (self.verifier_timeout() if round_running else 0.0)
        if round_running:
            self.emit("round_running", reason="a round paused the Agent after the signal; waiting for it and the end",
                      wait_sec=wait)
        while self.clock() - started < wait:
            ended = self.run.ended()
            if ended:
                final = self.run.final_result() or {}
                self.emit("ended", status=ended, total_rounds=final.get("total_rounds"),
                          best_score=final.get("best_score"), rounds=self.run.rounds().summary())
                return EXIT_OK if ended == "completed" else EXIT_FINAL_STATUS
            self.sleep(min(self.poll, 15.0))
        self.emit("timeout", reason="the run did not finalize in time; check the job and the lease")
        return EXIT_TIMEOUT
