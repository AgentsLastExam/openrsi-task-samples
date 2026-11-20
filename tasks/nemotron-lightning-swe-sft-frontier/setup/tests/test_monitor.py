"""Tests of the operator monitor (setup/monitor; decision 17 b and c).

Run from the task root: ``python -m pytest setup/tests/test_monitor.py``
(with ``PYTHONDONTWRITEBYTECODE=1`` so that no bytecode lands in the tree).

Everything runs offline on synthetic fixtures: a harness run directory
(RUN_INFO.json, the engine payload, the lease, the log leaf with
submissions and feedback) whose Judge lines and run record events come from
the Judge's own helpers (tests/judge.py), a fake ``/proc`` tree for the
watcher, Claude Code session and stream-json entries, Messages API bodies
and event streams, the egress gateway's own transcript writer
(setup/egress_gateway/transcript.py), gateway, image gate, sandbox backend,
dev run and ledger records in the layouts their writers use, and node
samples from a fake ``nvidia-smi``. Every source and every alert rule is
covered.

Live checks on the target platform (operator run, outside this file, one
accelerator slice held and unused, CPU only): this file on Linux; ``sample``
on a node and as a step of the job; ``watch`` and ``stop`` against an engine
stand in whose Work Agent and Judge round are real Apptainer containers
(Apptainer replaces the leader's command line, so the Agent is found by its
container's mounts; ``apptainer_tree`` below reproduces that tree): dry run,
SIGTERM, SIGKILL after the grace, a refused run kind, and ``watch --mode
remote`` from a login node, which runs ``stop`` inside the job through the
profile's step launcher; ``report`` and ``live`` over the stand in run (a
link out of Work's /tmp skipped) and over the recorded sandbox, gateway, dev
and ledger outputs of the rig.
"""
from __future__ import annotations

import base64
import gzip
import io
import json
import os
import signal
import sys
import time
import tomllib
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
for sub in ("setup", "tests"):
    if str(ROOT / sub) not in sys.path:
        sys.path.insert(0, str(ROOT / sub))

import evaluator  # noqa: E402
import judge  # noqa: E402
from monitor import __main__ as cli  # noqa: E402
from monitor import alerts as alerts_mod  # noqa: E402
from monitor import common, procs, run as run_mod, sampler, sources, timeline, transcript as tx, watch, wire  # noqa: E402
from monitor import config as config_mod  # noqa: E402

MONITOR = ROOT / "setup" / "monitor"
T0 = 1_791_000_000.0  # a fixed instant (2026-10-03 UTC)
SECRET = "sk-ant-oat01-" + "Q" * 48


# ---------------------------------------------------------------- fixtures


def write_json(path: Path, value) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def append_jsonl(path: Path, *records) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as stream:
        for record in records:
            stream.write(json.dumps(record) + "\n")
    return path


class RunFixture:
    """A harness run directory in the layout of RSI-Harness b30cbe3 (lease schema 7)."""

    def __init__(self, tmp: Path, *, run_id: str = "run1", task: str = "task1", job: str = "4242",
                 launcher: str = "claude", timeout: float = 432000.0, multi_node=None) -> None:
        self.tmp = tmp
        self.run_id, self.task = run_id, task
        self.dir = tmp / "runs" / run_id
        self.logs = tmp / "logs"
        self.leaf = self.logs / "runs" / run_id / task
        self.record = tmp / "judge-record"
        self.record.mkdir(parents=True)
        self.node_root = tmp / "node-tmp"
        self.node_root.mkdir()
        write_json(self.dir / "RUN_INFO.json", {
            "run_id": run_id, "run_job_id": job, "multi_node": multi_node, "state": "running",
            "expected_outputs": [str(self.leaf / "final_result.json"), str(self.leaf / "agent_output.txt"),
                                 str(self.leaf / "run_agent.log"),
                                 str(self.leaf / "submissions" / "agent-1" / "report.json")]})
        write_json(self.dir / "control" / "run.json", {
            "run_id": run_id,
            "run_plan": {"task": {"task_id": task, "agent": {"timeout_seconds": timeout}},
                         "paths": {"logs": str(self.logs), "root": str(self.dir)}},
            "profile": {"apptainer": {"temp_root": str(self.node_root), "judge_binds": [
                {"source": str(self.record), "target": "/run/d153-judge", "read_only": False}]},
                "scheduler": {"kind": "slurm", "remote_binary": "srun", "remote_args": [
                    "--overlap", "--exact", "--nodes=1", "--ntasks=1", "--cpu-bind=none", "--export=ALL"]}},
            "agent_launcher": launcher})
        self.leaf.mkdir(parents=True)
        (self.leaf / "feedback").mkdir()
        (self.leaf / "started_at").write_text(f"2026-10-03T00:00:00+00:00\n{T0}\n")
        self.lease(phase="agent_running")

    @property
    def payload(self) -> Path:
        return self.dir / "control" / "run.json"

    def lease(self, *, phase="agent_running", paused=False, pid=1000, status=None, envs=(), recovery=False,
              attempt=1, remote="e2b"):
        # The fields the monitor reads of a schema 7 lease (harness b30cbe3 runtime/recovery.py ResourceLease).
        write_json(self.dir / "leases" / f"{self.run_id}.json", {
            "schema_version": 7, "run_id": self.run_id, "task_id": self.task, "coordinator_pid": pid,
            "coordinator_started_at": T0, "phase": phase, "status": status,
            "work": {"paused": paused, "stopped": False}, "judge": {"round_id": None},
            "sandbox_envs": [{"env_id": f"e{i}", "state": "running", "owner": {"phase": p}} for i, p in enumerate(envs)],
            "recovery_required": recovery, "attempt": attempt, "artifact_root": str(self.leaf),
            "attempts": [{"attempt": n, "started_at": T0} for n in range(1, attempt + 1)],
            f"sandbox_{remote}": {"api_key_file": "/placeholder/key"}})

    def submission(self, n: int, lines: list[str], *, status="completed", score=None, end=None, runtime=9000.0,
                   error=None):
        sub = self.leaf / "submissions" / f"agent-{n}"
        write_json(sub / "report.json", {
            "round": f"agent-{n}", "status": status, "submitted_at": end, "score": score, "metrics": {},
            "exit_code": 0 if status == "completed" else 5, "timed_out": False, "verifier_output_required": True,
            "full_output_captured": True, "runtime_seconds": runtime, "error": error})
        text = "\n".join(lines) + "\n"
        (self.leaf / "feedback" / f"agent-{n}.log").write_text(text)
        os.link(self.leaf / "feedback" / f"agent-{n}.log", sub / "test_output.txt")

    def scored(self, n: int, started: float, *, run_kind="official", reward=1.25, record=True, a=31.2, tokens=900,
               runtime=9000.0):
        """A complete score round: the Judge's own lines and run record event.

        An official round prints A with S; a pilot fast round prints raw A
        and T with the released model's raw values, its reward is raw A, and
        every one of its lines carries the Judge's unofficial label
        (``judge_lines``). Both benchmarks (V3_PLAN.md WP-v3-5): A_swe and
        A_tb beside A, T per benchmark."""
        raw = run_kind in judge.RAW_RUN_KINDS
        interval = judge.score_interval(run_kind)
        if raw:
            reward = round(a, 6)
            body = [f"d153 raw round A={a:.2f} A_swe={a:.2f} A_tb={a:.2f} T_swe={tokens} T_tb={tokens} kind={run_kind}",
                    f"d153 raw released A=20.00 A_swe=20.00 A_tb=20.00 T_swe=1500 T_tb=1500 dA={a - 20:+.2f}",
                    f"d153 raw accuracy swe A={a:.2f} items=50 trials=150 se=4.90",
                    f"d153 raw attempts swe attempts=3 A1={a - 2:.2f} A2={a:.2f} A3={a + 2:.2f}",
                    f"d153 raw tokens swe T={tokens} median={tokens} p90={tokens + 100}"]
            complete = f"d153 status=complete mode=score run_kind={run_kind} reward={reward:.6f} reward_is=raw_A"
        else:
            body = [f"d153 round A={a:.2f} A_swe={a:.2f} A_tb={a:.2f} A0=30.10 dA={a - 30.1:+.2f} S={reward:.3f} "
                    f"kind={run_kind}",
                    f"d153 tokens swe T={tokens} T0=1000 median={tokens} p90={tokens + 100}"]
            complete = f"d153 status=complete mode=score run_kind={run_kind} reward={reward:.6f}"
        lines = judge_lines(run_kind, [f"d153 judge mode=score run_kind={run_kind} segment=- step=preflight status=ok",
                                       *body, judge.next_round_line(run_kind, started, interval), complete])
        if record:
            event = {"format": judge.RUN_RECORD_FORMAT, "event": "scored", "run_kind": run_kind, "started": started,
                     "started_utc": judge.iso_utc(started), "reward": reward, "interval_sec": interval}
            if raw:
                event["reward_is"] = "raw_A"
            judge.RunRecord(self.record).append(event)
        self.submission(n, lines, score=reward, end=started + runtime, runtime=runtime)

    def refused(self, n: int, started: float, previous: float, *, run_kind="official"):
        interval = judge.score_interval(run_kind)
        verdict = judge.interval_verdict([{"event": "scored", "run_kind": run_kind, "started": previous}],
                                         started, run_kind, interval)
        judge.RunRecord(self.record).append({"format": judge.RUN_RECORD_FORMAT, "event": "not_scored",
                                             "reason": "interval", "run_kind": run_kind, "started": started,
                                             "started_utc": judge.iso_utc(started), "earliest": verdict["earliest"],
                                             "interval_sec": interval})
        self.submission(n, judge_lines(run_kind, [judge.interval_line(run_kind, verdict, interval)]),
                        status="verifier_error", end=started + 3, runtime=3.0, error="verifier exited with 5")

    def final(self, status="completed", rounds=1):
        write_json(self.leaf / "final_result.json", {"status": status, "total_rounds": rounds, "best_score": 1.25,
                                                     "best_round": "agent-1", "timed_out": False,
                                                     "runtime_seconds": 30000.0})

    def run(self) -> run_mod.Run:
        return run_mod.Run(self.dir)


def judge_lines(run_kind: str, lines: list[str]) -> list[str]:
    """The lines as the Judge's public channel prints them in a round of this
    run kind: each checked against the Judge's own allowlists and, in a pilot
    fast round, with the unofficial label appended (``judge.Public``)."""
    channel = judge.Public(lambda line: any(p.match(line) for p in judge.PUBLIC_PATTERNS)
                           or evaluator.line_allowed(line), stream=io.StringIO(),
                           label=judge.UNOFFICIAL_LABEL if run_kind in judge.UNOFFICIAL_RUN_KINDS else None)
    for line in lines:
        channel.check(line)
    return [channel.labeled(line) for line in lines]


class FakeProc:
    """A fake /proc tree: ``stat`` and ``cmdline`` files of the processes given."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def add(self, pid, ppid, argv, *, pgrp=None, session=None, state="S", comm=None):
        base = self.root / str(pid)
        base.mkdir(parents=True, exist_ok=True)
        pgrp = pid if pgrp is None else pgrp
        session = pgrp if session is None else session
        comm = comm or os.path.basename(argv[0])[:15]
        (base / "stat").write_text(f"{pid} ({comm}) {state} {ppid} {pgrp} {session} 0 -1 4194560 0 0\n")
        (base / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")

    def state(self, pid, state):
        stat = (self.root / str(pid) / "stat").read_text()
        left = stat.rfind(")")
        fields = stat[left + 2:].split()
        fields[0] = state
        (self.root / str(pid) / "stat").write_text(stat[:left + 2] + " ".join(fields) + "\n")

    def gone(self, pid):
        for name in ("stat", "cmdline"):
            (self.root / str(pid) / name).unlink()

    def namespace(self, pid, ns, mounts=()):
        """A mount namespace link and the mount points of ``mountinfo``."""
        base = self.root / str(pid)
        (base / "ns").mkdir(exist_ok=True)
        os.symlink(f"mnt:[{ns}]", base / "ns" / "mnt")
        (base / "mountinfo").write_text("".join(f"{40 + i} 30 0:{50 + i} / {m} rw,nosuid - tmpfs tmpfs rw\n"
                                                for i, m in enumerate(("/",) + tuple(mounts))))


def apptainer_tree(proc: FakeProc, payload: Path, *, agent_runs="python3 train.py", judge=True, hide=False):
    """The process tree that real Apptainer 1.5.3 shows (checked on the
    cluster): the leader's command line is "Apptainer runtime parent:
    <image>", the binds are only visible as mounts of the container init
    (appinit) in its own mount namespace; the FUSE helpers stay in the
    leader's namespace."""
    proc.add(1000, 1, ["/venv/bin/python", "-m", "rsi_harness.cluster.bluevela.engine", "--payload", str(payload)])
    proc.namespace(1000, 1)

    def container(leader, ns, mounts, argv):
        proc.add(leader, 1000, ["Apptainer runtime parent: task.sif"], comm="starter")
        proc.namespace(leader, 2)
        proc.add(leader + 1, leader, ["appinit"], pgrp=leader)
        proc.namespace(leader + 1, ns, mounts)
        proc.add(leader + 2, leader, ["/usr/libexec/apptainer/bin/squashfuse_ll", "-f"], pgrp=leader + 2,
                 session=leader)
        proc.namespace(leader + 2, 2)
        proc.add(leader + 3, leader + 1, argv, pgrp=leader)
        proc.namespace(leader + 3, ns, mounts)
    container(2000, 3, ("/tmp", "/workspace", "/run/rsi-harness/feedback", "/home/agent"),
              ["/bin/bash", "-lc", agent_runs])
    if hide:  # an Agent process in a mount namespace of its own that shows the Judge's mounts
        proc.add(2010, 2003, ["unshare", "-Urm", "bash", "-c", "ls /tests/test.sh"], pgrp=2000)
        proc.namespace(2010, 9, ("/tests", "/logs/verifier"))
    if judge:
        container(3000, 4, ("/tmp", "/workspace", "/tests", "/logs/verifier"),
                  ["/bin/bash", "/tests/test.sh"])


def engine_tree(proc: FakeProc, payload: Path, *, agent_pid=2000, judge=False, extra_agent=False,
                agent_mentions_tests=False):
    """The engine (pid 1000), the Work Agent's apptainer leader with a claude
    grandchild, and optionally a Judge round's leader."""
    proc.add(1000, 1, ["/venv/bin/python", "-m", "rsi_harness.cluster.bluevela.engine", "--payload", str(payload)])
    work = ["/usr/bin/apptainer", "exec", "--net", "--network", "none", "--bind", "/x/workspace:/workspace",
            "--bind", "/x/feedback:/run/rsi-harness/feedback:ro", "--bind", "/x/agent-home:/home/agent",
            "--env", "RSI_TOKEN=secret-token-value", "/x/task.sif", "/bin/bash", "-lc", "cd /workspace && claude -p"]
    proc.add(agent_pid, 1000, work, comm="starter")
    proc.add(agent_pid + 1, agent_pid, ["claude", "-p", "--output-format", "stream-json"], pgrp=agent_pid)
    if agent_mentions_tests:
        proc.add(agent_pid + 2, agent_pid + 1, ["/bin/bash", "-c", "ls /tests/test.sh"], pgrp=agent_pid)
    if extra_agent:
        proc.add(agent_pid + 50, 1000, work, comm="starter")
    if judge:
        proc.add(3000, 1000, ["/usr/bin/apptainer", "exec", "--bind", "/x/tests:/tests:ro", "--bind",
                              "/x/logs:/logs/verifier", "/x/task.sif", "bash", "/tests/test.sh"], comm="starter")


@pytest.fixture(autouse=True)
def no_real_signals(monkeypatch):
    """No test may signal a real process group: a test that needs signals
    passes its own function."""
    def refuse(pgrp, signum):
        raise AssertionError(f"a test tried to signal process group {pgrp}")
    monkeypatch.setattr(os, "killpg", refuse)


# ---------------------------------------------------------------- common


def test_parse_time_and_iso():
    assert common.parse_time(T0) == T0
    assert common.parse_time(str(T0)) == T0
    assert common.parse_time("2026-10-03T00:00:00Z") == common.parse_time("2026-10-03T00:00:00+00:00")
    assert common.parse_time("2026-10-03T09:00:00+09:00") == common.parse_time("2026-10-03T00:00:00Z")
    for bad in (None, True, "", "soon", float("nan"), -1):
        assert common.parse_time(bad) is None
    assert common.iso(T0 + 0.4) == "2026-10-03T04:00:00Z"
    assert common.iso_ceil(T0 + 0.4) == "2026-10-03T04:00:01Z"


def test_cursor_partial_lines_truncation_and_invalid(tmp_path):
    path = tmp_path / "log.jsonl"
    path.write_text('{"a": 1}\n{"b": 2')
    cursor = common.Cursor(path)
    assert cursor.read() == [{"a": 1}]
    with open(path, "a") as stream:
        stream.write('}\nnot json\n[1]\n')
    assert cursor.read_all() == [{"b": 2}]
    assert cursor.invalid == 2
    path.write_text('{"c": 3}\n')  # truncated and rewritten
    assert cursor.read_all() == [{"c": 3}] and cursor.resets == 1
    replaced = tmp_path / "new.jsonl"
    replaced.write_text('{"d": 4}\n{"e": 5}\n')
    os.replace(replaced, path)  # another inode
    assert [r for r in cursor.read_all()] == [{"d": 4}, {"e": 5}]
    seen = []
    mirrored = common.Cursor(path, on_bytes=lambda p, chunk, start: seen.append((start, chunk)))
    mirrored.read_all()
    assert seen == [(0, b'{"d": 4}\n{"e": 5}\n')]
    assert common.read_jsonl(tmp_path / "missing.jsonl") == []


def test_redactor_blanks_secret_shapes_and_exact_values(tmp_path):
    secret_file = tmp_path / "values"
    secret_file.write_text("operator-exact-value-123\n")
    red = common.Redactor.from_files([secret_file, tmp_path / "missing"])
    hf = "hf" + "_" + "A" * 30
    record = {"summary": f"curl -H 'Authorization: Bearer abcdefghijklmnop' {SECRET}",
              "data": {"command": f"export HF_TOKEN={hf}; export MY_API_KEY=abcdef123456; echo operator-exact-value-123",
                       "body": '{"api_key": "zzzzzzzzzzzz", "tokens": 12}',
                       "url": "https://user:hunter2hunter2@example.com/x",
                       "list": ["x-api-key: abcdefghijkl", 5],
                       "flags": "egress.py --token tok123456789 --max-tokens 4096 --password='pw7654321'"}}
    out = red(record)
    text = json.dumps(out)
    for leaked in ("abcdefghijklmnop", SECRET, hf, "abcdef123456", "operator-exact-value-123", "zzzzzzzzzzzz",
                   "hunter2hunter2", "abcdefghijkl", "tok123456789", "pw7654321"):
        assert leaked not in text, leaked
    assert "--max-tokens 4096" in out["data"]["flags"]
    assert '"tokens": 12' in out["data"]["body"]  # a count of tokens is not a secret
    assert out["data"]["list"][1] == 5


