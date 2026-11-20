"""Process table of this node (Linux ``/proc``) and the harness's Work Agent.

The cluster engine (``python -m rsi_harness.cluster.bluevela.engine
--payload <run dir>/control/run.json``) is the coordinator whose pid the
lease records. It starts the Agent as one ``apptainer exec`` process with
``start_new_session=True`` (``cluster/bluevela/runtime.py`` ``_run`` with
``track_work=True``), so the Agent is a direct child of the engine and leads
its own session and process group. A Judge round is started the same way,
which is why the Agent is told apart by its container: the Work mounts
(``/home/agent`` and ``/run/rsi-harness/feedback``) and the Agent launcher
(``claude`` or ``codex``), never the Judge's ``/tests`` or
``/logs/verifier`` mounts.

Apptainer replaces the leader's command line with ``Apptainer runtime
parent: <image>`` (checked on the cluster with Apptainer 1.5.3), so the
``--bind`` arguments are not there to read. The mounts are read instead from
the container's own init (``appinit``, the leader's direct child in another
mount namespace): its ``mountinfo`` lists every bind target. That process
and its mount namespace are the runtime's, so nothing the Agent runs can
change what it shows. ``--bind`` arguments on the leader's command line
(another runtime, the tests' fake tree) count the same way.

Command lines are read only to classify processes: they can carry secrets
(the submission token is an ``--env`` argument), so nothing here returns or
prints them.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

ENGINE_MODULE = "rsi_harness.cluster.bluevela.engine"
WORK_BIND_TARGETS = ("/run/rsi-harness/feedback", "/home/agent")
JUDGE_BIND_TARGETS = ("/logs/verifier", "/tests")
JUDGE_MARKERS = ("/tests/test.sh", "/tests/launch.py", "/tests/judge.py")
RUNTIME_NAMES = ("apptainer", "singularity", "starter", "starter-suid")


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    pgrp: int
    session: int
    state: str
    comm: str
    argv: tuple[str, ...]

    @property
    def leader(self) -> bool:
        return self.pid == self.pgrp == self.session


def read_proc(root: Path, pid: int) -> Proc | None:
    """One process from ``<root>/<pid>/stat`` and ``cmdline``; None when it is gone."""
    base = Path(root) / str(pid)
    try:
        stat = (base / "stat").read_text(encoding="utf-8", errors="replace")
        raw = (base / "cmdline").read_bytes()
    except OSError:
        return None
    left, right = stat.find("("), stat.rfind(")")
    if left < 0 or right < left:
        return None
    fields = stat[right + 2:].split()
    try:
        state, ppid, pgrp, session = fields[0], int(fields[1]), int(fields[2]), int(fields[3])
    except (IndexError, ValueError):
        return None
    argv = tuple(part.decode("utf-8", errors="replace") for part in raw.split(b"\0") if part)
    return Proc(pid=pid, ppid=ppid, pgrp=pgrp, session=session, state=state, comm=stat[left + 1:right], argv=argv)


def process_table(root: Path | str = "/proc") -> dict[int, Proc]:
    table = {}
    try:
        names = os.listdir(root)
    except OSError:
        return table
    for name in names:
        if name.isdigit():
            proc = read_proc(Path(root), int(name))
            if proc is not None:
                table[proc.pid] = proc
    return table


def descendants(table: dict[int, Proc], pid: int) -> list[Proc]:
    children: dict[int, list[Proc]] = {}
    for proc in table.values():
        children.setdefault(proc.ppid, []).append(proc)
    out, stack, seen = [], [pid], {pid}
    while stack:
        for child in children.get(stack.pop(), []):
            if child.pid not in seen:
                seen.add(child.pid)
                out.append(child)
                stack.append(child.pid)
    return out


def bind_targets(argv: tuple[str, ...]) -> set[str]:
    """Container targets of ``--bind src:dst[:opts]`` arguments."""
    out = set()
    for index, arg in enumerate(argv):
        value = None
        if arg in ("--bind", "-B") and index + 1 < len(argv):
            value = argv[index + 1]
        elif arg.startswith("--bind="):
            value = arg[len("--bind="):]
        if value:
            for spec in value.split(","):
                parts = spec.split(":")
                if len(parts) >= 2:
                    out.add(parts[1].rstrip("/") or "/")
    return out


def mount_namespace(root: Path | str, pid: int) -> str | None:
    try:
        return os.readlink(Path(root) / str(pid) / "ns" / "mnt")
    except OSError:
        return None


def mount_points(root: Path | str, pid: int) -> set[str] | None:
    """Mount points (the fifth field of ``mountinfo``) of a process; None when unreadable."""
    try:
        with open(Path(root) / str(pid) / "mountinfo", encoding="utf-8", errors="replace") as stream:
            return {fields[4] for fields in (line.split() for line in stream) if len(fields) > 4}
    except OSError:
        return None


def container_mounts(table: dict[int, Proc], proc: Proc, root: Path | str) -> set[str] | None:
    """Mount points of the container a runtime leader started: those of its
    direct children in another mount namespace (Apptainer's container init);
    None when there is no such child to read."""
    own = mount_namespace(root, proc.pid)
    found: set[str] | None = None
    for child in table.values():
        if child.ppid != proc.pid:
            continue
        namespace = mount_namespace(root, child.pid)
        if namespace is None or namespace == own:
            continue
        points = mount_points(root, child.pid)
        if points is not None:
            found = (found or set()) | points
    return found


def is_engine(proc: Proc, payload: Path | str | None = None) -> bool:
    """The harness cluster engine (optionally for exactly this payload file)."""
    if ENGINE_MODULE not in proc.argv:
        return False
    if payload is None:
        return True
    try:
        index = proc.argv.index("--payload")
        named = proc.argv[index + 1]
    except (ValueError, IndexError):
        return False
    return os.path.realpath(named) == os.path.realpath(str(payload))


def _launcher_re(launcher: str) -> re.Pattern:
    return re.compile(r"(?:^|[\s;&|/(])" + re.escape(launcher) + r"(?:\s|$)")


def classify(table: dict[int, Proc], proc: Proc, launcher: str, root: Path | str = "/proc") -> dict:
    """Markers of one engine child and its descendants (booleans and counts only).

    The Judge is recognised by its container's mounts (``/tests``,
    ``/logs/verifier``) or by the leader's own command line (those binds,
    ``runtime.py`` ``run_judge``, or a Judge script as its command), never by
    what descendants run: an Agent command that only names
    ``/tests/test.sh`` must not hide the Agent. The launcher may run
    anywhere in the family.
    """
    family = [proc] + descendants(table, proc.pid)
    pattern = _launcher_re(launcher)
    targets = bind_targets(proc.argv)
    mounts = container_mounts(table, proc, root)
    agent = any(any(pattern.search(arg) or os.path.basename(arg) == launcher for arg in p.argv) or p.comm == launcher
                for p in family)
    judge_command = any(marker in arg for marker in JUDGE_MARKERS for arg in proc.argv)
    work_binds = all(t in targets for t in WORK_BIND_TARGETS) or (
        mounts is not None and all(t in mounts for t in WORK_BIND_TARGETS))
    judge_binds = any(t in targets for t in JUDGE_BIND_TARGETS) or (
        mounts is not None and any(t in mounts for t in JUDGE_BIND_TARGETS))
    return {"pid": proc.pid, "leader": proc.leader, "state": proc.state, "processes": len(family),
            "agent_launcher": agent, "work_binds": work_binds, "judge_markers": judge_command or judge_binds,
            "container_mounts": mounts is not None, "stopped": proc.state == "T"}


class AgentNotFound(RuntimeError):
    pass


def find_agent(table: dict[int, Proc], engine_pid: int, launcher: str, payload: Path | str | None = None,
               root: Path | str = "/proc") -> tuple[Proc, dict]:
    """The Work Agent process of the engine ``engine_pid``, with its markers.

    Exactly one session leading child of the engine may run the Agent
    launcher or carry the Work mounts, without any Judge marker; anything
    else is refused, so an ambiguous table never leads to a signal.
    """
    engine = table.get(engine_pid)
    if engine is None:
        raise AgentNotFound(f"the engine pid {engine_pid} is not running on this node")
    if not is_engine(engine, payload):
        raise AgentNotFound(f"pid {engine_pid} is not the harness engine of this run")
    candidates = []
    for child in table.values():
        if child.ppid != engine_pid or not child.leader:
            continue
        marks = classify(table, child, launcher, root)
        if (marks["agent_launcher"] or marks["work_binds"]) and not marks["judge_markers"]:
            candidates.append((child, marks))
    if len(candidates) != 1:
        raise AgentNotFound(f"{len(candidates)} Agent candidates under the engine (need exactly 1)")
    return candidates[0]


def alive(root: Path | str, pid: int) -> bool:
    proc = read_proc(Path(root), pid)
    return proc is not None and proc.state not in ("Z", "X")


def group_alive(table: dict[int, Proc], pgrp: int) -> int:
    """Live members of one process group."""
    return sum(1 for p in table.values() if p.pgrp == pgrp and p.state not in ("Z", "X"))