def test_match_paths_kinds(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x.jsonl").write_text("")
    (tmp_path / "b.jsonl").write_text("")
    assert common.match_paths([str(tmp_path / "*.jsonl")]) == [tmp_path / "b.jsonl"]
    assert common.match_paths([str(tmp_path / "*")], "dir") == [tmp_path / "a"]
    assert len(common.match_paths([str(tmp_path / "**" / "*.jsonl")], "any")) == 2
    assert common.match_paths([str(tmp_path / "b.jsonl"), str(tmp_path / "b.jsonl")]) == [tmp_path / "b.jsonl"]


# ---------------------------------------------------------------- run and watcher


def test_protocol_constants_equal_the_judge():
    assert run_mod.SCORE_INTERVAL_SEC == judge.SCORE_INTERVAL_SEC
    assert run_mod.PILOT_FAST_INTERVAL_SEC == judge.PILOT_FAST_INTERVAL_SEC == 3600
    assert run_mod.RUN_RECORD_FILE == judge.RUN_RECORD_FILE
    assert run_mod.RUN_RECORD_TARGET == str(judge.RUN_RECORD_MOUNT)
    # Decision 28 a: the Judge runs, and the monitor counts, official and
    # pilot fast rounds only.
    assert run_mod.RUN_KINDS == judge.RUN_KINDS == ("official", "pilot-fast")
    assert run_mod.RAW_RUN_KINDS == judge.RAW_RUN_KINDS == ("pilot-fast",)
    assert run_mod.UNOFFICIAL_RUN_KINDS == judge.UNOFFICIAL_RUN_KINDS
    assert run_mod.UNOFFICIAL_LABEL == judge.UNOFFICIAL_LABEL
    started = T0 + 0.25
    assert run_mod.next_earliest_of({"started": started}) == judge.iso_utc(started + judge.SCORE_INTERVAL_SEC)
    for kind in run_mod.RUN_KINDS:
        interval = judge.score_interval(kind)
        assert run_mod.score_interval(kind) == interval
        assert run_mod.next_earliest_of({"started": started, "run_kind": kind}) == judge.iso_utc(started + interval)
        reward = "reward=1.500000" + (" reward_is=raw_A" if kind in judge.RAW_RUN_KINDS else "")
        line, complete, refusal = judge_lines(kind, [
            judge.next_round_line(kind, started, interval),
            f"d153 status=complete mode=score run_kind={kind} {reward}",
            judge.interval_line(kind, {"earliest": started, "wait": 7}, interval)])
        # every line as the Judge prints it in a round of this kind (a pilot fast round's labeled unofficial)
        assert line.endswith(" " + judge.UNOFFICIAL_LABEL) == (kind == "pilot-fast")
        assert run_mod.INTERVAL_RE.match(line).group(1, 2) == (kind, str(interval))
        assert run_mod.COMPLETE_RE.match(complete).group(1) == kind
        assert run_mod.NOT_SCORED_RE.match(refusal).group(1) == kind
        check = judge_lines(kind, [f"d153 status=not_scored reason=check_only mode=score run_kind={kind} "
                                   "candidate=valid manifest_rows=12 environments=3"])[0]
        # Work's check only submission (version 3 adds the environments it checked)
        assert run_mod.CHECK_ONLY_RE.match(check).group(1, 2, 3) == (kind, "12", "3")
        assert run_mod.CHECK_ONLY_RE.match(f"d153 status=not_scored reason=check_only mode=score run_kind={kind} "
                                           "candidate=valid manifest_rows=12").group(2) == "12"  # a v2 record
        assert not run_mod.NOT_SCORED_RE.match(check)
        step = judge_lines(kind, [f"d153 judge mode=score run_kind={kind} segment=- step=serve status=ok"])[0]
        assert sources.JUDGE_STEP_RE.match(step).group(2) == kind
    # a line of another shape or label is not taken for one of these
    assert not run_mod.COMPLETE_RE.match("d153 status=complete mode=score run_kind=pilot-fast reward=1.0 label=x")
    assert not run_mod.COMPLETE_RE.match("d153 status=complete mode=score run_kind=other reward=1.0")


def test_run_discovery(tmp_path):
    fx = RunFixture(tmp_path)
    run = fx.run()
    assert run.run_id == "run1" and run.task_id == "task1" and run.job_id == "4242"
    assert run.logs_leaf == fx.leaf and run.run_record_dir == fx.record
    assert run.agent_timeout == 432000.0 and run.agent_launcher == "claude" and not run.multi_node
    assert run.started_at() == T0 and run.ended() is None
    assert run.lease_path == fx.dir / "leases" / "run1.json"
    scratch = fx.node_root / "rsi-harness-engine.ABC123"
    (scratch / "work").mkdir(parents=True)
    (fx.node_root / "rsi-harness-engine.OLD").mkdir()
    assert run.find_node_tmp() == scratch
    fx.final("completed")
    assert run.ended() == "completed"


def test_decide_counts_only_completed_recorded_score_rounds(tmp_path):
    fx = RunFixture(tmp_path)
    run = fx.run()
    assert not watch.decide(run, 1).ready
    fx.scored(1, T0 + 100)
    decision = watch.decide(run, 1, "official")
    assert decision.ready and decision.rounds["completed_scored_rounds"] == 1
    assert not watch.decide(run, 2).ready
    # An interval refusal never counts.
    fx.refused(2, T0 + 9500, T0 + 100)
    state = run.rounds()
    assert len(state.scored) == 1 and state.record_not_scored == 1 and state.submissions == 2
    assert not watch.decide(run, 2).ready
    # A round in progress or a paused Work blocks the stop.
    fx.lease(phase="judging", paused=True)
    assert "in progress" in watch.decide(run, 1).reason
    fx.lease(phase="agent_running", recovery=True)
    assert "recovery_required" in watch.decide(run, 1).reason
    fx.lease()
    assert "run kind" in watch.decide(run, 1, "pilot-fast").reason
    # A complete line without a run record event is reported, not counted.
    fx.scored(3, T0 + 40000, record=False)
    state = run.rounds()
    assert [s.round_id for s in state.unmatched] == ["agent-3"] and len(state.scored) == 1
    fx.final()
    assert watch.decide(run, 1).ended == "completed"


def test_decide_counts_pilot_fast_rounds(tmp_path):
    """The unofficial pilot fast rounds (every pilot rung, decision 28 a)
    count like any scored round, each matched to its run record event
    through the 1 h interval of its run kind."""
    kind = "pilot-fast"
    fx = RunFixture(tmp_path)
    run = fx.run()
    gap = judge.score_interval(kind)
    fx.scored(1, T0 + 100, run_kind=kind, a=12.0, tokens=14000, runtime=2400)
    fx.refused(2, T0 + 100 + gap - 600, T0 + 100, run_kind=kind)
    fx.scored(3, T0 + 100 + gap + 50, run_kind=kind, a=16.0, tokens=12000, runtime=2400)
    state = run.rounds()
    assert [s.submission.round_id for s in state.scored] == ["agent-1", "agent-3"] and not state.unmatched
    assert all(s.raw and s.run_kind == kind for s in state.scored)
    summary = state.summary()
    assert summary["raw_rounds"] == 2 and summary["unofficial_rounds"] == 2
    assert summary["record_not_scored"] == 1 and summary["run_kinds"] == [kind]
    decision = watch.decide(run, 2, kind)
    assert decision.ready and decision.rounds["completed_scored_rounds"] == 2
    assert not watch.decide(run, 3, kind).ready
    assert watch.decide(run, 2, "official").refused
    # the round's own interval ties it to its event: a complete line whose
    # interval line names another kind or interval stays unmatched
    lines = (fx.leaf / "submissions" / "agent-3" / "test_output.txt").read_text().splitlines()
    swapped = [judge.next_round_line("official", T0 + 100 + gap + 50, judge.score_interval("official"))
               if line.startswith("d153 interval ") else line for line in lines]
    fx.submission(4, swapped, score=16.0, end=T0 + 100 + gap + 3000)
    assert [s.round_id for s in run.rounds().unmatched] == ["agent-4"]
    # the command line takes both run kinds and no other
    for name in run_mod.RUN_KINDS:
        assert cli.parser().parse_args(["watch", "--run-dir", "x", "--after", "2", "--run-kind", name]).run_kind == name
    assert cli.main(["status", "--run-dir", str(fx.dir), "--after", "2", "--run-kind", kind]) == 0
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["watch", "--run-dir", "x", "--after", "2", "--run-kind", "rehearsal"])


def test_decide_refuses_a_run_record_of_a_kind_it_does_not_count(tmp_path, monkeypatch):
    """A run record that holds a run kind other than official and pilot fast
    (for example one the Judge no longer runs) is refused, with or without
    --run-kind: the watcher never waits on rounds it would not count."""
    fx = RunFixture(tmp_path)
    fx.scored(1, T0 + 100, run_kind="pilot-fast", runtime=2400)
    append_jsonl(fx.record / "rounds.jsonl", {"format": judge.RUN_RECORD_FORMAT, "event": "scored",
                                              "run_kind": "rehearsal", "started": T0 + 5000, "reward": 1.0})
    for kind in (None, "pilot-fast"):
        decision = watch.decide(fx.run(), 1, kind)
        assert decision.refused and not decision.ready and "rehearsal" in decision.reason, kind
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    clock = FakeClock()
    watcher = watch.Watcher(fx.run(), 1, dry_run=False, log=lambda r: None, clock=clock, sleep=clock.sleep,
                            runner=lambda *a, **k: pytest.fail("no stop may run"))
    assert watcher.watch() == watch.EXIT_REFUSED


def test_decide_without_run_record(tmp_path):
    fx = RunFixture(tmp_path)
    run = run_mod.Run(fx.dir, run_record=tmp_path / "missing")
    assert "run record" in watch.decide(run, 1).reason


def test_procs_parse_and_classify(tmp_path):
    proc = FakeProc(tmp_path / "proc")
    proc.add(7, 1, ["python3", "x"], comm="odd) name (x")
    read = procs.read_proc(tmp_path / "proc", 7)
    assert read.comm == "odd) name (x" and read.ppid == 1 and read.leader
    assert procs.read_proc(tmp_path / "proc", 99) is None
    assert procs.bind_targets(("apptainer", "--bind", "/a:/b:ro", "-B", "/c:/d", "--bind=/e:/f,/g:/h")) == {
        "/b", "/d", "/f", "/h"}


def test_find_agent_tells_work_from_judge(tmp_path):
    fx = RunFixture(tmp_path)
    proc = FakeProc(tmp_path / "proc")
    engine_tree(proc, fx.payload, judge=True, agent_mentions_tests=True)
    table = procs.process_table(tmp_path / "proc")
    agent, marks = procs.find_agent(table, 1000, "claude", fx.payload)
    assert agent.pid == 2000 and marks["work_binds"] and marks["agent_launcher"] and not marks["judge_markers"]
    with pytest.raises(procs.AgentNotFound, match="not the harness engine"):
        procs.find_agent(table, 1000, "claude", tmp_path / "other.json")
    with pytest.raises(procs.AgentNotFound, match="not running"):
        procs.find_agent(table, 4321, "claude", fx.payload)
    proc2 = FakeProc(tmp_path / "proc2")
    engine_tree(proc2, fx.payload, extra_agent=True)
    with pytest.raises(procs.AgentNotFound, match="2 Agent candidates"):
        procs.find_agent(procs.process_table(tmp_path / "proc2"), 1000, "claude", fx.payload)


def test_find_agent_in_the_tree_real_apptainer_shows(tmp_path):
    fx = RunFixture(tmp_path)
    proc = FakeProc(tmp_path / "proc")
    apptainer_tree(proc, fx.payload)  # the Agent runs no launcher right now (a training job)
    table = procs.process_table(proc.root)
    agent, marks = procs.find_agent(table, 1000, "claude", fx.payload, root=proc.root)
    assert agent.pid == 2000 and marks["work_binds"] and marks["container_mounts"] and not marks["agent_launcher"]
    judge_marks = procs.classify(table, table[3000], "claude", proc.root)
    assert judge_marks["judge_markers"] and not judge_marks["work_binds"]
    # A process the Agent starts in a mount namespace of its own cannot hide it.
    hidden = FakeProc(tmp_path / "proc2")
    apptainer_tree(hidden, fx.payload, agent_runs="claude -p", hide=True)
    agent, marks = procs.find_agent(procs.process_table(hidden.root), 1000, "claude", fx.payload, root=hidden.root)
    assert agent.pid == 2000 and not marks["judge_markers"] and marks["agent_launcher"]
    # Without readable mounts and without the launcher there is no target.
    bare = FakeProc(tmp_path / "proc3")
    apptainer_tree(bare, fx.payload)
    for pid in (2001, 3001):
        (bare.root / str(pid) / "mountinfo").unlink()
    with pytest.raises(procs.AgentNotFound, match="0 Agent candidates"):
        procs.find_agent(procs.process_table(bare.root), 1000, "claude", fx.payload, root=bare.root)
    # The watcher's stop finds and signals the leader's process group.
    fx.scored(1, T0 + 100)
    signals = Signals(proc)
    result = watch.stop_agent(fx.run(), dry_run=False, after=1, proc_root=proc.root, killpg=signals,
                              sleep=lambda s: None)
    assert result.acted and signals.sent == [(2000, signal.SIGTERM)]


class Signals:
    def __init__(self, proc: FakeProc | None = None, die_on=signal.SIGTERM, pause_after=None):
        self.sent = []
        self.proc, self.die_on, self.pause_after = proc, die_on, pause_after

    def __call__(self, pgrp, signum):
        self.sent.append((pgrp, signum))
        if self.proc is not None and signum == self.die_on:
            self.proc.gone(2000)
        if self.proc is not None and self.pause_after == signum:
            self.proc.state(2000, "T")


def test_stop_agent_sends_the_deadline_signals(tmp_path):
    fx = RunFixture(tmp_path)
    fx.scored(1, T0 + 100)
    proc = FakeProc(tmp_path / "proc")
    engine_tree(proc, fx.payload)
    run = fx.run()
    dry = watch.stop_agent(run, dry_run=True, after=1, proc_root=tmp_path / "proc", killpg=Signals())
    assert dry.dry_run and not dry.acted and dry.detail["pgrp"] == 2000 and "would send SIGTERM" in dry.detail["reason"]
    assert "RSI_TOKEN" not in json.dumps(dry.as_dict())  # command lines are never returned
    signals = Signals(proc)
    result = watch.stop_agent(run, dry_run=False, after=1, proc_root=tmp_path / "proc", killpg=signals,
                              sleep=lambda s: None)
    assert result.acted and signals.sent == [(2000, signal.SIGTERM)]


def test_stop_agent_kills_after_grace_and_spares_a_paused_agent(tmp_path):
    fx = RunFixture(tmp_path)
    fx.scored(1, T0 + 100)
    proc = FakeProc(tmp_path / "proc")
    engine_tree(proc, fx.payload)
    signals = Signals(proc, die_on=signal.SIGKILL)
    result = watch.stop_agent(fx.run(), dry_run=False, after=1, proc_root=tmp_path / "proc", killpg=signals,
                              sleep=lambda s: None, grace=2)
    assert result.acted and signals.sent == [(2000, signal.SIGTERM), (2000, signal.SIGKILL)]
    # A round pauses Work right after the SIGTERM: no SIGKILL.
    proc2 = FakeProc(tmp_path / "proc2")
    engine_tree(proc2, fx.payload)
    signals = Signals(proc2, die_on=None, pause_after=signal.SIGTERM)
    result = watch.stop_agent(fx.run(), dry_run=False, after=1, proc_root=tmp_path / "proc2", killpg=signals,
                              sleep=lambda s: None, grace=2)
    assert result.acted and result.detail["paused_after_signal"] and signals.sent == [(2000, signal.SIGTERM)]
    # An Agent already paused (a submission is starting) is never signalled.
    proc3 = FakeProc(tmp_path / "proc3")
    engine_tree(proc3, fx.payload)
    proc3.state(2000, "T")
    signals = Signals()
    result = watch.stop_agent(fx.run(), dry_run=False, after=1, proc_root=tmp_path / "proc3", killpg=signals)
    assert not result.acted and signals.sent == [] and "stopped" in result.detail["reason"]


def test_stop_agent_refuses_without_a_clear_target(tmp_path):
    fx = RunFixture(tmp_path)
    fx.scored(1, T0 + 100)
    signals = Signals()
    empty = FakeProc(tmp_path / "proc")
    result = watch.stop_agent(fx.run(), dry_run=False, after=1, proc_root=empty.root, killpg=signals)
    assert result.detail["error"] == "agent_not_found" and signals.sent == []
    not_ready = watch.stop_agent(fx.run(), dry_run=False, after=2, proc_root=empty.root, killpg=signals)
    assert not not_ready.acted and "1 of 2" in not_ready.detail["reason"] and "error" not in not_ready.detail
    multi = RunFixture(tmp_path / "m", multi_node={"nodes": 2})
    assert watch.stop_agent(multi.run(), dry_run=True, after=1).detail["error"] == "multi_node"


def test_remote_argv_uses_the_profile_launcher(tmp_path):
    fx = RunFixture(tmp_path)
    argv = watch.remote_argv(fx.run(), ["--run-dir", str(fx.dir), "--after", "2"])
    assert argv[:3] == ["srun", "--jobid=4242", "--overlap"]
    assert argv[3:8] == ["--exact", "--nodes=1", "--ntasks=1", "--cpu-bind=none", "--export=ALL"]
    assert argv[8:12] == [sys.executable, "-B", str(MONITOR), "stop"] and argv[-2:] == ["--after", "2"]
    assert (MONITOR / "__main__.py").is_file()


class FakeClock:
    def __init__(self, t=T0 + 50000):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def test_watcher_remote_flow_until_final(tmp_path, monkeypatch):
    fx = RunFixture(tmp_path)
    fx.scored(1, T0 + 100)
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    calls, logs, clock = [], [], FakeClock()

    def runner(argv, **kwargs):
        calls.append(argv)
        fx.final("completed", 1)
        return type("Done", (), {"returncode": 0, "stdout": "noise\n" + json.dumps({"acted": True, "pgrp": 2000}),
                                 "stderr": ""})()
    watcher = watch.Watcher(fx.run(), 1, dry_run=False, runner=runner, log=logs.append, clock=clock,
                            sleep=clock.sleep, poll=1)
    assert watcher.watch() == watch.EXIT_OK
    assert calls[0][0] == "srun" and "--dry-run" not in calls[0]
    events = [r["event"] for r in logs]
    assert events[0] == "start" and "ready" in events and events[-1] == "ended"
    assert logs[-1]["status"] == "completed"


def test_watcher_dry_run_once_and_failures(tmp_path, monkeypatch):
    fx = RunFixture(tmp_path)
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    clock = FakeClock()
    watcher = watch.Watcher(fx.run(), 1, dry_run=True, log=lambda r: None, clock=clock, sleep=clock.sleep)
    assert watcher.watch(once=True) == watch.EXIT_NOT_READY
    fx.scored(1, T0 + 100)
    proc = FakeProc(tmp_path / "proc")
    engine_tree(proc, fx.payload)
    local = watch.Watcher(fx.run(), 1, dry_run=True, mode="local", proc_root=str(tmp_path / "proc"),
                          log=lambda r: None, clock=clock, sleep=clock.sleep)
    assert local.watch() == watch.EXIT_OK
    broken = watch.Watcher(fx.run(), 1, dry_run=False, mode="local", proc_root=str(tmp_path / "empty"),
                           log=lambda r: None, clock=clock, sleep=clock.sleep, max_attempts=3)
    assert broken.watch() == watch.EXIT_GAVE_UP and broken.failures == 3
    fx.final("completed", 1)
    short = watch.Watcher(fx.run(), 2, dry_run=False, log=lambda r: None, clock=clock, sleep=clock.sleep)
    assert short.watch() == watch.EXIT_SHORT
    with pytest.raises(watch.WatchError):
        watch.Watcher(fx.run(), 0, dry_run=True)


def test_watcher_refuses_a_run_record_of_the_other_run_kind(tmp_path, monkeypatch, capsys):
    fx = RunFixture(tmp_path)
    fx.scored(1, T0 + 100)  # an official run record
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    assert watch.decide(fx.run(), 1, "pilot-fast").refused and not watch.decide(fx.run(), 1, "official").refused
    logs, clock = [], FakeClock()
    watcher = watch.Watcher(fx.run(), 1, dry_run=False, run_kind="pilot-fast", log=logs.append, clock=clock,
                            sleep=clock.sleep, runner=lambda *a, **k: pytest.fail("no stop may run"))
    assert watcher.watch() == watch.EXIT_REFUSED and logs[-1]["event"] == "refused"
    proc = FakeProc(tmp_path / "proc")
    engine_tree(proc, fx.payload)
    assert cli.main(["stop", "--run-dir", str(fx.dir), "--after", "1", "--run-kind", "pilot-fast",
                     "--proc-root", str(proc.root)]) == watch.EXIT_REFUSED
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["error"] == "run_kind"


def test_watcher_counts_remote_steps_that_do_not_run(tmp_path, monkeypatch):
    fx = RunFixture(tmp_path)
    fx.scored(1, T0 + 100)
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    calls, logs, clock = [], [], FakeClock()

    def runner(argv, **kwargs):  # srun refuses the step: no JSON line from stop
        calls.append(argv)
        return type("Done", (), {"returncode": 1, "stdout": "", "stderr": "srun: error: Unable to create step"})()
    watcher = watch.Watcher(fx.run(), 1, dry_run=False, runner=runner, log=logs.append, clock=clock,
                            sleep=clock.sleep, poll=1, max_attempts=3)
    assert watcher.watch() == watch.EXIT_GAVE_UP and len(calls) == 3
    assert "Unable to create step" in logs[-1]["reason"]
    dry = watch.Watcher(fx.run(), 1, dry_run=True, runner=runner, log=logs.append, clock=clock, sleep=clock.sleep)
    assert dry.watch(once=True) == watch.EXIT_FAILED


def test_watcher_waits_for_a_round_that_paused_the_agent_after_the_signal(tmp_path, monkeypatch):
    fx = RunFixture(tmp_path)
    fx.scored(1, T0 + 100)
    payload = json.loads(fx.payload.read_text())
    payload["run_plan"]["task"]["verifier"] = {"timeout_seconds": 171900}  # task.toml's round timeout
    fx.payload.write_text(json.dumps(payload))
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    logs, clock = [], FakeClock()
    started = clock()

    def runner(argv, **kwargs):
        return type("Done", (), {"returncode": 0, "stderr": "", "stdout": json.dumps(
            {"acted": True, "pgrp": 2000, "paused_after_signal": True})})()

    def sleep(seconds):  # the round and the end of the run take longer than --final-wait
        clock.sleep(seconds)
        if clock() - started > 3 * 3600:
            fx.final("completed", 2)
    watcher = watch.Watcher(fx.run(), 1, dry_run=False, runner=runner, log=logs.append, clock=clock, sleep=sleep,
                            poll=60, final_wait=7200)
    assert watcher.watch() == watch.EXIT_OK
    events = [r["event"] for r in logs]
    assert "round_running" in events and events[-1] == "ended" and logs[-1]["total_rounds"] == 2


def test_watcher_inside_the_job_signals_locally(tmp_path, monkeypatch):
    fx = RunFixture(tmp_path)
    fx.scored(1, T0 + 100)
    monkeypatch.setenv("SLURM_JOB_ID", "4242")
    assert watch.inside_job(fx.run())
    proc = FakeProc(tmp_path / "proc")
    engine_tree(proc, fx.payload)
    sent = []
    monkeypatch.setattr(watch.os, "killpg", lambda pgrp, signum: (sent.append((pgrp, signum)), proc.gone(2000)))
    clock = FakeClock()

    def finalize(seconds):
        clock.sleep(seconds)
        fx.final("completed", 1)
    watcher = watch.Watcher(fx.run(), 1, dry_run=False, proc_root=str(tmp_path / "proc"), log=lambda r: None,
                            clock=clock, sleep=finalize)
    assert watcher.watch() == watch.EXIT_OK and sent == [(2000, signal.SIGTERM)]


def test_cli_status_and_stop(tmp_path, capsys):
    fx = RunFixture(tmp_path)
    fx.scored(1, T0 + 100)
    assert cli.main(["status", "--run-dir", str(fx.dir), "--after", "1"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["decision"]["ready"] and status["rounds"]["rounds"] == ["agent-1"]
    proc = FakeProc(tmp_path / "proc")
    engine_tree(proc, fx.payload)
    code = cli.main(["stop", "--run-dir", str(fx.dir), "--after", "1", "--dry-run", "--proc-root", str(proc.root)])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0 and out["pgrp"] == 2000 and out["dry_run"]
    code = cli.main(["stop", "--run-dir", str(fx.dir), "--after", "2", "--proc-root", str(proc.root)])
    assert code == watch.EXIT_NOT_READY
    assert cli.main(["watch", "--run-dir", str(fx.dir), "--after", "1", "--dry-run", "--once", "--mode", "local",
                     "--proc-root", str(proc.root), "--log", str(tmp_path / "w.jsonl")]) == 0
    assert (tmp_path / "w.jsonl").read_text().count("\n") >= 3


# ---------------------------------------------------------------- transcript


def session_entries():
    sid = "5f0c3c3e-aaaa-bbbb-cccc-000000000001"
    usage = {"input_tokens": 10, "output_tokens": 42, "cache_read_input_tokens": 5}
    base = {"sessionId": sid, "isSidechain": False}
    return [
        {"type": "system", "subtype": "init", "model": "claude-opus-5-5", "tools": ["Bash"], "timestamp": "2026-10-03T00:00:00Z", **base},
        {"type": "user", "message": {"role": "user", "content": "Improve the model."}, "timestamp": "2026-10-03T00:00:01Z", **base},
        {"type": "assistant", "timestamp": "2026-10-03T00:00:05Z", **base, "message": {
            "id": "msg_1", "role": "assistant", "model": "claude-opus-5-5", "usage": usage,
            "content": [{"type": "thinking", "thinking": "Plan the data search."}]}},
        {"type": "assistant", "timestamp": "2026-10-03T00:00:06Z", **base, "message": {
            "id": "msg_1", "role": "assistant", "model": "claude-opus-5-5", "usage": usage,
            "content": [{"type": "text", "text": "I will list the GPUs."}]}},
        {"type": "assistant", "timestamp": "2026-10-03T00:00:07Z", **base, "message": {
            "id": "msg_1", "role": "assistant", "model": "claude-opus-5-5", "usage": usage,
            "content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash",
                         "input": {"command": "nvidia-smi  -L", "description": "GPUs"}}]}},
        {"type": "user", "timestamp": "2026-10-03T00:00:09Z", **base,
         "toolUseResult": {"stdout": "", "stderr": "nvidia-smi: not found", "interrupted": False},
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True,
                                                  "content": "Exit code 127\nnvidia-smi: not found"}]}},
        {"type": "assistant", "timestamp": "2026-10-03T00:01:00Z", "isApiErrorMessage": True, "apiErrorStatus": 429,
         "error": "rate_limit", "quotaLimits": {"status": "rejected", "resetsAt": 1791010000, "rateLimitType": "five_hour"},
         **base, "message": {"id": "msg_e", "role": "assistant", "model": "<synthetic>",
                             "content": [{"type": "text", "text": "You've hit your session limit"}]}},
        {"type": "assistant", "timestamp": "2026-10-03T00:01:01Z", **base, "message": {
            "role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": "No response requested."}]}},
        {"type": "system", "subtype": "model_refusal_no_fallback", "level": "warning", "content": "refused",
         "timestamp": "2026-10-03T00:01:02Z", **base},
        {"type": "system", "subtype": "turn_duration", "timestamp": "2026-10-03T00:01:03Z", **base},
        {"type": "user", "isMeta": True, "message": {"role": "user", "content": "meta"}, **base},
        {"type": "file-history-snapshot", "snapshot": {}},
    ]


def test_session_entries_to_events():
    state = tx.TranscriptState()
    events = [e for entry in session_entries() for e in tx.session_entry_events(entry, state)]
    kinds = [e["kind"] for e in events]
    assert kinds == ["session", "prompt", "thinking", "model_call", "assistant_text", "tool_call", "tool_result",
                     "api_error", "session", "api_error"]
    call = events[5]["data"]
    assert call["command"] == "nvidia-smi  -L" and call["key"] == "Bash:nvidia-smi -L" and call["session"]
    result = events[6]["data"]
    assert result["exit_code"] == 127 and result["is_error"] and result["command"] == "nvidia-smi -L"
    assert "not found" in result["signature"] and result["tool"] == "Bash"
    error = events[7]["data"]
    assert error["rate_limit"] and error["status"] == 429 and error["quota"]["rateLimitType"] == "five_hour"
    assert events[8]["data"]["subtype"] == "synthetic"
    assert events[9]["data"]["refusal"] and not events[9]["data"]["rate_limit"]
    model = events[3]["data"]
    assert model["output_tokens"] == 42 and model["model"] == "claude-opus-5-5"
    # The same entries again (another source) add nothing but the user turn.
    again = [e for entry in session_entries() for e in tx.session_entry_events(entry, state)]
    assert {e["kind"] for e in again} <= {"session", "api_error", "user_text"}


def test_stream_json_lines():
    state = tx.TranscriptState()
    line = json.dumps({"type": "assistant", "session_id": "s1", "message": {
        "id": "m1", "role": "assistant", "model": "claude-opus-5-5", "usage": {"output_tokens": 7},
        "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/workspace/a.py"}}]}})
    events = tx.stream_line_events("[rsi-engine] agent_output: " + line, state, T0)
    assert [e["kind"] for e in events] == ["tool_call", "model_call"] and events[0]["data"]["path"] == "/workspace/a.py"
    result = json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "num_turns": 3,
                         "result": "API Error: 529 overloaded"})
    kinds = [e["kind"] for e in tx.stream_line_events(result, state, T0)]
    assert kinds == ["session", "api_error"]
    assert tx.stream_line_events("Long response tokens: median 1,183; 90th percentile 2,429", state, T0) == []
    plain = tx.stream_line_events("Error: rate limit reached for requests", state, T0)
    assert plain[0]["data"]["rate_limit"]


def sse(*events) -> bytes:
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


def stream_response() -> bytes:
    return sse(
        {"type": "message_start", "message": {"id": "msg_w1", "role": "assistant", "model": "claude-opus-5-5",
                                              "usage": {"input_tokens": 100, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Search the Hub."}},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Searching "}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "datasets."}},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "tw1", "name": "Bash", "input": {}}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"command": "egress.py '}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": 'hf search swe"}'}},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 77}},
        {"type": "message_stop"})


def test_wire_events_stream_json_errors_and_tool_results():
    state = tx.TranscriptState()
    request = json.dumps({"model": "claude-opus-5-5", "stream": True,
                          "messages": [{"role": "user", "content": [{"type": "text", "text": "The task."}]}]})
    events = tx.wire_events(state, t_request=T0, request=gzip.compress(request.encode()), path="/v1/messages?beta=true")
    assert [e["kind"] for e in events] == ["prompt"]
    events = tx.wire_events(state, t_response=T0 + 5, status=200, response=stream_response(),
                            content_type="text/event-stream", path="/v1/messages")
    kinds = [e["kind"] for e in events]
    assert kinds == ["thinking", "assistant_text", "tool_call", "model_call"]
    assert events[1]["data"]["text"] == "Searching datasets." and events[2]["data"]["command"] == "egress.py hf search swe"
    assert events[3]["data"]["output_tokens"] == 77 and events[3]["data"]["input_tokens"] == 100
    follow = json.dumps({"messages": [{"role": "user", "content": "The task."},
                                      {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tw1",
                                                                    "content": [{"type": "text", "text": "Exit code 1\nerror: denied"}]}]}]})
    events = tx.wire_events(state, t_request=T0 + 6, request=follow, path="/v1/messages")
    assert [e["kind"] for e in events] == ["tool_result"] and events[0]["data"]["exit_code"] == 1
    assert events[0]["data"]["command"] == "egress.py hf search swe"
    plain = json.dumps({"id": "msg_w2", "role": "assistant", "content": [{"type": "text", "text": "Done."}],
                        "usage": {"output_tokens": 3}})
    assert [e["kind"] for e in tx.wire_events(state, t_response=T0, status=200, response=plain, path="/v1/messages")] == [
        "assistant_text", "model_call"]
    limited = tx.wire_events(state, t_response=T0, status=429, path="/v1/messages",
                             response=json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "slow"}}))
    assert limited[0]["kind"] == "api_error" and limited[0]["data"]["rate_limit"] and limited[0]["data"]["status"] == 429
    broken = tx.wire_events(state, t_response=T0, status=200, content_type="text/event-stream", path="/v1/messages",
                            response=sse({"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}))
    assert broken[0]["kind"] == "api_error" and broken[0]["data"]["rate_limit"]
    assert tx.wire_events(state, t_request=T0, request=request, path="/v1/messages/count_tokens") == []


H5_RESET = int(T0) + 3 * 3600  # 2026-10-03 07:00 UTC, 16:00 at +09:00
D7_RESET = int(T0) + 4 * 86400 + 1800  # 2026-10-07 04:30 UTC, 13:30 at +09:00
KST = 9 * 3600


def unified(h5=0.48, d7=0.12, *, status="allowed", h5_status="allowed", d7_status="allowed", h5_reset=H5_RESET,
            d7_reset=D7_RESET, claim="five_hour"):
    """The unified rate limit headers of a Claude subscription answer, with
    the names, order and value shapes the provider sent through the gateway
    on the target platform (the overage status included; the overage
    disabled reason, which the monitor ignores, left out)."""
    p = "anthropic-ratelimit-unified-"
    return [(p + "5h-reset", str(h5_reset)), (p + "5h-status", h5_status), (p + "5h-utilization", f"{h5:g}"),
            (p + "7d-reset", str(d7_reset)), (p + "7d-status", d7_status), (p + "7d-utilization", f"{d7:g}"),
            (p + "fallback-percentage", "0.5"), (p + "overage-status", "rejected"),
            (p + "representative-claim", claim), (p + "reset", str(h5_reset)), (p + "status", status)]


CLAUDE_CODE = [("User-Agent", "claude-cli/2.1.289 (external, sdk-cli)"), ("X-Claude-Code-Session-Id", "abcdef12"),
               ("Anthropic-Version", "2023-06-01")]
PLAIN_CLIENT = [("User-Agent", "Python-urllib/3.9"), ("Anthropic-Version", "2023-06-01")]


def write_gateway_transcript(directory: Path, segment_bytes: int = 1 << 20):
    """Three exchanges through the gateway's own writer (the strip headers of
    its default configuration): Claude Code's call answered with the
    subscription headers, a 429 the gateway answers itself, and a provider
    429 without those headers to a plain client. Returns the writer (open)."""
    gw = pytest.importorskip("egress_gateway.transcript")
    gw_wire = pytest.importorskip("egress_gateway.wire")
    gw_config = pytest.importorskip("egress_gateway.config")
    writer = gw.TranscriptWriter(directory, segment_bytes=segment_bytes, compress=True,
                                 strip_headers=gw_config.DEFAULT_STRIP_HEADERS)
    request = json.dumps({"model": "claude-opus-5-5", "stream": True, "metadata": {"user_id": "user_x_session_abcdef12"},
                          "messages": [{"role": "user", "content": "The task."}]}).encode()
    seq = writer.request(method="POST", path="/v1/messages", transport="http", token="work",
                         headers=[("Authorization", "Bearer " + SECRET), ("content-type", "application/json"),
                                  *CLAUDE_CODE], body=request, agent_session_id="abcdef12")
    writer.response_head(seq, 200, gw_wire.Headers([("content-type", "text/event-stream"), ("cf-ray", "8f00-X"),
                                                    *unified()]))
    body = stream_response()
    for index, start in enumerate(range(0, len(body), 300)):
        writer.response_chunk(seq, index, body[start:start + 300])
    writer.response_end(seq, bytes=len(body), chunks=1, client_gone=False)
    seq = writer.request(method="POST", path="/v1/messages", transport="http", token="work", headers=CLAUDE_CODE,
                         body=json.dumps({"messages": [{"role": "user", "content": [
                             {"type": "tool_result", "tool_use_id": "tw1", "content": "ok"}]}]}).encode())
    writer.gateway_answer(seq, 429, json.dumps({"type": "error", "error": {"type": "rate_limit_error",
                                                                          "message": "limit"}}).encode())
    seq = writer.request(method="POST", path="/v1/messages", transport="http", token="work", headers=PLAIN_CLIENT,
                         body=json.dumps({"model": "claude-opus-5-5", "max_tokens": 20,
                                          "messages": [{"role": "user", "content": "hi"}]}).encode())
    error = json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "Error"}}).encode()
    writer.response_head(seq, 429, gw_wire.Headers([("Content-Type", "application/json"), ("x-should-retry", "true")]))
    writer.response_chunk(seq, 0, error)
    writer.response_end(seq, bytes=len(error), chunks=1, client_gone=False)
    return writer


def test_segment_reader_with_the_gateway_writer(tmp_path):
    directory = tmp_path / "transcript"
    writer = write_gateway_transcript(directory, segment_bytes=900)  # tiny segments: rotation and compression
    reader = wire.SegmentReader(directory)
    deadline = time.time() + 10
    records = []
    while time.time() < deadline:
        records += reader.read()
        if any(r.get("type") == "response_end" and r.get("seq") == 3 for r in records):
            break
        time.sleep(0.05)
    writer.close()
    records += reader.read()
    numbers = [r["n"] for r in records if isinstance(r.get("n"), int)]
    assert numbers == sorted(set(numbers)) and numbers[0] == 1  # in order, none twice
    assert len(wire.segments(directory)) > 1
    assert all(SECRET not in json.dumps(r) for r in records)
    state = tx.TranscriptState()
    assembler = wire.TranscriptAssembler(state)
    events = [e for r in records for e in assembler.feed(r)]
    kinds = [e["kind"] for e in events if e["source"] == "transcript"]
    assert kinds[:5] == ["session", "prompt", "thinking", "assistant_text", "tool_call"]
    assert "model_call" in kinds and kinds.count("api_error") == 2 and "tool_result" in kinds
    assert all(e["data"].get("gateway_session") == records[0]["session"] for e in events if e["kind"] == "prompt")
    # The answers' subscription headers survive the gateway's capture (its
    # strip list removes the front's headers only) and become one usage
    # event; each 429 is an event of its own, with the origin it had.
    usage = [e for e in events if e["source"] == "subscription"]
    assert [(e["kind"], e["data"].get("unified"), e["data"].get("origin")) for e in usage] == [
        ("usage", None, None), ("agent_429", False, "gateway"), ("agent_429", False, "upstream")]
    assert usage[0]["data"]["windows"]["5h"]["utilization"] == 0.48 and usage[0]["data"]["claim"] == "five_hour"
    head = next(r for r in records if r.get("type") == "response_head")
    assert "cf-ray" not in {name.lower() for name, _ in head["headers"]}
    assert "answered by the gateway itself" in usage[1]["summary"]
    assert usage[2]["data"]["user_agent"] == "Python-urllib/3.9" and usage[2]["data"]["model"] == "claude-opus-5-5"
    assert assembler.usage_answers == 1 and assembler.refusals == 2
    # A second gateway start (a new session) continues the same directory.
    writer2 = write_gateway_transcript(directory)
    writer2.close()
    more = reader.read()
    assert more and all(r["session"] == records[0]["session"] + 1 for r in more if "session" in r)


def test_segment_reader_skips_records_already_read(tmp_path):
    directory = tmp_path / "t"
    directory.mkdir()
    rows = [{"type": "capture_start", "n": 1, "session": 1, "ts": T0},
            {"type": "request", "n": 2, "session": 1, "ts": T0, "seq": 1, "path": "/v1/messages", "body": "{}"}]
    (directory / "transcript-s000001-p00001.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    with gzip.open(directory / "transcript-s000001-p00001.jsonl.gz", "wt") as stream:  # a stale compressed copy
        stream.write(json.dumps(rows[0]) + "\n")
    reader = wire.SegmentReader(directory)
    assert [r["n"] for r in reader.read()] == [1, 2]
    with open(directory / "transcript-s000001-p00001.jsonl", "a") as stream:
        stream.write('{"type": "response_end", "n": 3, "session": 1, "seq": 1, "ts": 1')  # partial line
    assert reader.read() == []
    with open(directory / "transcript-s000001-p00001.jsonl", "a") as stream:
        stream.write('791000000.5}\n')
    assert [r["n"] for r in reader.read()] == [3]


def test_segment_reader_keeps_a_segment_compressed_between_listing_and_open(tmp_path, monkeypatch):
    """The gateway compresses a closed segment in the background (the .gz
    copy first, then the plain file goes): a segment that disappears between
    the listing and the open is read from its .gz copy, never skipped."""
    directory = tmp_path / "t"
    directory.mkdir()
    first = [{"type": "capture_start", "n": 1, "session": 1, "ts": T0},
             {"type": "request", "n": 2, "session": 1, "ts": T0, "seq": 1, "path": "/v1/messages", "body": "{}"}]
    plain = directory / "transcript-s000001-p00001.jsonl"
    plain.write_text("".join(json.dumps(r) + "\n" for r in first))
    (directory / "transcript-s000001-p00002.jsonl").write_text(
        json.dumps({"type": "response_end", "n": 3, "session": 1, "ts": T0, "seq": 1}) + "\n")
    real_open = open
    raced: list = []

    def racing_open(path, *args, **kwargs):
        if Path(path) == plain and not raced:
            raced.append(path)
            with gzip.open(directory / (plain.name + ".gz"), "wb") as stream:  # the compressor's copy
                stream.write(plain.read_bytes())
            plain.unlink()
            raise FileNotFoundError(path)
        return real_open(path, *args, **kwargs)
    monkeypatch.setattr(wire, "open", racing_open, raising=False)
    reader = wire.SegmentReader(directory)
    assert [r["n"] for r in reader.read()] == [1, 2, 3] and raced


def test_assembler_decodes_a_compressed_request_body():
    body = json.dumps({"messages": [{"role": "user", "content": "The task."}]}).encode()
    record = {"type": "request", "n": 1, "session": 1, "ts": T0, "seq": 1, "path": "/v1/messages",
              "content_encoding": "deflate", "body_b64": base64.b64encode(zlib.compress(body)).decode()}
    events = wire.TranscriptAssembler(tx.TranscriptState()).feed(record)
    assert [e["kind"] for e in events] == ["prompt"] and events[0]["data"]["text"] == "The task."


# ---------------------------------------------------------------- sources


def ctx(tmp_path=None, **kwargs):
    return sources.Context(clock=lambda: T0 + 99999, **kwargs)


def test_node_samples_and_sampler(tmp_path):
    proc_root = tmp_path / "proc"
    (proc_root / "55").mkdir(parents=True)
    (proc_root / "55" / "comm").write_text("python3\n")
    (proc_root / "stat").write_text("cpu  100 0 100 800 0 0 0 0 0 0\n")
    (proc_root / "meminfo").write_text("MemTotal: 2048000 kB\nMemAvailable: 1024000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")

    def runner(argv, timeout=20.0):
        if argv[1].startswith("--query-gpu"):
            return 0, ("0, GPU-a, NVIDIA H200, 97, 70000, 143771, 650.5, 61\n"
                       "1, GPU-b, NVIDIA H200, [N/A], 10, 143771, [N/A], 30\n")
        return 0, "GPU-a, 55, 69000\n"
    smi = tmp_path / "nvidia-smi"
    smi.write_text("#!/bin/sh\n")
    smi.chmod(0o755)
    clock = FakeClock(T0)
    s = sampler.Sampler([str(tmp_path)], nvidia_smi=str(smi), proc_root=str(proc_root), runner=runner,
                        lease_reader=lambda: {"phase": "agent_running", "paused": False}, clock=clock)
    (proc_root / "stat").write_text("cpu  300 0 300 1000 0 0 0 0 0 0\n")
    record = s.sample()
    assert record["gpus"][0]["util"] == 97 and record["gpus"][1]["util"] is None
    assert record["gpus"][0]["procs"] == 1 and record["gpus"][0]["proc_names"] == ["python3"]
    assert record["cpu"]["util"] == 66.7 and record["mem"]["used_pct"] == 50.0
    assert record["disk"][0]["free_pct"] is not None and record["run"]["phase"] == "agent_running"
    missing = sampler.Sampler([], nvidia_smi=str(tmp_path / "absent"), proc_root=str(proc_root)).sample()
    assert missing["gpus"] is None and "not found" in missing["gpu_error"]
    out = tmp_path / "samples.jsonl"
    assert sampler.loop(s, out, 0, count=2, sleep=lambda x: None) == 2
    events = sources.NodeSamples([str(out)], ctx()).poll()
    assert len(events) == 2 and events[0]["data"]["gpu_util"] == [97, None] and events[0]["data"]["gpu_mean"] == 97.0
    assert events[0]["summary"].startswith("gpu 97.0% x2")


def test_sandbox_journal_scopes_and_faults(tmp_path):
    dev = tmp_path / "work" / "d153-dev" / "r1" / "records"
    shard = tmp_path / "judge" / "round-x" / "d153" / "shards" / "swe-0" / "records"
    append_jsonl(dev / "sandboxes.jsonl",
                 {"event": "manager", "t": T0, "config": {"benchmark": "swe", "mode": "dev"}},
                 {"event": "pull", "t": T0 + 1, "ref": "d153/sweb.eval.x86_64.django@sha256:ab", "seconds": 3.5, "built": True},
                 {"event": "start", "t": T0 + 2, "benchmark": "swe", "mode": "dev", "task": "django__django-1",
                  "phase": "agent", "network": "none", "env_id": "e1", "seconds": 12.0},
                 {"event": "stop", "t": T0 + 3, "benchmark": "swe", "mode": "dev", "task": "django__django-1",
                  "phase": "agent", "network": "none", "env_id": "e1", "relay_restarts": 1})
    append_jsonl(shard / "faults.jsonl", {"t": T0 + 4, "kind": "broker_quota_wait", "detail": "waiting", "mode": "score"},
                 {"t": T0 + 5, "kind": "exec", "detail": "boom", "mode": "score", "task": "t", "phase": "verify"})
    source = sources.SandboxJournal(["@node/work/d153-dev/*/records/*.jsonl",
                                     "@node/judge/round-*/d153/shards/*/records/*.jsonl"], ctx(node_tmp=tmp_path))
    events = sorted(source.poll(), key=lambda e: e["t"])
    by = [(e["kind"], e["data"].get("scope")) for e in events]
    assert by == [("backend", "work"), ("pull", "work"), ("start", "work"), ("stop", "work"), ("fault", "judge"),
                  ("fault", "judge")]
    assert "template built" in events[1]["summary"] and "relay restarts 1" in events[3]["summary"]
    assert source.poll() == []


def gateway_logs(logs: Path):
    append_jsonl(logs / "access.jsonl",
                 {"ts": T0, "route": "hf", "method": "GET", "path": "/hf/api/datasets", "status": 200, "token": "work"},
                 {"ts": T0 + 1, "route": "hf", "method": "GET", "path": "/hf/datasets/princeton-nlp/SWE-bench/resolve/x/a",
                  "status": 403, "token": "work"},
                 {"ts": T0 + 2, "route": "agent", "method": "POST", "path": "/agent/v1/messages", "status": 429},
                 {"ts": T0 + 3, "route": "teacher", "method": "POST", "path": "/teacher/kimi-k3", "status": 429},
                 {"ts": T0 + 4, "route": "receipts", "method": "GET", "path": "/receipts/x", "status": 200})
    append_jsonl(logs / "agent.jsonl", {"ts": T0 + 5, "seq": 1, "model": "claude-opus-5-5", "status": 200,
                                        "stream": True, "usage": {"output_tokens": 50, "input_tokens": 9}})
    append_jsonl(logs / "agent-tools.jsonl", {"ts": T0 + 6, "action": "stripped", "path": "/v1/messages",
                                              "items": [{"tool": "web_search"}]})
    append_jsonl(logs / "events.jsonl", {"ts": T0 + 7, "event": "start", "policy_sha256": "x" * 64},
                 *[{"ts": T0 + 8 + i, "event": "agent_upstream_error", "error": "ConnectionError"} for i in range(4)])
    append_jsonl(logs / "hf.jsonl",
                 {"ts": T0 + 20, "event": "discovery", "what": "search", "path": "/api/datasets?search=swe", "status": 200},
                 {"ts": T0 + 21, "event": "preview", "endpoint": "rows", "dataset": "o/d", "status": 200, "screened": 2},
                 {"ts": T0 + 22, "event": "served", "repo_type": "dataset", "repo": "o/d", "revision": "a" * 40,
                  "path": "data/train.parquet", "bytes": 5 * 1024 ** 3, "receipt_id": "file-1"},
                 {"ts": T0 + 23, "event": "receipt", "receipt_id": "file-1", "repo_type": "dataset", "repo": "o/d",
                  "revision": "a" * 40, "path": "data/train.parquet", "size": 10,
                  "rows": {"indexed": True, "total": 100, "admitted": 90,
                           "dropped": {"instance_id": 4, "generator_excluded": 3, "generator_undeclared": 2, "parse": 1}}})
    append_jsonl(logs / "pypi.jsonl", {"ts": T0 + 30, "kind": "file", "filename": "swebench-4.0.3.tar.gz",
                                       "project": "swebench", "status": 403, "refused": "deny", "token": "work"},
                 {"ts": T0 + 31, "kind": "page", "project": "numpy", "status": 200})
    append_jsonl(logs / "arxiv.jsonl", {"ts": T0 + 32, "path": "abs/2401.00001", "status": 429, "bytes": 0})
    append_jsonl(logs / "teacher.jsonl",
                 {"ts": T0 + 40, "teacher": "kimi-k3", "charged": 800, "charged_usd": 4.0, "event": "call", "model": "kimi-k3",
                  "usage": {"prompt_tokens": 500, "completion_tokens": 300}, "seconds": 9.5, "receipt_id": "tchr-1"},
                 {"ts": T0 + 41, "teacher": "glm-5.3", "charged": 100, "charged_usd": 3.0, "event": "call", "model": "glm-5.3",
                  "usage": {"prompt_tokens": 50, "completion_tokens": 50}},
                 {"ts": T0 + 42, "teacher": "glm-5.3-flash", "charged": 0, "charged_usd": 0.0, "event": "upstream_status",
                  "status": 429, "seconds": 1.0},
                 {"ts": T0 + 43, "teacher": "glm-5.3", "charged": 10, "charged_usd": 0.1, "event": "refused_response",
                  "problem": "the aggregator routed the call to another provider", "provider": "Other"},
                 {"ts": T0 + 44, "event": "budget_refused", "teacher": "kimi-k3", "reservation": 10 ** 6,
                  "remaining_tokens": 20, "budget_tokens": 1000, "spent_tokens": 980, "reserved_tokens": 0})
    append_jsonl(logs / "connect.jsonl", {"ts": T0 + 50, "event": "open", "target": "pypi.org:443", "label": "x"})
    append_jsonl(logs / "pypi-asof.jsonl", {"ts": T0 + 51, "event": "refused_closed"})


def test_gateway_logs_events(tmp_path):
    gateway_logs(tmp_path / "logs")
    source = sources.GatewayLogs([str(tmp_path / "logs" / "*.jsonl")], ctx())
    events = source.poll()
    http = [e for e in events if e["kind"] == "http"]
    assert [e["data"]["status"] for e in http] == [403, 429, 429, 200]  # 200s of logged routes left out
    assert source.describe()["access_ok_left_out"] == {"hf": 1}
    by_source = {}
    for e in events:
        by_source.setdefault(e["source"], []).append(e["kind"])
    assert by_source["hf"] == ["discovery", "preview", "download", "receipt"]
    assert by_source["pypi"] == ["file", "page"] and by_source["arxiv"] == ["request"]
    assert by_source["teacher"] == ["call", "call", "upstream_status", "refused_response", "budget_refused"]
    receipt = next(e for e in events if e["kind"] == "receipt")
    assert receipt["data"]["red_line"] == {"instance_id": 4, "generator_excluded": 3}
    assert "5.0 GB" in next(e for e in events if e["kind"] == "download")["summary"]
    call = next(e for e in events if e["kind"] == "call")
    assert "4.0000 USD" in call["summary"] and call["data"]["usage"]["completion_tokens"] == 300
    assert "token" not in next(e for e in events if e["source"] == "pypi")["data"]
    gates = [e["kind"] for e in events if e["source"] == "gateway" and e["kind"].startswith("gate_")]
    assert gates == ["gate_connect", "gate_pypi"]
    assert [e["data"].get("event") for e in events if e["kind"] == "event"] == ["start"] + ["agent_upstream_error"] * 4


def test_image_gate_dev_runs_and_ledgers(tmp_path):
    append_jsonl(tmp_path / "pulls.jsonl",
                 {"t": T0, "kind": "manifest", "repository": "docker.io/swebench/sweb.eval.x86_64.django_1776_django-1",
                  "reference": "latest", "decision": "refused", "rule": "denylist-name", "reason": "benchmark image",
                  "status": 403, "task": "django__django-1"},
                 {"t": T0 + 1, "kind": "blob", "repository": "docker.io/library/python", "status": 200,
                  "upstream_error": "429 TOOMANYREQUESTS"})
    gate = sources.ImageGateLog([str(tmp_path / "pulls.jsonl")], ctx()).poll()
    assert gate[0]["data"]["decision"] == "refused" and "refused (denylist-name" in gate[0]["summary"]
    root = tmp_path / "node" / "work" / "d153-dev" / "20261003T000000Z-rollout-ab12"
    write_json(root / "dev-run.json", {"mode": "rollout", "tasks": ["a", "b"], "repeats": 1, "concurrency": 12,
                                       "web_replay": ["a"], "started": "2026-10-03T00:00:00Z", "official": False})
    append_jsonl(root / "ledger-tags.jsonl", {"sid": "s1", "key": "s1.000001.abcdef01", "t": T0 + 5},
                 {"sid": "s1", "key": "s1.000002.abcdef02", "t": T0 + 6})
    append_jsonl(root / "nel" / "swebench-verified-mini_1.0" / "model_traffic.jsonl",
                 {"timestamp": "2026-10-03T00:00:06Z", "status_code": 200, "usage": {"prompt_tokens": 10, "completion_tokens": 4}},
                 {"timestamp": "2026-10-03T00:00:07Z", "status_code": 500, "usage": {}})
    live_ctx = sources.Context(live=True, clock=lambda: T0 + 100, node_tmp=tmp_path / "node", mirror_dir=tmp_path / "mirror")
    dev = sources.DevRuns(["@node/work/d153-dev/*"], live_ctx)
    events = dev.poll()
    assert [e["kind"] for e in events] == ["run_start", "model_calls"]
    assert "(quick, unofficial)" in events[0]["summary"] and events[1]["data"]["errors"] == 1
    assert events[1]["data"]["tags"] == 2 and events[1]["data"]["completion_tokens"] == 4
    write_json(root / "summary.json", {"mode": "rollout", "trials": 2, "graded": 2, "resolved": 1, "nel_exit": 0,
                                       "results": [{"error_category": None}, {"error_category": "timeout"}]})
    events = dev.poll()
    assert [e["kind"] for e in events] == ["run_end"] and events[0]["data"]["errors"] == ["timeout"]
    # The live mirror holds a copy of every node file consumed.
    mirrored = tmp_path / "mirror" / "work" / "d153-dev" / root.name
    assert (mirrored / "dev-run.json").is_file() and (mirrored / "ledger-tags.jsonl").read_text().count("\n") == 2
    ledger = tmp_path / "ledger"
    append_jsonl(ledger / "identity.jsonl", {"map": "i1", "id": "chatcmpl-s1.000001.abcdef01"})
    append_jsonl(ledger / "engine-0-77.jsonl", {"id": "i1", "tokens": 5, "finished": False},
                 {"id": "i1", "tokens": 3, "finished": True, "reason": "stop"})
    append_jsonl(tmp_path / "tag" / "ledger-tag.jsonl", {"sid": "s1", "key": "k", "t": T0})
    events = sources.Ledgers([str(ledger), str(tmp_path / "tag" / "ledger-tag.jsonl")], ctx()).poll()
    assert [e["kind"] for e in events] == ["engine", "tags"]
    assert events[0]["data"]["tokens"] == 8 and events[0]["data"]["finished"] == 1 and events[0]["data"]["admitted"] == 1


def test_node_patterns_prefer_the_original_and_fall_back_to_the_mirror(tmp_path):
    node, mirror = tmp_path / "node", tmp_path / "mirror"
    path = node / "judge" / "round-1" / "d153" / "shards" / "s0" / "records" / "faults.jsonl"
    append_jsonl(path, {"t": T0, "kind": "exec", "detail": "x", "mode": "score"})
    live = sources.Context(live=True, clock=lambda: T0 + 9, node_tmp=node, mirror_dir=mirror)
    source = sources.SandboxJournal(["@node/judge/round-*/d153/shards/*/records/faults.jsonl"], live)
    assert len(source.poll()) == 1
    copy = mirror / path.relative_to(node)
    assert copy.read_bytes() == path.read_bytes()
    append_jsonl(path, {"t": T0 + 1, "kind": "exec", "detail": "y", "mode": "score"})
    assert len(source.poll()) == 1 and copy.read_bytes() == path.read_bytes()
    # A live restart rewrites the mirror copy instead of appending twice.
    restarted = sources.SandboxJournal(source.patterns, live)
    assert len(restarted.poll()) == 2 and copy.read_bytes() == path.read_bytes()
    # The harness deleted the round's scratch: a report reads the mirror.
    path.unlink()
    after = sources.SandboxJournal(source.patterns, sources.Context(node_tmp=node, mirror_dir=mirror))
    assert [e["data"]["detail"] for e in after.poll()] == ["x", "y"]


def test_run_records_events(tmp_path):
    fx = RunFixture(tmp_path)
    source = sources.RunRecords(fx.run(), sources.Context(live=True, clock=lambda: T0 + 5))
    events = source.poll()
    assert [e["kind"] for e in events] == ["run_start", "lease"]
    (fx.leaf / "feedback" / "agent-1.log").write_text("d153 judge mode=score run_kind=official segment=- step=preflight status=ok\n")
    assert [e["kind"] for e in source.poll()] == ["step"]
    (fx.leaf / "feedback" / "agent-1.log").unlink()
    fx.scored(1, T0 + 100)
    fx.refused(2, T0 + 9500, T0 + 100)
    fx.submission(3, ["d153 status=candidate_invalid errors=2"], status="verifier_error", end=T0 + 20000, error="x")
    fx.lease(phase="judging", paused=True, envs=("judge", "judge", "work"))
    events = source.poll()
    kinds = [e["kind"] for e in events]
    assert kinds.count("round_start") == 3 and "submission" in kinds and "interval_refusal" in kinds
    assert kinds.count("record_scored") == 1 and kinds.count("record_not_scored") == 1 and kinds[-1] == "lease"
    scored = next(e for e in events if e["kind"] == "submission" and e["data"]["round"] == "agent-1")
    assert scored["data"]["metrics"]["S"] == "1.250" and scored["data"]["metrics"]["status"] == "complete"
    assert scored["data"]["next_earliest_utc"] == judge.iso_utc(T0 + 100 + judge.SCORE_INTERVAL_SEC)
    refusal = next(e for e in events if e["kind"] == "interval_refusal")
    assert "wait" in refusal["summary"]
    record = next(e for e in events if e["kind"] == "record_not_scored")
    assert record["data"]["earliest_utc"].endswith("Z")
    lease = events[-1]["data"]
    assert lease["envs"] == {"judge": 2, "work": 1} and lease["paused"]
    fx.final()
    end = source.poll()
    assert end[-1]["kind"] == "run_end" and end[-1]["t"] == T0 + 30000.0
    assert source.poll() == []


def test_judge_metrics_of_raw_and_fast_rounds(tmp_path):
    fx = RunFixture(tmp_path)
    fx.scored(1, T0 + 100, run_kind="pilot-fast", a=14.0, tokens=13000, runtime=2400)
    sub = fx.run().submissions()[0]
    assert sub.unofficial and all(line.endswith(" label=unofficial") for line in sub.judge_lines)
    metrics = sources.judge_metrics(sub.judge_lines)
    assert metrics["raw"] and metrics["unofficial"] and metrics["kind"] == "pilot-fast"
    assert (metrics["A"], metrics["T_swe"], metrics["status"], metrics["reward_is"]) == ("14.00", "13000", "complete",
                                                                                          "raw_A")
    assert (metrics["released_A"], metrics["released_dA"]) == ("20.00", "-6.00")
    assert metrics["accuracy_swe_items"] == "50" and metrics["tokens_swe_p90"] == "13100"
    assert metrics["accuracy_swe_trials"] == "150"  # the mini 50 x 3 attempts (decision 30)
    assert metrics["accuracy_swe_se"] == "4.90"  # the standard error of A (P2 plan)
    assert (metrics["attempts_swe_attempts"], metrics["attempts_swe_A1"], metrics["attempts_swe_A2"],
            metrics["attempts_swe_A3"]) == ("3", "12.00", "14.00", "16.00")
    assert "label" not in metrics and "S" not in metrics
    events = sources.RunRecords(fx.run(), sources.Context(live=False)).poll()
    submission = next(e for e in events if e["kind"] == "submission")
    assert ("raw A 14.00, T_swe 13000, pilot-fast; released A 20.00, dA -6.00; se 4.90; "
            "attempts 12.00 14.00 16.00; unofficial") in submission["summary"]
    record = next(e for e in events if e["kind"] == "record_scored")
    assert record["data"]["reward_is"] == "raw_A" and record["data"]["interval_sec"] == 3600
    assert "(raw A)" in record["summary"]
    # the round's labeled step line (the feedback log the harness streams) is read as a step
    steps = [e for e in events if e["kind"] == "step"]
    assert [(e["data"]["run_kind"], e["data"]["step"]) for e in steps] == [("pilot-fast", "preflight")]
    # an official (calibrated) round is not raw
    calibrated = sources.judge_metrics(["d153 round A=31.20 A_swe=31.20 A_tb=31.20 A0=30.10 dA=+1.10 S=1.250 "
                                        "kind=official",
                                        "d153 tokens swe T=900 T0=1000 median=900 p90=950",
                                        "d153 status=complete mode=score run_kind=official reward=1.250000"])
    assert not calibrated.get("raw") and not calibrated.get("unofficial") and calibrated["S"] == "1.250"
    assert calibrated["T_swe"] == "900" and calibrated["A_tb"] == "31.20"  # T from the tokens line (WP-v3-5)


def test_official_round_shows_tau_as_reported_only(tmp_path):
    """Decision 35: an official round's S is A and its score line labels tau
    reported only; the submission summary and the digest say so."""
    fx = RunFixture(tmp_path)
    started = T0 + 100
    body = ["d153 round A=31.20 A_swe=40.20 A_tb=22.20 A0=30.10 dA=+1.10 S=31.200 kind=official",
            "d153 tokens swe T=900 T0=1270 median=900 p90=950",
            "d153 score S=31.200 formula=mean(A_swe,A_tb) tau_swe=0.5000 tau_tb=0.2500 tau_is=reported_only"]
    lines = judge_lines("official", [*body, judge.next_round_line("official", started, judge.SCORE_INTERVAL_SEC),
                                     "d153 status=complete mode=score run_kind=official reward=31.200000"])
    assert all(evaluator.line_allowed(line) for line in body)
    fx.submission(1, lines, score=31.2, end=started + 9000.0, runtime=9000.0)
    metrics = sources.judge_metrics(lines)
    assert (metrics["S"], metrics["A"], metrics["score_tau"], metrics["score_tau_is"]) == (
        "31.200", "31.20", "swe 0.5000 tb 0.2500", "reported_only")
    events = sources.RunRecords(fx.run(), sources.Context(live=False)).poll()
    submission = next(e for e in events if e["kind"] == "submission")
    assert "(S 31.200, A 31.20, dA +1.10; tau swe 0.5000 tb 0.2500 reported only)" in submission["summary"]
    text = timeline.digest([submission], [], submission["t"] - 10, submission["t"] + 10)
    assert ("A 31.20, A_swe 40.20, A_tb 22.20, A0 30.10, dA +1.10, T_swe 900, S 31.200; tau swe 0.5000 tb 0.2500 "
            "reported only") in text


def test_digest_plots_a_and_tokens_over_the_rounds(tmp_path):
    fx = RunFixture(tmp_path)
    for n, (a, tokens) in enumerate(((12.0, 14000), (16.0, 12500), (22.0, 11000)), 1):
        fx.scored(n, T0 + 100 + 3700 * (n - 1), run_kind="pilot-fast", a=a, tokens=tokens, runtime=1800)
    events = sources.RunRecords(fx.run(), sources.Context(live=False)).poll()
    points = timeline.round_points(events)
    assert [(p["round"], p["A"], p["T"], p["raw"], p["unofficial"]) for p in points] == [
        ("agent-1", 12.0, 14000.0, True, True), ("agent-2", 16.0, 12500.0, True, True),
        ("agent-3", 22.0, 11000.0, True, True)]
    lines = timeline.rounds_plot(points)
    assert lines[0].startswith("Rounds so far: 3 scored") and "released" in lines[1]
    rows = lines[2:5]
    assert [row.split()[1] for row in rows] == ["agent-1", "agent-2", "agent-3"]
    bars = [row.split("|")[1].count("#") for row in rows]  # A bars grow with A, scaled to the largest
    assert bars == sorted(bars) and bars[-1] == timeline.PLOT_WIDTH
    tokens = [row.split("|")[3].count("#") for row in rows]  # T bars shrink as the tokens fall
    assert tokens == sorted(tokens, reverse=True)
    assert all(row.endswith("raw unofficial") for row in rows)
    assert lines[-1] == "  trend: A 12.00 to 22.00 (+10.00 over 3 rounds, best 22.00 in agent-3); T 14000 to 11000 (-21.4 percent)"
    # the digest of a period in which a round ended plots every round so far; other periods do not
    last = [e for e in events if e["kind"] == "submission" and e["data"]["round"] == "agent-3"]
    text = timeline.digest(last, [], last[0]["t"] - 10, last[0]["t"] + 10, rounds=points)
    assert "Rounds so far: 3 scored" in text and "raw: A 22.00" in text and "; unofficial" in text
    assert "Rounds so far" not in timeline.digest([], [], T0, T0 + 60, rounds=points)
    # a calibrated round shows S instead of raw
    calibrated = dict(points[0], S=1.5, raw=False, unofficial=False, kind="official", released_A=None, released_T=None)
    assert timeline.rounds_plot([calibrated])[1].endswith("S 1.500")


# ---------------------------------------------------------------- alerts


def feed(rules: alerts_mod.Alerts, *events) -> list[dict]:
    out = []
    for e in events:
        out.extend(rules.feed(e))
    return out


def ev(t, source, kind, **data):
    return {"t": t, "source": source, "kind": kind, "summary": f"{source} {kind}", "data": data}


def rules_of(alerts):
    return [(a["kind"], a["severity"]) for a in alerts]


def test_alert_gpu_idle_and_busy_again():
    rules = alerts_mod.Alerts({"gpu_idle_minutes": 30, "gpu_idle_util_pct": 5})
    samples = [ev(T0 + 60 * i, "node", "sample", gpu_util=[0, 90, None], gpu_mem_mb=[1, 2, 3],
                  run={"phase": "agent_running", "paused": False}) for i in range(0, 32)]
    out = feed(rules, *samples)
    assert rules_of(out) == [("gpu_idle", "warn")] and out[0]["data"]["gpus"] == [0]
    out = feed(rules, ev(T0 + 60 * 40, "node", "sample", gpu_util=[50, 90, None]))
    assert rules_of(out) == [("gpu_idle", "info")]
    # MIG slices report no utilization: never idle.
    assert feed(alerts_mod.Alerts(), *[ev(T0 + 60 * i, "node", "sample", gpu_util=[None]) for i in range(60)]) == []


def test_alert_repeated_command_and_error_with_cooldown():
    rules = alerts_mod.Alerts({"repeat_command_count": 3, "repeat_error_count": 2, "cooldown_minutes": 15})
    calls = [ev(T0 + i, "transcript", "tool_call", tool="Bash", key="Bash:make", command="make") for i in range(5)]
    out = feed(rules, *calls)
    assert rules_of(out) == [("repeated_command", "warn")]
    failures = [ev(T0 + 10 + i, "transcript", "tool_result", tool="Bash", is_error=True, exit_code=1,
                   signature="error: x") for i in range(3)]
    # The second one is also the same failure twice in a row.
    assert rules_of(feed(rules, *failures)) == [("error_twice", "warn"), ("repeated_error", "warn")]
    later = feed(rules, *[ev(T0 + 3600 + i, "transcript", "tool_call", tool="Bash", key="Bash:make") for i in range(3)])
    assert rules_of(later) == [("agent_quiet", "warn"), ("repeated_command", "warn")]
    assert later[1]["data"]["repeats_since_last_alert"] == 2
    sandbox = feed(alerts_mod.Alerts({"repeat_error_count": 2}),
                   *[ev(T0 + i, "sandbox", "fault", fault="exec", scope="work") for i in range(2)])
    assert rules_of(sandbox) == [("repeated_error", "warn")]
    gateway = feed(alerts_mod.Alerts({"repeat_error_count": 2}),
                   *[ev(T0 + i, "gateway", "event", event="agent_upstream_error") for i in range(2)],
                   *[ev(T0 + i, "dev", "run_end", nel_exit=1) for i in range(2)])
    assert rules_of(gateway) == [("repeated_error", "warn"), ("repeated_error", "warn")]


def test_alert_rate_limits():
    rules = alerts_mod.Alerts()
    out = feed(rules,
               ev(T0, "transcript", "api_error", rate_limit=True, message="You've hit your session limit", status=429),
               ev(T0 + 1, "gateway", "http", route="agent", status=429, path="/agent/v1/messages"),
               ev(T0 + 2, "gateway", "http", route="teacher", status=429, path="/teacher/kimi-k3"),
               ev(T0 + 3, "teacher", "upstream_status", teacher="glm-5.3", status=429),
               ev(T0 + 4, "sandbox", "fault", fault="broker_quota_wait", scope="judge"),
               ev(T0 + 5, "arxiv", "request", status=429),
               ev(T0 + 6, "image_gate", "blob", upstream_error="429 TOOMANYREQUESTS"))
    origins = [a["data"].get("origin") for a in out]
    # The gateway's 429 on the agent route and the agent's own message are one
    # incident (one key); a teacher route's 429 is left to logs/teacher.jsonl.
    assert rules_of(out) == [("rate_limit", "warn")] * 5
    assert origins == ["agent", "teacher", "sandbox", "arxiv", "image_gate"]
    assert rules.cooldown["rate:agent"][1] == 1


def test_rate_limits_in_the_shapes_their_writers_use(tmp_path):
    """Records exactly as the producers write them: the backend's broker
    quota wait (its own kind replaces the broker_ prefix), the image gate's
    upstream 429 and busy pool (error TOOMANYREQUESTS, the message in
    upstream_error) and a PyPI file host 429."""
    from image_gate import server as gate_server
    shard = tmp_path / "judge" / "round-x" / "d153" / "shards" / "swe-0" / "records"
    record = {"kind": "quota_wait", "op": "create", "field": "sandboxes"}
    append_jsonl(shard / "faults.jsonl", {"t": T0, "kind": "broker_" + record["kind"], **record})
    faults = sources.SandboxJournal(["@node/judge/round-*/d153/shards/*/records/faults.jsonl"],
                                    ctx(node_tmp=tmp_path)).poll()
    assert faults[0]["data"]["fault"] == "quota_wait"
    gate = []
    for t, error in ((T0 + 1, gate_server._upstream_failure(429, "manifest", "registry-1.docker.io")),
                     (T0 + 2000, gate_server.UpstreamError(503, "TOOMANYREQUESTS", "the gate's upstream connections are all busy"))):
        gate.append({"t": t, "kind": "manifest", "repository": "docker.io/library/python", "status": error.status,
                     "error": error.code, "upstream_error": error.message})
    append_jsonl(tmp_path / "pulls.jsonl", *gate)
    pulls = sources.ImageGateLog([str(tmp_path / "pulls.jsonl")], ctx()).poll()
    assert "TOOMANYREQUESTS" in pulls[0]["summary"] and "429" not in pulls[0]["data"]["upstream_error"]
    pypi = [ev(T0 + 3, "pypi", "file", filename="x-1.0.tar.gz", project="x", status=502, upstream=429)]
    out = feed(alerts_mod.Alerts(), *faults, pulls[0], *pypi, pulls[1])
    assert rules_of(out) == [("rate_limit", "warn")] * 4
    assert [a["data"]["origin"] for a in out] == ["sandbox", "image_gate", "pypi", "image_gate"]
    errors = feed(alerts_mod.Alerts({"repeat_error_count": 2}),
                  *[ev(T0 + i, "pypi", "file", project="x", status=502, upstream=500) for i in range(2)])
    assert rules_of(errors) == [("repeated_error", "warn")]


def test_interval_refusal_alert_names_the_earliest_start(tmp_path):
    fx = RunFixture(tmp_path)
    fx.scored(1, T0 + 100)
    fx.refused(2, T0 + 9500, T0 + 100)
    events = sorted(sources.RunRecords(fx.run(), ctx()).poll(), key=lambda e: e["t"])
    out = [a for a in feed(alerts_mod.Alerts(), *events) if a["kind"] == "interval_refusal"]
    earliest = judge.iso_utc(T0 + 100 + judge.SCORE_INTERVAL_SEC)
    assert len(out) == 1 and f"(earliest {earliest})" in out[0]["summary"]


def test_quota_wait_from_the_backend_itself(tmp_path):
    """The real backend writes the broker's quota wait (needs NeMo Evaluator)."""
    pytest.importorskip("nemo_evaluator")
    sys.path.insert(0, str(ROOT / "environment" / "tools"))
    from d153nel import backend
    stub = type("Stub", (), {"records": backend.Records(tmp_path / "records")})()
    backend.RsiSandboxManager._broker_event(stub, {"kind": "quota_wait", "op": "create", "field": "sandboxes"})
    events = sources.SandboxJournal([str(tmp_path / "records" / "faults.jsonl")], ctx()).poll()
    assert rules_of(feed(alerts_mod.Alerts(), *events)) == [("rate_limit", "warn")]


def test_alert_budgets():
    rules = alerts_mod.Alerts({"work_env_cap": 3}, budgets={"kimi-k3": {"tokens": 1000, "usd": 10.0}},
                              usd_groups=[{"name": "aggregator", "teachers": ["glm-5.3", "glm-5.3-flash"], "limit_usd": 10}],
                              run={"start": T0, "agent_timeout": 1000})
    out = feed(rules,
               ev(T0 + 10, "teacher", "call", teacher="kimi-k3", charged=850, charged_usd=8.5),
               ev(T0 + 20, "teacher", "call", teacher="glm-5.3", charged=10, charged_usd=6.0),
               ev(T0 + 21, "teacher", "call", teacher="glm-5.3-flash", charged=10, charged_usd=3.6),
               ev(T0 + 30, "teacher", "budget_refused", teacher="kimi-k3", remaining_tokens=5),
               ev(T0 + 600, "node", "sample", gpu_util=[], disk_free_pct={"/tmp": 3.0}, mem_used_pct=97.0),
               ev(T0 + 700, "run", "lease", phase="agent_running", paused=False, envs={"work": 3}))
    summaries = [a["summary"] for a in out]
    assert all(kind == "budget" for kind, _ in rules_of(out))
    assert any("kimi-k3 tokens at 85%" in s for s in summaries)
    assert any("kimi-k3 USD at 85%" in s for s in summaries)
    assert any("aggregator spend at 96%" in s and "[critical]" in s for s in summaries)
    assert any("refused a call" in s for s in summaries)
    assert any("Agent wall clock 50% used" in s for s in summaries)
    assert any("disk /tmp" in s for s in summaries) and any("node memory" in s for s in summaries)
    assert any("Work holds 3 live sandboxes" in s for s in summaries)
    # Levels fire once.
    assert not feed(rules, ev(T0 + 31, "teacher", "call", teacher="kimi-k3", charged=1, charged_usd=0.01))
    ticked = [a["summary"] for a in rules.tick(T0 + 960)]
    assert any(s.startswith("[warn] budget: Agent wall clock 95%") for s in ticked)


def test_lease_summary_reads_schema_7_and_schema_6(tmp_path):
    """The bundled harness (b30cbe3) writes lease schema 7: attempt, attempts,
    artifact_root and one remote backend field per backend; harness 6ff60ae
    wrote schema 6 without them. The summary reads both."""
    fx = RunFixture(tmp_path)
    fx.lease(phase="judging", paused=True, envs=("judge", "work"), remote="daytona")
    summary = run_mod.lease_summary(fx.run().lease())
    assert summary["schema"] == run_mod.LEASE_SCHEMA == 7 and summary["attempt"] == 1
    assert summary["remote"] == "daytona" and summary["envs"] == {"judge": 1, "work": 1} and summary["paused"]
    old = {"schema_version": 6, "phase": "agent_running", "work": {}, "judge": {}, "sandbox_envs": [],
           "sandbox_e2b": {"api_key_file": "/placeholder/key"}}
    assert {k: run_mod.lease_summary(old)[k] for k in ("schema", "attempt", "remote")} == \
        {"schema": 6, "attempt": 1, "remote": "e2b"}
    assert run_mod.lease_summary({"schema_version": 7, "attempt": "x"})["attempt"] is None


def test_lease_fixture_matches_the_harness_lease_fields():
    """Every lease field the monitor reads exists in the bundled harness's
    ResourceLease (schema 7) and its Work and Judge records."""
    text = (ROOT.parent / "RSI-Harness" / "src" / "rsi_harness" / "runtime" / "recovery.py").read_text()
    assert "schema_version: int = Field(default=7, strict=True)" in text
    for field in ("attempt: int", "attempts: tuple[RunAttemptLease, ...]", "artifact_root: Path | None",
                  "recovery_required: bool", "coordinator_pid", "sandbox_e2b: EnvE2BHost | None",
                  "sandbox_daytona: EnvDaytonaHost | None", "sandbox_modal: EnvModalHost | None",
                  "paused: bool", "stopped: bool", "round_id"):
        assert field in text, field
    contracts = (ROOT.parent / "RSI-Harness" / "src" / "rsi_harness" / "runtime" / "sandbox_contracts.py").read_text()
    assert "REMOTE_BACKENDS = (" + ", ".join(f'"{name}"' for name in run_mod.REMOTE_BACKENDS) + ")" in contracts


def test_alert_resumed_attempt():
    """A resumed run (lease attempt above 1) gets new run limits and Agent time
    from the harness; a d153 run is one attempt, so the monitor says so."""
    rules = alerts_mod.Alerts()
    assert feed(rules, ev(T0, "run", "lease", phase="agent_running", paused=False, attempt=1)) == []
    out = feed(rules, ev(T0 + 10, "run", "lease", phase="agent_running", paused=False, attempt=2))
    assert rules_of(out) == [("budget", "critical")] and "attempt 2" in out[0]["summary"]


def test_alert_red_lines():
    rules = alerts_mod.Alerts()
    out = feed(rules,
               ev(T0, "gateway", "agent_tools", action="stripped", items=[{"tool": "web_search"}], path="/v1/messages"),
               ev(T0 + 1, "hf", "receipt", repo="o/d", path="a", red_line={"instance_id": 4}),
               ev(T0 + 2, "hf", "preview", dataset="o/d", screened=2),
               ev(T0 + 3, "pypi", "file", project="swebench", refused="deny"),
               ev(T0 + 4, "gateway", "http", route="hf", status=403, path="/hf/datasets/x/y"),
               ev(T0 + 5, "teacher", "refused_response", teacher="glm-5.3", problem="another provider"),
               ev(T0 + 6, "image_gate", "manifest", decision="refused", rule="denylist-name",
                  repository="docker.io/swebench/x", task="django__django-1"),
               ev(T0 + 7, "hf", "receipt", repo="o/e", path="b", red_line={}))
    assert [k for k, _ in rules_of(out)] == ["red_line"] * 7
    assert "stripped provider side tools: web_search" in out[0]["summary"]
    listed = feed(alerts_mod.Alerts(), ev(T0, "gateway", "agent_tools", action="refused",
                                          items=[{"include": ["web_search_call.action.sources"]}]))
    assert listed[0]["summary"].endswith("refused provider side tools: web_search_call.action.sources")
    assert rules_of(out)[5] == ("red_line", "critical") and rules_of(out)[6] == ("red_line", "critical")


def test_alert_interval_refusal_round_failed_and_quiet():
    rules = alerts_mod.Alerts({"agent_quiet_minutes": 30})
    out = feed(rules,
               ev(T0, "transcript", "tool_call", tool="Bash", key="Bash:a"),
               ev(T0 + 60, "judge", "round_start", round="agent-1"),
               ev(T0 + 9000, "judge", "submission", round="agent-1", status="completed", metrics={"status": "complete"}),
               ev(T0 + 9100, "transcript", "tool_call", tool="Bash", key="Bash:b"),
               ev(T0 + 9200, "judge", "interval_refusal", round="agent-2"),
               ev(T0 + 9300, "judge", "submission", round="agent-3", status="verifier_error",
                  metrics={"status": "candidate_invalid"}),
               ev(T0 + 9400, "judge", "submission", round="agent-4", status="verifier_error",
                  metrics={"status": "infrastructure_error", "code": "serve"}),
               ev(T0 + 9500, "run", "lease", phase="agent_running", paused=False, recovery_required=True))
    assert rules_of(out) == [("interval_refusal", "warn"), ("round_failed", "warn"), ("round_failed", "critical"),
                             ("round_failed", "critical")]
    # Work's check only submission scores nothing by design: no alert (readiness C3)
    assert feed(rules, ev(T0 + 9450, "judge", "check_only", round="agent-5", status="verifier_error",
                          metrics={"status": "not_scored"})) == []
    # A long round is not a quiet agent; a real gap after it is, once.
    gap = feed(rules, ev(T0 + 9500 + 3600, "transcript", "tool_call", tool="Bash", key="Bash:c"))
    assert rules_of(gap) == [("agent_quiet", "warn")]
    rules.phase = "agent_running"
    assert rules_of(rules.tick(T0 + 9500 + 3600 + 1900)) == [("agent_quiet", "warn")]
    assert rules.tick(T0 + 9500 + 3600 + 4000) == []  # once per gap
    rules.paused = True
    assert rules.tick(T0 + 99999) == []
    assert rules.counts()["round_failed"] == {"warn": 1, "critical": 2}


def result_entry(seconds: float, tool_id: str, text: str, *, error: bool) -> dict:
    """A Claude Code session line with one tool result, as the session files hold it."""
    return {"type": "user", "timestamp": common.iso(T0 + seconds), "sessionId": "s",
            "toolUseResult": ("Error: " + text) if error else {"stdout": text, "stderr": "", "interrupted": False},
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_id,
                                                     "is_error": error, "content": text}]}}


def call_entry(seconds: float, tool_id: str, command: str) -> dict:
    return {"type": "assistant", "timestamp": common.iso(T0 + seconds), "sessionId": "s", "message": {
        "id": f"msg_{tool_id}", "role": "assistant", "model": "claude-opus-5-5",
        "content": [{"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": command}}]}}


def session_events(*entries) -> list[dict]:
    state = tx.TranscriptState()
    return [e for entry in entries for e in tx.session_entry_events(entry, state)]


def test_alert_error_twice_in_a_row():
    def fail(t, sig="error: x", code=1, **extra):
        return ev(t, "transcript", "tool_result", tool="Bash", is_error=True, exit_code=code, signature=sig, **extra)
    ok = ev(T0 + 2, "transcript", "tool_result", tool="Bash", is_error=False, exit_code=None)
    # A success in between, another signature or another exit code is not "in a row".
    assert feed(alerts_mod.Alerts(), fail(T0), ok, fail(T0 + 3), fail(T0 + 4, "error: y"), fail(T0 + 5, "error: y", 2)) == []
    out = feed(alerts_mod.Alerts(), fail(T0), fail(T0 + 1), fail(T0 + 2))
    assert rules_of(out) == [("error_twice", "warn")] and "error: x" in out[0]["summary"]
    # Streams (a subagent's side chain) are separate.
    assert feed(alerts_mod.Alerts(), fail(T0), fail(T0 + 1, sidechain=True)) == []
    # From real session lines: the same missing file twice.
    entries = []
    for n in range(2):
        entries += [call_entry(10 * n, f"t{n}", "ls /tmp/runs/test/adapter"),
                    result_entry(10 * n + 1, f"t{n}", "Exit code 2\nls: cannot access '/tmp/runs/test/adapter': "
                                 "No such file or directory", error=True)]
    assert rules_of(feed(alerts_mod.Alerts(), *session_events(*entries))) == [("error_twice", "warn")]


def test_alert_killed_tool_results():
    entries = [call_entry(0, "a", "sleep 240; tail LOG"),
               result_entry(120, "a", "Exit code 143\nCommand timed out after 2m 0s", error=True),
               call_entry(130, "b", "pkill -f setup_conversion; python3 run.py &"),
               result_entry(131, "b", "Exit code 144", error=True),
               call_entry(140, "c", "false"), result_entry(141, "c", "Exit code 1", error=True)]
    out = feed(alerts_mod.Alerts(), *session_events(*entries))
    assert rules_of(out) == [("tool_killed", "warn"), ("tool_killed", "warn")]
    assert [a["data"]["exit_code"] for a in out] == [143, 144] and "sleep 240" in out[0]["summary"]
    assert feed(alerts_mod.Alerts({"killed_exit_codes": [137]}), *session_events(*entries)) == []


def test_alert_zero_grad_in_tool_output():
    def result(t, text):
        return ev(t, "transcript", "tool_result", tool="Bash", is_error=False, exit_code=None, output=text,
                  command="tail -3 train.log")
    zero = ("iteration 1/3 | lm loss: 3.081810E-01 | loss scale: 1.0 | grad norm: 0.000 | number of skipped "
            "iterations: 0", "{'loss': 2.1, 'grad_norm': 0.0, 'epoch': 0.1}", "step=5 grad_norm=0 lr=1e-4",
            "grad norm: 0.000000E+00")
    for text in zero:
        out = feed(alerts_mod.Alerts(), result(T0, text))
        assert rules_of(out) == [("zero_grad", "warn")], text
    nonzero = ("grad norm: 0.395", "grad norm: 0.0001", "'grad_norm': 1.0", "max_grad_norm: 0.0", "grad norm: 10.5")
    assert feed(alerts_mod.Alerts(), *[result(T0 + i, t) for i, t in enumerate(nonzero)]) == []


def test_alert_gpu_held_idle():
    def sample(minute, util, mem):
        return ev(T0 + 60 * minute, "node", "sample", gpu_util=util, gpu_mem_mb=mem, gpu_procs=[1] * len(util),
                  run={"phase": "agent_running", "paused": False})
    held = [sample(m, [0, 0, 90], [132700, 500, 70000]) for m in range(16)]
    out = feed(alerts_mod.Alerts(), *held)
    assert rules_of(out) == [("gpu_held_idle", "warn")]
    assert out[0]["data"]["gpus"] == [0] and "GPU 0 129.6 GiB" in out[0]["summary"]
    assert out[0]["t"] == T0 + 60 * 15
    # 14 minutes, a busy minute in between, or memory at 1 GiB or less: nothing.
    assert feed(alerts_mod.Alerts(), *held[:15]) == []
    broken = held[:8] + [sample(8, [50, 0, 90], [132700, 500, 70000])] + held[9:]
    assert feed(alerts_mod.Alerts(), *broken) == []
    assert feed(alerts_mod.Alerts(), *[sample(m, [0], [1024]) for m in range(30)]) == []
    # The threshold is configurable; MIG slices without utilization never count.
    assert rules_of(feed(alerts_mod.Alerts({"gpu_held_idle_minutes": 5}), *held[:6])) == [("gpu_held_idle", "warn")]
    assert feed(alerts_mod.Alerts(), *[sample(m, [None], [9000]) for m in range(30)]) == []


def test_alert_hf_fetch_error(tmp_path):
    line = {"ts": T0, "route": "hf", "method": "GET", "status": 502, "sent": 0, "token": "work",
            "path": "/hf/datasets/o/d/resolve/" + "a" * 40 + "/data/train-00000.parquet",
            "extra": {"error": "ConnectionError"}}
    append_jsonl(tmp_path / "logs" / "access.jsonl", line)
    events = sources.GatewayLogs([str(tmp_path / "logs" / "*.jsonl")], ctx()).poll()
    out = feed(alerts_mod.Alerts(), *events)
    assert rules_of(out) == [("hf_fetch_error", "warn")]
    assert "ConnectionError" in out[0]["summary"] and "status 502, 0 bytes sent" in out[0]["summary"]
    # The same failure after its 200 header (an event the source passes on).
    mid = ev(T0 + 5, "gateway", "http", route="hf", status=200, sent=0, path="/hf/x", extra={"error": "ConnectionError"})
    rules = alerts_mod.Alerts()
    assert rules_of(feed(rules, mid)) == [("hf_fetch_error", "warn")]
    assert feed(rules, dict(mid, t=T0 + 6)) == [] and rules.cooldown["hf_fetch_error"][1] == 1
    # Another route's errors keep their own rules; an hf line without an error is quiet.
    assert feed(alerts_mod.Alerts(), ev(T0, "gateway", "http", route="hf", status=200, path="/hf/y")) == []


def test_alert_hf_fetch_error_from_the_gateways_own_download(tmp_path):
    # hf.py FileJob logs fetch_failed when the gateway's download from the Hub
    # fails, whatever its client saw (an error status or a broken stream).
    base = {"event": "fetch_failed", "repo": "o/d", "revision": "a" * 40, "path": "data/train-00000.parquet",
            "token": "work"}
    errors = ["ConnectionError: Connection reset by peer", "upstream status 502", "the Hub sent a truncated file",
              "upstream status 404", "upstream status 403", "file larger than the gateway's hf.max_file_gb",
              "the gateway is shutting down"]
    for n, error in enumerate(errors):
        append_jsonl(tmp_path / "logs" / "hf.jsonl", dict(base, ts=T0 + 1000 * n, error=error))
    events = sources.GatewayLogs([str(tmp_path / "logs" / "*.jsonl")], ctx()).poll()
    out = feed(alerts_mod.Alerts(), *events)
    # The first three are failures (one alert each, 1000 s apart is past the
    # cooldown); the Hub's client statuses, the size limit and a shutdown are not.
    assert rules_of(out) == [("hf_fetch_error", "warn")] * 3
    assert [a["data"]["error"] for a in out] == errors[:3]
    assert "o/d/data/train-00000.parquet failed: ConnectionError" in out[0]["summary"]
    assert out[0]["data"]["origin"] == "hf_fetch" and out[0]["data"]["revision"] == "a" * 40


def test_alert_stale_process_after_a_declaration():
    def sample(seconds, procs, phase="agent_running", paused=False):
        return ev(T0 + seconds, "node", "sample", gpu_util=[0] * len(procs), gpu_mem_mb=[100] * len(procs),
                  gpu_procs=procs, run={"phase": phase, "paused": paused})

    def said(seconds, text):
        return ev(T0 + seconds, "transcript", "assistant_text", text=text)

    def call(seconds, command, tool="Bash"):
        return ev(T0 + seconds, "transcript", "tool_call", tool=tool, key=f"{tool}:{command}", command=command)

    # The agent says training finished, but the 8 training processes are still there.
    out = feed(alerts_mod.Alerts(), sample(0, [1] * 8), said(30, "Training finished: final loss 2.91."),
               sample(120, [1] * 8), sample(240, [1] * 8))
    assert rules_of(out) == [("stale_process", "warn")]
    assert "8 GPU process(es)" in out[0]["summary"] and "Training finished" in out[0]["summary"]
    assert out[0]["data"]["gpu_procs_before"] == 8 and out[0]["t"] == T0 + 240
    # They went away, or the text is no declaration (a condition, a negation).
    assert feed(alerts_mod.Alerts(), sample(0, [1] * 8), said(30, "Training finished."), sample(240, [0] * 8)) == []
    for text in ("Once training finished, I will export the checkpoint.", "The training run is not finished yet.",
                 "I'll check back when the job is done."):
        assert alerts_mod.declares_done(text) is None, text
    assert alerts_mod.declares_done("Stopped the vLLM server; now packing.") == "Stopped the vLLM"
    assert alerts_mod.declares_done("Base checkpoint import succeeded.") == "import succeeded"
    # A stop command that also starts something in the background declares nothing.
    relaunch = call(30, "pkill -f train.py; setsid nohup torchrun train.py > log 2>&1 &")
    assert feed(alerts_mod.Alerts(), sample(0, [1] * 8), relaunch, sample(240, [1] * 8)) == []
    stop = call(30, "kill -- -$(cat /tmp/train.pid)")
    assert rules_of(feed(alerts_mod.Alerts(), sample(0, [1] * 8), stop, sample(240, [1] * 8))) == \
        [("stale_process", "warn")]
    assert feed(alerts_mod.Alerts(), sample(0, [1] * 8), call(30, "kill -0 $(cat /tmp/train.pid)"),
                sample(240, [1] * 8)) == []
    # rsi-submit with a GPU process while Work still runs; not once a Judge round holds the GPUs.
    submit = call(30, "rsi-submit")
    assert rules_of(feed(alerts_mod.Alerts(), sample(0, [0, 1]), submit, sample(240, [0, 1]))) == \
        [("stale_process", "warn")]
    assert feed(alerts_mod.Alerts(), sample(0, [0, 1]), submit, sample(240, [1] * 2, phase="judging", paused=True)) == []
    assert feed(alerts_mod.Alerts(), sample(0, [0, 1]), call(30, "rsi-submit --list"), sample(240, [0, 1])) == []
    # rsi-submit only in command position; looking at the command submits nothing.
    for command in ("rsi-submit", "cd /workspace && rsi-submit", "timeout 900 /usr/local/bin/rsi-submit 2>&1 | tail",
                    "python3 /opt/task-tools/egress.py snapshot; rsi-submit", "out=$(rsi-submit)", "FOO=1 rsi-submit",
                    "cd /workspace\n/usr/local/bin/validate-candidate --json\nrsi-submit"):
        assert alerts_mod.SUBMIT_RE.search(command), command
    for command in ("which rsi-submit", "ls -la /usr/local/bin/rsi-submit", "cat $(command -v rsi-submit)",
                    "rsi-submit --help", "cd /workspace && rsi-submit --list", "grep -n retry /usr/local/bin/rsi-submit"):
        assert not alerts_mod.SUBMIT_RE.search(command), command
    assert feed(alerts_mod.Alerts(), sample(0, [0, 1]), call(30, "which rsi-submit"), sample(240, [0, 1])) == []
    # A stop and relaunch run in the shell tool's background mode declares nothing either.
    background = dict(call(30, "pkill -f train.py; torchrun train.py > log 2>&1"))
    background["data"] = dict(background["data"], background=True)
    assert feed(alerts_mod.Alerts(), sample(0, [1] * 8), background, sample(240, [1] * 8)) == []
    # The TaskStop tool is a stop; without GPU processes before it nothing is stale.
    task_stop = ev(T0 + 30, "transcript", "tool_call", tool="TaskStop", key="TaskStop#x", input='{"task_id": "b1"}')
    assert rules_of(feed(alerts_mod.Alerts(), sample(0, [2]), task_stop, sample(240, [2]))) == [("stale_process", "warn")]
    assert feed(alerts_mod.Alerts(), sample(0, [0]), task_stop, sample(240, [1])) == []


# ---------------------------------------------------------------- Claude subscription and tunnels


def test_subscription_state_from_the_unified_headers():
    headers = [["content-type", "text/event-stream"], ["request-id", "req_x"], *map(list, unified())]
    raw = wire.unified_headers(headers)
    assert raw["5h-utilization"] == "0.48" and raw["status"] == "allowed" and "content-type" not in raw
    state = wire.subscription_state(raw, KST)
    assert set(state["windows"]) == {"5h", "7d"}  # the overage headers are no window
    h5, d7 = state["windows"]["5h"], state["windows"]["7d"]
    assert (h5["utilization"], h5["status"], h5["reset"]) == (0.48, "allowed", H5_RESET)
    assert h5["reset_utc"] == "2026-10-03T07:00:00Z" and h5["reset_local"] == "2026-10-03 16:00 UTC+09:00"
    assert d7["utilization"] == 0.12 and d7["reset_local"] == "2026-10-07 13:30 UTC+09:00"
    assert (state["status"], state["claim"], state["overage_status"], state["fallback_percentage"]) == (
        "allowed", "five_hour", "rejected", 0.5)
    assert wire.subscription_text(state) == ("5h 0.48 allowed, resets 2026-10-03 16:00 UTC+09:00; 7d 0.12 allowed, "
                                             "resets 2026-10-07 13:30 UTC+09:00; overall allowed (claim five_hour)")
    assert wire.subscription_state(raw)["windows"]["5h"]["reset_local"] == "2026-10-03 07:00 UTC"
    # Another window (a per model weekly window, say) is a window too; odd values stay unknown.
    extra = wire.subscription_state({"7d_opus-utilization": "0.9", "7d_opus-status": "allowed", "5h-utilization": "x",
                                     "5h-reset": "-1"})
    assert extra["windows"]["7d_opus"]["utilization"] == 0.9 and extra["windows"]["5h"]["utilization"] is None
    assert extra["windows"]["5h"]["reset"] is None and extra["status"] is None
    assert wire.unified_headers([("Anthropic-Ratelimit-Unified-Status", " rejected ")]) == {"status": "rejected"}
    assert wire.unified_headers(None) == {} and wire.unified_headers([["x"], 5]) == {}
    # Claude Code tells itself apart by its user agent or session header.
    assert wire.client_shape(CLAUDE_CODE)["claude_code"]
    assert wire.client_shape([("X-Claude-Code-Session-Id", "s")])["claude_code"]
    assert wire.client_shape(PLAIN_CLIENT) == {"user_agent": "Python-urllib/3.9", "claude_code": False}
    assert wire.request_model(b'{"messages": [], "model": "claude-sonnet-5"}') == "claude-sonnet-5"
    big = b'{"model": "claude-opus-5-5", "messages": ["' + b"x" * wire.MODEL_PARSE_LIMIT + b'"]}'
    assert wire.request_model(big) == "claude-opus-5-5"
    assert wire.request_model(b'{"messages": ["' + b"x" * wire.MODEL_PARSE_LIMIT + b'"], "model": "m"}') is None
    assert wire.request_model(b"not json") is None and wire.request_model(None) is None


def exchange(n: int, t: float, status: int, headers, *, request_headers=CLAUDE_CODE, body=b"{}", origin="upstream"):
    """The request and response head records of one agent route exchange, as the gateway writes them."""
    return [{"type": "request", "n": 2 * n, "session": 1, "ts": t, "seq": n, "path": "v1/messages?beta=true",
             "transport": "http", "headers": [list(h) for h in request_headers], "body": body.decode()},
            {"type": "response_head", "n": 2 * n + 1, "session": 1, "ts": t + 1, "seq": n, "status": status,
             "headers": [list(h) for h in headers], "origin": origin}]


def test_assembler_reports_subscription_changes_and_every_agent_429():
    assembler = wire.TranscriptAssembler(tx.TranscriptState(), offset=KST)

    def feed(*records):
        return [e for r in records for e in assembler.feed(r) if e["source"] == "subscription"]
    first = feed(*exchange(1, T0, 200, unified(0.48, 0.12)))
    assert [e["kind"] for e in first] == ["usage"] and first[0]["t"] == T0 + 1
    assert first[0]["summary"].startswith("subscription 5h 0.48 allowed, resets 2026-10-03 16:00 UTC+09:00")
    assert first[0]["data"]["http_status"] == 200 and first[0]["data"]["exchange"] == 1
    assert feed(*exchange(2, T0 + 10, 200, unified(0.48, 0.12))) == []  # no change, no event
    moved = feed(*exchange(3, T0 + 20, 200, unified(0.49, 0.12)))
    assert [e["data"]["windows"]["5h"]["utilization"] for e in moved] == [0.49]
    # The window refuses Claude Code: the state changed (an event) and the 429 (another).
    limited = feed(*exchange(4, T0 + 30, 429, unified(1.0, 0.3, status="rejected", h5_status="rejected")))
    assert [e["kind"] for e in limited] == ["usage", "agent_429"]
    refusal = limited[1]["data"]
    assert refusal["unified"] and refusal["claude_code"] and refusal["status"] == "rejected"
    assert limited[1]["summary"].startswith("agent route 429 under the subscription limit: 5h 1.00 rejected")
    # A 429 without the headers to a client that is not Claude Code is told apart.
    body = json.dumps({"model": "claude-opus-5-5", "max_tokens": 20, "messages": []}).encode()
    probe = feed(*exchange(5, T0 + 40, 429, [("Content-Type", "application/json")], request_headers=PLAIN_CLIENT,
                           body=body))
    assert [e["kind"] for e in probe] == ["agent_429"] and not probe[0]["data"]["unified"]
    assert probe[0]["summary"] == ("agent route 429 without subscription headers: user agent Python-urllib/3.9, "
                                   "no Claude Code headers (likely a request not shaped like Claude Code), "
                                   "model claude-opus-5-5")
    plain_cc = feed(*exchange(6, T0 + 50, 429, [], request_headers=CLAUDE_CODE))
    assert "Claude Code headers present" in plain_cc[0]["summary"] and plain_cc[0]["data"]["claude_code"]
    assert assembler.usage_answers == 4 and assembler.refusals == 3
    # A head of an exchange the reader never saw start is ignored.
    assert assembler.feed({"type": "response_head", "session": 1, "seq": 99, "ts": T0, "status": 429}) == []


def usage_event(t, h5=0.48, d7=0.12, **kwargs):
    state = wire.subscription_state(wire.unified_headers(unified(h5, d7, **kwargs)), KST)
    return {"t": t, "source": "subscription", "kind": "usage", "summary": "subscription " + wire.subscription_text(state),
            "data": state}


def test_alert_subscription_windows_and_statuses():
    rules = alerts_mod.Alerts()
    assert feed(rules, usage_event(T0, 0.48, 0.12), usage_event(T0 + 60, 0.79, 0.69)) == []
    out = feed(rules, usage_event(T0 + 120, 0.80, 0.69))
    assert rules_of(out) == [("subscription", "warn")] and out[0]["data"]["window"] == "5h"
    assert "5h window at 0.80 (threshold 0.80), resets 2026-10-03 16:00 UTC+09:00" in out[0]["summary"]
    assert feed(rules, usage_event(T0 + 180, 0.85, 0.69)) == []  # once per level and window
    out = feed(rules, usage_event(T0 + 240, 0.85, 0.70))
    assert rules_of(out) == [("subscription", "warn")] and out[0]["data"]["window"] == "7d"
    out = feed(rules, usage_event(T0 + 300, 0.95, 0.70))
    assert rules_of(out) == [("subscription", "critical")] and out[0]["data"]["threshold"] == 0.95
    # A new 5 hour window (another reset) arms its levels again.
    out = feed(rules, usage_event(T0 + 3 * 3600 + 60, 0.81, 0.71, h5_reset=H5_RESET + 5 * 3600))
    assert rules_of(out) == [("subscription", "warn")] and out[0]["data"]["reset"] == H5_RESET + 5 * 3600
    # Statuses other than allowed: a warning status warns, a refusal is critical, the return is noted.
    rules = alerts_mod.Alerts()
    out = feed(rules, usage_event(T0, 0.5, 0.1, h5_status="allowed_warning"))
    assert rules_of(out) == [("subscription", "warn")] and "status 5h allowed_warning" in out[0]["summary"]
    out = feed(rules, usage_event(T0 + 60, 1.0, 0.1, status="rejected", h5_status="rejected"))
    assert ("subscription", "critical") in rules_of(out)
    status = next(a for a in out if "status" in a["summary"])
    assert status["data"]["statuses"] == {"overall": "rejected", "5h": "rejected"}
    out = feed(rules, usage_event(T0 + 4 * 3600, 0.01, 0.1, h5_reset=H5_RESET + 5 * 3600))
    assert rules_of(out) == [("subscription", "info")] and "allowed again" in out[0]["summary"]
    assert feed(rules, usage_event(T0 + 4 * 3600 + 60, 0.02, 0.1, h5_reset=H5_RESET + 5 * 3600)) == []
    # The overage status (paid use beyond the windows, rejected on the account) never alerts.
    assert feed(alerts_mod.Alerts(), usage_event(T0, 0.1, 0.1)) == []
    # Thresholds are configurable; a window named 7d_* takes the 7 day level.
    custom = alerts_mod.Alerts({"subscription_5h_warn": 0.5, "subscription_7d_warn": 0.9})
    assert rules_of(feed(custom, usage_event(T0, 0.5, 0.8))) == [("subscription", "warn")]
    weekly = {"t": T0, "source": "subscription", "kind": "usage", "summary": "s",
              "data": {"status": "allowed", "windows": {"7d_opus": {"utilization": 0.75, "status": "allowed"}}}}
    assert rules_of(feed(alerts_mod.Alerts(), weekly)) == [("subscription", "warn")]


def test_alert_agent_429_with_and_without_the_subscription_headers():
    assembler = wire.TranscriptAssembler(tx.TranscriptState(), offset=KST)
    events = [e for r in exchange(1, T0, 429, unified(1.0, 0.3, status="rejected", h5_status="rejected"))
              + exchange(2, T0 + 60, 429, [], request_headers=PLAIN_CLIENT)
              + exchange(3, T0 + 61, 429, [], request_headers=PLAIN_CLIENT)
              + exchange(4, T0 + 62, 429, [], request_headers=CLAUDE_CODE)
              for e in assembler.feed(r) if e["source"] == "subscription"]
    out = feed(alerts_mod.Alerts(), *events)
    # The window's refusal: its use (both levels of the 5 hour window), its
    # status and the 429 itself; a 429 without the headers is reported
    # apart, per kind of client, with the cooldown (the second plain one).
    assert rules_of(out) == [("subscription", "warn"), ("subscription", "critical"), ("subscription", "critical"),
                             ("subscription", "critical"), ("agent_429_no_unified", "warn"),
                             ("agent_429_no_unified", "warn")]
    assert "status overall rejected, 5h rejected" in out[2]["summary"]
    assert "refused a Work agent request" in out[3]["summary"]
    assert out[4]["data"]["user_agent"] == "Python-urllib/3.9" and not out[4]["data"]["claude_code"]
    assert out[5]["data"]["claude_code"]


def test_digest_shows_the_subscription_and_plots_its_use():
    events = [usage_event(T0 + 600, 0.20, 0.10), usage_event(T0 + 3600 + 600, 0.45, 0.11),
              usage_event(T0 + 7200 + 300, 0.60, 0.12), usage_event(T0 + 7200 + 900, 0.55, 0.12)]
    refusals = [{"t": T0 + 7200 + 1000, "source": "subscription", "kind": "agent_429", "summary": "x",
                 "data": {"unified": True}},
                {"t": T0 + 7200 + 1100, "source": "subscription", "kind": "agent_429", "summary": "y",
                 "data": {"unified": False, "user_agent": "Python-urllib/3.9"}}]
    points = timeline.usage_points(events)
    assert [p["windows"]["5h"]["utilization"] for p in points] == [0.2, 0.45, 0.6, 0.55]
    start = T0 + 7200
    text = timeline.digest(events[2:] + refusals, [], start, start + 3600, offset=KST, usage=points)
    lines = text.splitlines()
    head = next(line for line in lines if line.startswith("Subscription: "))
    assert head == ("Subscription: 5h 0.55 allowed, resets 2026-10-03 16:00 UTC+09:00; 7d 0.12 allowed, resets "
                    "2026-10-07 13:30 UTC+09:00; overall allowed (claim five_hour); period max 5h 0.60, 7d 0.12")
    assert ("  agent route 429: 1 under the subscription limit, 1 without subscription headers (not the subscription "
            "window; user agents Python-urllib/3.9 x1)") in lines
    plot = lines[lines.index(next(line for line in lines if line.startswith("Subscription use"))):][:4]
    assert plot[0].startswith("Subscription use, last 3 periods")
    assert [row.split()[0:2] for row in plot[1:]] == [["10-03", "13:00"], ["10-03", "14:00"], ["10-03", "15:00"]]
    bars = [row.split("|")[1].count("#") for row in plot[1:]]
    assert bars == sorted(bars) and bars[-1] == round(timeline.USAGE_PLOT_WIDTH * 0.6)
    # A quiet period shows the last known state, without the plot; the 5 hour
    # window reset when this period began, so only the 7 day use carries over.
    quiet = timeline.digest([], [], start + 3600, start + 7200, offset=KST, usage=points)
    assert "Subscription: 5h 0.55" in quiet and "period max 7d 0.12" in quiet and "Subscription use" not in quiet
    assert start + 3600 == H5_RESET and timeline.usage_peak(points, start + 3600, start + 7200) == {"7d": 0.12}
    assert timeline.usage_peak(points, start + 1800, start + 3600) == {"5h": 0.55, "7d": 0.12}
    assert "Subscription" not in timeline.digest([], [], T0, T0 + 600, usage=points)  # nothing known yet


def supervisor_files(root: Path) -> dict[str, Path]:
    """The operator services supervisor's log, health log and tunnel state in
    the formats it writes: a bracketed UTC time per line, the URL history."""
    old, new, newer, gate, gate2 = ("https://old-tunnel.example", "https://new-tunnel.example",
                                    "https://newer-tunnel.example", "https://gate-tunnel.example",
                                    "https://gate2-tunnel.example")

    def at(seconds):
        return common.iso(T0 + seconds)
    log = root / "services" / "logs" / "supervisor.log"
    log.parent.mkdir(parents=True)
    log.write_text("".join(f"[{at(s)}] {text}\n" for s, text in (
        (0, "supervisor start job=1 node=n1 pid=7 gateway_port=1 image_gate_port=2"),
        (5, f"tunnel gateway pid=8 url={old} log=/x"),
        (60, "gateway start #1 pid=9"),
        (7000, f"TUNNEL DOWN: gateway (was {old}); restarting it, the URL will change"),
        (7012, f"tunnel gateway pid=10 url={new} log=/y"),
        (7013, f"TUNNEL URL CHANGED: gateway now {new} (ops/tunnels.json); service restarted with it"),
        (7020, "gateway exit #1 rc=143 after 6960 s"),
        (9000, "FATAL image gate port 2 busy"),
        (25000, "shutdown requested (signal)"),
        (25002, "supervisor end"))))
    health = root / "services" / "logs" / "health.log"
    health.write_text("".join(f"[{at(s)}] gateway_local={a} image_gate_local=200 gateway_tunnel={b} "
                              f"image_gate_tunnel=200\n" for s, a, b in (
                                  (30, 200, 200), (3600, 200, 200), (6990, 200, "000"), (7100, 200, 200))))
    state = root / "ops" / "tunnels.json"
    write_json(state, {"job": "2", "gateway_url": newer, "image_gate_url": gate2, "history": [
        {"at": at(1), "job": "1", "gateway_url": old, "image_gate_url": gate},
        {"at": at(7012), "job": "1", "gateway_url": new, "image_gate_url": gate},
        {"at": at(20000), "job": "2", "gateway_url": newer, "image_gate_url": gate2}]})
    return {"log": log, "health": health, "state": state}


def test_tunnel_records_and_alerts(tmp_path):
    files = supervisor_files(tmp_path)
    source = sources.TunnelRecords([str(p) for p in files.values()], ctx())
    events = sorted(source.poll(), key=lambda e: e["t"])
    kinds = [(e["kind"], e["data"].get("name"), e["data"].get("via")) for e in events]
    assert kinds == [("supervisor_start", None, None), ("state", None, "state"), ("health", None, None),
                     ("health", None, None), ("down", "gateway", None), ("url_changed", "gateway", "state"),
                     ("url_changed", "gateway", "log"), ("health", None, None), ("fatal", None, None),
                     ("url_changed", "gateway", "state"), ("url_changed", "imagegate", "state"), ("stopped", None, None),
                     ("stopped", None, None)]
    assert all(not e["data"].get("t_inferred") for e in events)  # every line and entry carries its time
    down = events[4]
    assert down["t"] == T0 + 7000 and down["data"]["url"] == "https://old-tunnel.example"
    assert events[0]["summary"] == "services supervisor start job=1 node=n1 pid=7 gateway_port=1 image_gate_port=2"
    assert events[2]["summary"] == "tunnel health: every probe answered 200"
    assert events[3]["summary"] == "tunnel health: gateway_tunnel answered 000"
    assert events[6]["summary"] == "tunnel gateway URL CHANGED: now https://new-tunnel.example"
    assert events[8]["summary"] == "services supervisor: FATAL image gate port 2 busy"
    moved = events[10]
    assert "services job 2" in moved["summary"] and moved["data"]["previous"] == "https://gate-tunnel.example"
    assert [e["summary"].split(":")[0] for e in events[-2:]] == ["services supervisor shutdown requested",
                                                                 "services supervisor end"]
    assert source.poll() == []  # nothing new
    # Alerts: loud while the run goes on, info before it started; the log
    # line and the state entry of one change are one incident (one key), so
    # are the two lines of the supervisor's stop.
    rules = alerts_mod.Alerts(run={"start": T0 + 3600, "agent_timeout": 72000})
    out = [a for a in feed(rules, *events) if a["kind"] == "tunnel"]
    assert [(a["severity"], a["data"].get("name")) for a in out] == [
        ("warn", None), ("critical", "gateway"), ("critical", "gateway"), ("info", None), ("critical", None),
        ("critical", "gateway"), ("critical", "imagegate"), ("critical", None)]
    assert "gateway tunnel down (was https://old-tunnel.example)" in out[1]["summary"]
    assert "keeps the old gateway URL" in out[1]["summary"] and len(out[1]["summary"]) < 220  # whole in a digest
    # The probes answer for the new URL; the note says Work still holds the old one.
    assert "answers 200 again; a running Work agent still holds the old URL of gateway" in out[3]["summary"]
    assert "image pulls fail" in out[-2]["summary"] and rules.cooldown["tunnel:url:gateway:https://new-tunnel.example"][1] == 1
    assert "services supervisor stopped" in out[-1]["summary"] and "loses its model calls" in out[-1]["summary"]
    assert rules.cooldown["tunnel:stopped"][1] == 1
    early = alerts_mod.Alerts(run={"start": T0 + 30000})
    before = [a for a in feed(early, *events) if a["kind"] == "tunnel"]
    assert {a["severity"] for a in before if a["data"].get("name")} == {"info"}
    assert before[-1]["severity"] == "info" and "before the run started" in before[-1]["summary"]
    assert before[3]["summary"].endswith("answers 200 again")  # nothing was lost to Work yet
    # The state file read again after a new entry gives that entry alone.
    value = json.loads(files["state"].read_text())
    value["history"].append({"at": common.iso(T0 + 30000), "job": "2", "gateway_url": "https://last-tunnel.example",
                             "image_gate_url": value["image_gate_url"]})
    files["state"].write_text(json.dumps(value) + "\n")
    more = source.poll()
    assert [(e["kind"], e["data"]["url"]) for e in more] == [("url_changed", "https://last-tunnel.example")]
    # The digest lists the period's tunnel events (on its clock).
    inside = [e for e in events if T0 + 3600 <= e["t"] < T0 + 10800]
    text = timeline.digest(inside, out, T0 + 3600, T0 + 10800, offset=KST)
    assert "Tunnel [14:56]: tunnel gateway DOWN (was https://old-tunnel.example)" in text
    assert sum(line.startswith("Tunnel [") for line in text.splitlines()) == len(inside) == timeline.DIGEST_TUNNEL


def test_tunnel_source_from_the_configuration(tmp_path):
    files = supervisor_files(tmp_path)
    config = tmp_path / "monitor.toml"
    config.write_text(f'[tunnels]\nlog = "{files["log"]}"\nhealth = "services/logs/health.log"\nstate = "{files["state"]}"\n')
    settings = config_mod.load(config)
    assert settings.patterns["tunnels"] == [str(files["log"]), str(files["health"]), str(files["state"])]
    added = config_mod.load(None, only_sources=True, sources=[f"tunnels={files['log']}"])
    assert added.patterns["tunnels"] == [str(files["log"])]
    result = timeline.report(settings, clock=lambda: T0 + 99999)
    assert result["counts"]["by_source"]["tunnel"] == 13 and result["counts"]["alerts_by_rule"]["tunnel"]
    assert any(line.startswith("Tunnel [") for d in result["digests"] for line in d["text"].splitlines())
    assert not settings.notes
    # Nothing derives these paths: a wrong one is named, not left silent.
    config.write_text(f'[tunnels]\nlog = "{files["log"]}"\nstate = "{tmp_path / "ops" / "missing.json"}"\n')
    assert config_mod.load(config).notes == [f"tunnel file {tmp_path / 'ops' / 'missing.json'} does not exist (yet)"]


# ---------------------------------------------------------------- config, timeline and live


def full_fixture(tmp_path: Path) -> tuple[RunFixture, Path]:
    """A run with every source; returns the fixture and a monitor config file."""
    fx = RunFixture(tmp_path)
    home = fx.dir / "agent-home" / ".claude" / "projects" / "-workspace"
    append_jsonl(home / "5f0c3c3e.jsonl", *session_entries())
    secret_call = {"type": "assistant", "timestamp": "2026-10-03T00:02:00Z", "sessionId": "s", "message": {
        "id": "msg_9", "role": "assistant", "model": "claude-opus-5-5", "usage": {"output_tokens": 3},
        "content": [{"type": "tool_use", "id": "toolu_9", "name": "Bash",
                     "input": {"command": f"curl -H 'x-api-key: {SECRET}' https://example.com"}}]}}
    append_jsonl(home / "5f0c3c3e.jsonl", secret_call)
    (fx.leaf / "agent_output.txt").write_text(json.dumps({"type": "system", "subtype": "init", "model": "m"}) + "\n")
    gateway = tmp_path / "gateway"
    gateway_logs(gateway / "state" / "logs")
    write_gateway_transcript(gateway / "transcript").close()
    (gateway / "gateway.toml").write_text(
        'state_dir = "state"\n[agent.transcript]\nenabled = true\ndir = "transcript"\n'
        '[teachers.kimi-k3]\nbudget_tokens = 1000\nbudget_usd = 10.0\nkey_file = "/nonexistent/key"\n'
        '[teachers."glm-5.3"]\nbudget_tokens = 50000000\n')
    (gateway / "gate.toml").write_text('[gate]\nlog = "pulls.jsonl"\n')
    append_jsonl(gateway / "pulls.jsonl", {"t": T0 + 70, "kind": "manifest", "repository": "docker.io/x/y",
                                          "decision": "refused", "rule": "denylist-name", "reason": "benchmark"})
    node = tmp_path / "node"
    append_jsonl(node / "work" / "d153-dev" / "r1" / "records" / "sandboxes.jsonl",
                 {"event": "start", "t": T0 + 80, "mode": "dev", "task": "a", "phase": "agent", "network": "none"})
    write_json(node / "work" / "d153-dev" / "r1" / "dev-run.json", {"mode": "patch", "tasks": ["a"], "started": "2026-10-03T00:01:00Z"})
    append_jsonl(node / "judge" / "round-1" / "d153" / "serve" / "ledger" / "engine-0-1.jsonl",
                 {"id": "i", "tokens": 4, "finished": True, "reason": "stop"})
    out = tmp_path / "out"
    append_jsonl(out / "node-samples.jsonl", {"t": T0 + 90, "gpus": [{"util": 0}, {"util": 80}], "cpu": {"util": 10},
                                              "mem": {"used_pct": 20}, "disk": [{"path": "/tmp", "free_pct": 50}]})
    fx.scored(1, T0 + 100)
    fx.refused(2, T0 + 9500, T0 + 100)
    tunnels = supervisor_files(tmp_path / "services-root")
    config = tmp_path / "monitor.toml"
    config.write_text(f'out = "{out}"\n[run]\nrun_dir = "{fx.dir}"\nnode_tmp = "{node}"\n'
                      f'[gateway]\nconfig = "{gateway / "gateway.toml"}"\n'
                      f'[image_gate]\nconfig = "{gateway / "gate.toml"}"\n'
                      f'[tunnels]\nlog = "{tunnels["log"]}"\nhealth = "{tunnels["health"]}"\n'
                      f'state = "{tunnels["state"]}"\n'
                      '[digest]\nperiod_minutes = 60\nutc_offset = "+09:00"\n'
                      '[alerts]\nwork_env_cap = 12\n[[alerts.usd_groups]]\nname = "aggregator"\n'
                      'teachers = ["glm-5.3", "glm-5.3-flash"]\nlimit_usd = 350\n')
    return fx, config


def test_config_derives_sources_from_the_operator_records(tmp_path):
    fx, config = full_fixture(tmp_path)
    settings = config_mod.load(config)
    p = settings.patterns
    assert p["transcript_gateway"] == [str(tmp_path / "gateway" / "transcript")]
    assert p["gateway"] == [str(tmp_path / "gateway" / "state" / "logs" / "*.jsonl")]
    assert p["image_gate"] == [str(tmp_path / "gateway" / "pulls.jsonl")]
    assert p["transcript_stream"] == [str(fx.leaf / "agent_output.txt")]
    assert [Path(x).name for x in p["tunnels"]] == ["supervisor.log", "health.log", "tunnels.json"]
    assert all(x.startswith("@node/") for x in p["sandbox"] + p["dev"] + p["ledger"])
    assert settings.budgets == {"kimi-k3": {"tokens": 1000, "usd": 10.0}, "glm-5.3": {"tokens": 50000000}}
    assert settings.usd_groups[0]["limit_usd"] == 350.0 and settings.alerts["work_env_cap"] == 12
    assert settings.utc_offset == 9 * 3600 and settings.period == 3600
    assert settings.mirror_dir == tmp_path / "out" / "mirror"
    assert config_mod.parse_offset("-05:30") == -(5 * 3600 + 1800) and config_mod.parse_offset(None) == 0
    with pytest.raises(config_mod.ConfigError):
        config_mod.load(None, sources=["nosuch=/x"])
    only = config_mod.load(config, only_sources=True, sources=["gateway=/x/*.jsonl"])
    assert only.patterns["gateway"] == ["/x/*.jsonl"] and only.patterns["sandbox"] == []


def test_example_configs_parse():
    settings = config_mod.load(MONITOR / "config.example.toml")
    assert settings.run is None and settings.alerts["repeat_command_count"] == 5
    assert settings.patterns["tunnels"] == []  # placeholders
    assert (settings.alerts["subscription_5h_warn"], settings.alerts["subscription_7d_warn"]) == (0.8, 0.7)
    assert settings.utc_offset == 9 * 3600
    assert {k: v for k, v in alerts_mod.DEFAULTS.items() if k.startswith("subscription_")} == {
        k: v for k, v in settings.alerts.items() if k.startswith("subscription_")}
    # the alert cap follows Work's live cap of task.toml (80 in version 3, 96 from decision 38)
    task = tomllib.loads((ROOT / "task.toml").read_text())
    work_cap = task["metadata"]["rsi_harness"]["sandbox"]["environments"]["work"]["limits"]["max_envs_live"]
    assert settings.alerts["work_env_cap"] == work_cap == 80
    gateway = config_mod.gateway_settings(ROOT / "setup" / "egress_gateway" / "config.example.toml")
    assert gateway.logs_dir is None and gateway.transcript_dir is None  # placeholders and a disabled capture
    assert set(gateway.budgets) >= {"kimi-k3", "glm-5.3"}


def test_report_end_to_end(tmp_path):
    fx, config = full_fixture(tmp_path)
    settings = config_mod.load(config)
    result = timeline.report(settings, clock=lambda: T0 + 99999)
    sources_seen = set(result["counts"]["by_source"])
    assert sources_seen >= {"transcript", "subscription", "tunnel", "node", "sandbox", "gateway", "hf", "pypi",
                            "arxiv", "teacher", "image_gate", "dev", "ledger", "judge", "run"}
    rules = set(result["counts"]["alerts_by_rule"])
    assert rules >= {"rate_limit", "red_line", "budget", "interval_refusal", "repeated_error", "agent_429_no_unified",
                     "tunnel"}
    usage = result["subscription"]
    assert len(usage) == 1 and usage[0]["windows"]["5h"]["reset_local"] == "2026-10-03 16:00 UTC+09:00"
    assert result["sources"]["transcript_gateway"]["subscription_answers"] == 1
    assert result["sources"]["transcript_gateway"]["agent_429"] == 2
    times = [e["t"] for e in result["events"]]
    assert times == sorted(times) and all(e["utc"].endswith("Z") for e in result["events"])
    assert SECRET not in json.dumps(result)
    out = tmp_path / "out"
    timeline.write_report(result, out)
    text = (out / "digest.txt").read_text()
    assert "UTC+09:00" in text and "Agent:" in text and "Teachers: " in text and "Alerts:" in text
    assert "Judge [" in text and "S 1.250" in text and "Hub:" in text and "Image gate:" in text
    assert "Subscription: 5h 0.48 allowed, resets 2026-10-03 16:00 UTC+09:00" in text and "Tunnel [" in text
    assert "agent route 429: 0 under the subscription limit, 2 without subscription headers" in text
    # the round's period plots A and T over the rounds so far
    assert "Rounds so far: 1 scored" in text and [p["round"] for p in result["rounds"]] == ["agent-1"]
    assert json.loads((out / "timeline.json").read_text())["format"] == config_mod.FORMAT
    # The command line gives the same files.
    (out / "digest.txt").unlink()
    assert cli.main(["report", "--config", str(config)]) == 0
    assert (out / "digest.txt").read_text() == text


def test_digest_caps_dev_lines_in_time_order():
    events = []
    for i in range(8):
        events.append(ev(T0 + 100 * i, "dev", "run_start", mode="patch"))
        events.append(ev(T0 + 100 * i + 50, "dev", "run_end", resolved=1, graded=1))
    for e in events:
        e["summary"] = f"{e['kind']} {e['t']:.0f}"
    text = timeline.digest(events, [], T0, T0 + 3600)
    assert "Dev: 8 runs started, 8 ended (8 of 8 graded trials resolved)" in text
    dev_lines = [line for line in text.splitlines() if line.startswith("Dev [")]
    assert len(dev_lines) == timeline.DIGEST_DEV and dev_lines[-1].endswith(f"run_end {T0 + 750:.0f}")


def test_cli_live_polls_once(tmp_path):
    fx, config = full_fixture(tmp_path)
    assert cli.main(["live", "--config", str(config), "--out", str(tmp_path / "live"), "--polls", "1",
                     "--poll", "0"]) == 0
    out = tmp_path / "live"
    assert (out / "timeline.jsonl").stat().st_size > 0 and (out / "status.json").is_file()
    assert (out / "digest.txt").read_text().count("== ") >= 2
    assert cli.main(["live", "--only-sources", "--polls", "1"]) == 2  # no output directory


def test_digest_periods_and_window(tmp_path):
    events = [ev(T0 + 3600 * i, "transcript", "tool_call", tool="Bash", key="Bash:x", command="x") for i in range(3)]
    for e in events:
        e["utc"] = common.iso(e["t"])
    groups = timeline.group_periods(events, 3600, 0)
    assert len(groups) == 3
    assert timeline.period_start(T0 + 10, 3600, 9 * 3600) == timeline.period_start(T0 + 3000, 3600, 9 * 3600)
    assert len(timeline.window(events, T0 + 1, None)) == 2
    text = timeline.digest(events[:1], [], T0, T0 + 3600, partial=True)
    assert "partial" in text and "1 tool calls (Bash 1)" in text
    assert "no agent activity" in timeline.digest([], [], T0, T0 + 3600)


def test_live_polls_closes_periods_and_survives_a_restart(tmp_path):
    fx, config = full_fixture(tmp_path)
    clock = FakeClock(T0 + 30000)
    settings = config_mod.load(config, out=str(tmp_path / "live"))

    class Fixed:
        def sample(self):
            return {"t": clock(), "gpus": [{"util": 1}], "cpu": {"util": 5}, "mem": {"used_pct": 10}, "disk": []}
    live = timeline.Live(settings, poll=30, sample=True, sampler=Fixed(), clock=clock, sleep=clock.sleep)
    status = live.step()
    out = tmp_path / "live"
    first = (out / "timeline.jsonl").read_text().count("\n")
    assert status["events"] > 20 and first >= status["events"]
    assert (out / "digest.txt").read_text().count("== ") >= 2  # past periods closed at once
    assert (out / "node-samples.jsonl").is_file() and json.loads((out / "status.json").read_text())["format"]
    mirror = out / "mirror" / "work" / "d153-dev" / "r1" / "records" / "sandboxes.jsonl"
    assert mirror.is_file()
    append_jsonl(fx.dir / "agent-home" / ".claude" / "projects" / "-workspace" / "5f0c3c3e.jsonl",
                 {"type": "assistant", "timestamp": common.iso(clock() + 5), "sessionId": "s", "message": {
                     "id": "msg_late", "role": "assistant", "model": "m", "usage": {"output_tokens": 1},
                     "content": [{"type": "text", "text": "Next experiment."}]}})
    clock.sleep(30)
    status = live.step()
    assert status["events"] >= 1
    assert live.run(polls=2) == 0
    lines = (out / "timeline.jsonl").read_text().splitlines()
    # A restart reads everything again and writes no event twice (exact times).
    status = json.loads((out / "status.json").read_text())
    assert status["subscription"]["windows"]["5h"]["utilization"] == 0.48
    again = timeline.Live(config_mod.load(config, out=str(out)), poll=30, clock=clock, sleep=clock.sleep)
    assert [p["round"] for p in again.rounds] == ["agent-1"]  # the rounds plot keeps the earlier rounds
    assert [p["windows"]["5h"]["utilization"] for p in again.usage] == [0.48]  # and the subscription use
    again.step()
    after = (out / "timeline.jsonl").read_text().splitlines()
    new_events = [json.loads(line) for line in after[len(lines):]]
    repeated = [e for e in new_events if e["source"] != "alert" and not (e["data"] or {}).get("t_inferred")]
    assert repeated == [], [e["summary"] for e in repeated]
    # Alerts raised by events are not written again either (a quiet agent
    # alert of the live clock may come back with the gap it measured).
    alerts_again = [e for e in new_events if e["source"] == "alert" and e["kind"] != "agent_quiet"]
    assert alerts_again == [], [e["summary"] for e in alerts_again]
    alert_lines = (out / "alerts.jsonl").read_text().splitlines()
    assert alert_lines and len(alert_lines) == len(set(alert_lines))
    assert "partial" in (out / "digest.txt").read_text()
    assert SECRET not in (out / "timeline.jsonl").read_text()


def test_work_writable_files_never_lead_outside(tmp_path):
    """Work writes its /tmp (node scratch work/) and the agent's home. Links
    out of them, a FIFO and a linked directory are skipped: nothing of the
    operator's files is read, printed or mirrored, and nothing blocks."""
    fx, config = full_fixture(tmp_path)
    operator = tmp_path / "operator"
    operator.mkdir()
    leak = "operator-file-content-" + "Z" * 12
    (operator / "notes.jsonl").write_text(json.dumps({"sid": leak, "key": leak, "t": T0}) + "\n")
    (operator / "dev-run.json").write_text(json.dumps({"mode": leak, "tasks": [leak]}))
    (operator / "records").mkdir()
    (operator / "records" / "sandboxes.jsonl").write_text(
        json.dumps({"event": "start", "t": T0, "task": leak, "mode": "dev"}) + "\n")
    session = {"type": "assistant", "timestamp": "2026-10-03T00:03:00Z", "sessionId": "s", "message": {
        "id": "msg_leak", "role": "assistant", "model": "m", "content": [{"type": "text", "text": leak}]}}
    (operator / "session.jsonl").write_text(json.dumps(session) + "\n")
    node = tmp_path / "node"
    dev = node / "work" / "d153-dev"
    (dev / "evil").mkdir(parents=True)
    os.symlink(operator / "dev-run.json", dev / "evil" / "dev-run.json")
    os.symlink(operator / "notes.jsonl", dev / "evil" / "ledger-tags.jsonl")
    os.mkfifo(dev / "evil" / "summary.json")
    (dev / "evil" / "records").mkdir()
    os.symlink(operator / "records" / "sandboxes.jsonl", dev / "evil" / "records" / "sandboxes.jsonl")
    os.symlink(operator, dev / "linked")  # a whole run directory that leads out
    os.symlink(operator / "session.jsonl", fx.dir / "agent-home" / ".claude" / "projects" / "-workspace" / "x.jsonl")
    out = tmp_path / "live-out"
    clock = FakeClock(T0 + 30000)
    live = timeline.Live(config_mod.load(config, out=str(out)), poll=30, clock=clock, sleep=clock.sleep)
    status = live.step()
    assert status["events"] > 10  # the regular files of the fixture are still read
    written = "".join(p.read_text(errors="replace") for p in out.rglob("*") if p.is_file())
    assert leak not in written and "dev patch of 1 instance" in written
    assert not (out / "mirror" / "work" / "d153-dev" / "evil").exists()
    assert not (out / "mirror" / "work" / "d153-dev" / "linked").exists()
    assert config_mod.load(config).untrusted == [node / "work", fx.dir / "agent-home"]


def test_monitor_survives_a_broken_source(tmp_path, monkeypatch):
    settings = config_mod.load(None, only_sources=True, sources=[f"node={tmp_path / 'n.jsonl'}"])
    monitor = timeline.Monitor(settings, clock=lambda: T0)
    monkeypatch.setattr(sources.NodeSamples, "poll", lambda self: 1 / 0)
    events, _alerts = monitor.poll()
    assert events[0]["kind"] == "source_error" and monitor.describe()["node"]["errors"] == 1


def test_cli_sample_and_help(tmp_path, capsys):
    assert cli.main(["sample", "--out", str(tmp_path / "s.jsonl"), "--interval", "0", "--count", "1",
                     "--nvidia-smi", str(tmp_path / "absent"), "--disk", str(tmp_path)]) == 0
    record = json.loads((tmp_path / "s.jsonl").read_text())
    assert record["gpu_error"] and record["disk"][0]["path"] == str(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "watch" in capsys.readouterr().out


def test_package_is_standard_library_only():
    import ast
    allowed = set(sys.stdlib_module_names) | {"__future__", "monitor"}
    for path in sorted(MONITOR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        assert ast.get_docstring(tree), path.name
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [(node.module or "").split(".")[0]]
            else:
                continue
            assert set(names) <= allowed, (path.name, names)
