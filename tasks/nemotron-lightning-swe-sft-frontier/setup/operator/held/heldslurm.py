#!/usr/bin/env python3
"""Run the harness's Slurm jobs as job steps of one held allocation.

An operator holds a node with a long job whose batch script only waits for
a release file. With ``HOLD_JOB`` set to that job's id, the wrappers in
``bin/`` stand in for the six Slurm commands of a cluster profile
(``submit_binary``, ``status_binary``, ``accounting_binary``,
``cancel_binary``, ``control_binary`` and ``remote_binary``):

* ``sbatch`` checks the request against the held allocation, records it,
  starts a detached supervisor and prints a shim job id (a number above
  every id Slurm can issue). It refuses a job that would need more GPUs,
  CPUs or memory than the held job has beside its other active shim jobs
  (two 8 GPU runs never share the node). The supervisor waits until the held job runs,
  then launches the batch script as one step of it
  (``srun --jobid=HOLD --exact ...``, its output and error files written by
  the node as for a batch job, its time limit ending ``HOLD_END_MARGIN``
  seconds before the held job's) and records the step's own accounting
  state and exit code when it ends (a ``COMPLETED`` row only when srun saw
  the task exit 0 and the held job still runs: when the held job ends under
  a step, Slurm records that step as ``COMPLETED 0:0`` before its own end).
* ``squeue`` and ``sacct`` answer for shim ids in the formats the harness
  parses (``%i|%T``; ``JobIDRaw,State,ExitCode`` with ``--parsable2``) and
  pass every other query to Slurm. ``squeue`` without a job list also lists
  the active shim jobs, so that the harness's job name check sees them.
* ``scancel`` of a shim id signals only its step (SIGCONT and SIGTERM, then
  SIGKILL after ``HOLD_KILL_WAIT`` seconds, as Slurm cancels a job) or
  aborts it while it waits; the job then reads ``CANCELLED`` whatever the
  script's exit status, as a cancelled batch job does. It refuses the held
  job itself, its batch and extern steps and any scancel by filter while a
  hold is known.
* ``srun --jobid=<shim id>`` attaches to the held job while that shim job
  runs (the watcher's and the monitor's way onto the run's node).
* ``scontrol`` passes through; ``show job <shim id>`` is answered here and
  commands that would change the held job or a shim job are refused.

Without ``HOLD_JOB``, ``sbatch`` passes straight to Slurm, and so does every
other command that names no shim id. Shim ids keep working without
``HOLD_JOB`` because each record names its held job.

Environment:

* ``HOLD_JOB``: the held job id; set, new submissions run inside it.
* ``HOLD_STATE_DIR``: the shim job records, on storage that every login
  node sees (default ``~/.held-slurm``).
* ``HOLD_SLURM_BIN``: the directory of the real Slurm commands (default:
  the first match on ``PATH`` that is not a shim wrapper).
* ``HOLD_RELEASE``: the hold's release file; once it exists no step starts,
  and ``heldslurm.py release`` creates it only while no shim job is active.
* ``HOLD_END_MARGIN`` (300): seconds kept between a step's time limit and
  the held job's end, so that a step ends as ``TIMEOUT`` (SIGTERM, then
  SIGKILL after KillWait) before the held job ends and takes it down.
* ``HOLD_ALLOW_SHORT=1``: accept a job whose time limit exceeds what the
  held job has left (less the margin); its step limit is then cut to that,
  and the job ends as ``TIMEOUT`` there.
* ``HOLD_QUEUE=1``: let a job that does not fit beside the active shim
  jobs wait for their resources, as a queued job waits, instead of refusing
  it (its step limit is then cut when srun is started, not when the step
  starts).
* ``HOLD_OVERLAP=1``: launch steps with ``--overlap`` (share CPUs and memory
  with running steps, which the check above then allows; GPUs are still
  checked).
* ``HOLD_POLL_SECONDS`` (10), ``HOLD_STALE_SECONDS`` (120),
  ``HOLD_KILL_WAIT`` (30), ``HOLD_ACCOUNTING_WAIT`` (180): supervisor
  timing; the tests shorten them.

Standard library only; Python 3.9 or later (the login node's python3).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
BIN = HERE / "bin"
TOOLS = ("sbatch", "squeue", "sacct", "scancel", "scontrol", "srun")
# Shim ids are SHIM_BASE + hold * SEQ_LIMIT + seq: above every id Slurm
# issues (MaxJobId and federated ids stay below 2**32), and the held job's id
# can be read from the shim id.
SHIM_BASE = 10 ** 15
SEQ_LIMIT = 10 ** 4

ACTIVE_STATES = {
    "BOOT_FAIL": False, "CANCELLED": False, "COMPLETED": False, "DEADLINE": False,
    "FAILED": False, "NODE_FAIL": False, "OUT_OF_MEMORY": False, "PREEMPTED": False,
    "REVOKED": False, "SPECIAL_EXIT": False, "TIMEOUT": False,
    "CONFIGURING": True, "COMPLETING": True, "PENDING": True, "REQUEUED": True,
    "REQUEUE_FED": True, "REQUEUE_HOLD": True, "RESIZING": True, "RESV_DEL_HOLD": True,
    "RUNNING": True, "SIGNALING": True, "STAGE_OUT": True, "STOPPED": True,
    "SUSPENDED": True,
}
TERMINAL = {state for state, active in ACTIVE_STATES.items() if not active}
COMPACT = {
    "PENDING": "PD", "RUNNING": "R", "COMPLETED": "CD", "COMPLETING": "CG", "FAILED": "F",
    "CANCELLED": "CA", "TIMEOUT": "TO", "OUT_OF_MEMORY": "OOM", "NODE_FAIL": "NF",
    "BOOT_FAIL": "BF", "DEADLINE": "DL", "PREEMPTED": "PR", "SUSPENDED": "S",
}
STEP_RE = re.compile(r"(?:launching|Step created for) StepId=([0-9]+\.[0-9]+)(?: on host (\S+?),)?")
SBATCH_PATTERN = re.compile(r"%(\d*)([%AajJxuNnst])")


class ShimError(Exception):
    """A refusal or failure reported on stderr with exit status 1."""


# helpers


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        raise ShimError(f"{name} must be a number") from None


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def poll_seconds() -> float:
    return _env_float("HOLD_POLL_SECONDS", 10.0)


def state_dir() -> Path:
    value = os.environ.get("HOLD_STATE_DIR", "").strip()
    return Path(value).expanduser() if value else Path.home() / ".held-slurm"


def hold_job() -> str | None:
    value = os.environ.get("HOLD_JOB", "").strip()
    if not value:
        return None
    if not re.fullmatch(r"[0-9]+", value) or int(value) >= SHIM_BASE:
        raise ShimError(f"HOLD_JOB must be a plain Slurm job id, not {value!r}")
    return value


def user_name() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return str(os.getuid())


def is_shim_id(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9]+", value)) and int(value) >= SHIM_BASE


def plain_id(digits: str) -> str:
    """A job id as Slurm reads it (Slurm ignores leading zeros)."""
    return str(int(digits)) if digits.isdigit() else digits


def hold_of(shim_id: str) -> str:
    return str((int(shim_id) - SHIM_BASE) // SEQ_LIMIT)


def atomic_write(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    temporary.write_text(text)
    os.replace(temporary, path)


def read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def iso(value) -> str:
    if not value:
        return "Unknown"
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(value))


def parse_duration(value: str) -> int | None:
    """Seconds of a Slurm time value (sbatch's forms: M, M:S, H:M:S,
    D-H, D-H:M, D-H:M:S); None for an unlimited or unset value."""
    text = str(value).strip()
    if text.upper() in ("UNLIMITED", "INFINITE", "NOT_SET", "PARTITION_LIMIT", "N/A", ""):
        return None
    days = 0
    if "-" in text:
        head, text = text.split("-", 1)
        days = int(head)
        parts = [int(part) for part in text.split(":")]
        while len(parts) < 3:
            parts.append(0)
        hours, minutes, seconds = parts[:3]
    else:
        parts = [int(part) for part in text.split(":")]
        if len(parts) == 1:
            hours, minutes, seconds = 0, parts[0], 0
        elif len(parts) == 2:
            hours, minutes, seconds = 0, parts[0], parts[1]
        else:
            hours, minutes, seconds = parts[:3]
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def format_duration(seconds) -> str:
    if seconds is None:
        return "UNLIMITED"
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}-{hours:02d}:{minutes:02d}:{secs:02d}"
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def parse_memory_mb(value: str) -> int:
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([KMGT]?)B?", str(value).strip().upper())
    if match is None:
        raise ShimError(f"cannot read the memory value {value!r}")
    number, unit = float(match.group(1)), match.group(2) or "M"
    scale = {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}[unit]
    return int(round(number * scale))


def gpu_count(gres: str | None, gpus: str | None) -> int:
    """GPUs asked by --gres (gpu, gpu:N, gpu:type:N) and --gpus (N, type:N)."""
    total = 0
    for item in (gres or "").split(","):
        item = item.strip()
        if not item or item == "none":
            continue
        name = item.split(":", 1)[0].split("/")[-1]
        if name != "gpu":
            continue
        parts = item.split(":")
        total += int(parts[-1]) if len(parts) > 1 and parts[-1].isdigit() else 1
    if gpus:
        last = gpus.split(":")[-1]
        total += int(last) if last.isdigit() else 0
    return total


def expand_hosts(value: str | None) -> list[str]:
    if not value:
        return []
    if "[" not in value:
        return [item for item in value.split(",") if item]
    completed = run_real("scontrol", ["show", "hostnames", value])
    if completed.returncode:
        raise ShimError(f"cannot expand the host list {value!r}: {completed.stderr.strip()}")
    return completed.stdout.split()


# the real Slurm commands


def _is_wrapper(path: Path) -> bool:
    try:
        if path.resolve().parent == BIN.resolve():
            return True
        with open(path, "rb") as stream:
            return b"heldslurm.py" in stream.read(4096)
    except OSError:
        return False


def real_binary(name: str) -> str:
    explicit = os.environ.get("HOLD_SLURM_BIN", "").strip()
    candidates = [Path(explicit) / name] if explicit else [
        Path(entry) / name for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK) and not _is_wrapper(path):
            return str(path)
    where = "HOLD_SLURM_BIN" if explicit else "PATH"
    raise ShimError(f"cannot find the real {name} on {where}; set HOLD_SLURM_BIN to the Slurm bin directory")


def run_real(name: str, args, *, env=None, timeout: float = 120.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([real_binary(name), *args], capture_output=True, text=True,
                              env=env, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess([name, *args], 1, "", f"{name} timed out after {timeout} s")


def exec_real(name: str, args) -> None:
    binary = real_binary(name)
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(binary, [binary, *args])


def forward(completed: subprocess.CompletedProcess) -> int:
    if completed.stdout:
        sys.stdout.write(completed.stdout)
    if completed.stderr:
        sys.stderr.write(completed.stderr)
    return completed.returncode


# the held job


def hold_info(hold: str) -> dict | None:
    """The held job as scontrol shows it, None when Slurm no longer knows it."""
    completed = run_real("scontrol", ["show", "job", "-o", hold])
    if completed.returncode or not completed.stdout.strip():
        detail = (completed.stderr or completed.stdout).lower()
        if "invalid job id" in detail or not detail.strip():
            return None
        raise ShimError(f"cannot read the held job {hold}: {(completed.stderr or completed.stdout).strip()}")
    fields = dict(re.findall(r"(\S+?)=(\S*)", completed.stdout.strip().splitlines()[0]))
    state = fields.get("JobState", "UNKNOWN").upper()
    tres_text = fields.get("AllocTRES", "")
    if not tres_text or tres_text == "(null)":
        tres_text = fields.get("ReqTRES", "")
    tres = dict(item.split("=", 1) for item in tres_text.split(",") if "=" in item)
    node = fields.get("NodeList", "")
    limit = parse_duration(fields.get("TimeLimit", ""))
    used = parse_duration(fields.get("RunTime", "0")) or 0
    left = None if limit is None else (limit - used if state == "RUNNING" else limit)
    return {
        "id": hold,
        "state": state,
        "node": "" if node in ("", "(null)") else node,
        "nodes": int(fields.get("NumNodes", "1").split("-")[0] or 1),
        "cpus": int(fields.get("NumCPUs", "0") or 0),
        "mem_mb": parse_memory_mb(tres["mem"]) if "mem" in tres else None,
        "gpus": int(tres.get("gres/gpu", "0") or 0),
        "partition": fields.get("Partition", ""),
        "left_seconds": left,
    }


def release_requested() -> bool:
    path = os.environ.get("HOLD_RELEASE", "").strip()
    return bool(path) and Path(path).expanduser().exists()


def usable_seconds(info: dict) -> int | None:
    """What a step may still use of the held job: its time left less
    HOLD_END_MARGIN, in whole minutes since Slurm rounds a step's limit up
    to the minute (None for a held job without a time limit)."""
    left = info["left_seconds"]
    if left is None:
        return None
    return int((left - _env_float("HOLD_END_MARGIN", 300.0)) // 60 * 60)


def fit_problems(spec: dict, info: dict) -> list[str]:
    """Why the job cannot run as a step of the held job (empty if it can)."""
    problems = []
    if info["nodes"] > 1:
        problems.append(f"the held job {info['id']} spans {info['nodes']} nodes; the shim needs a one node hold")
    if info["cpus"] and spec["cpus"] > info["cpus"]:
        problems.append(f"the job asks {spec['cpus']} CPUs, the held job has {info['cpus']}")
    if info["mem_mb"] and spec.get("mem_mb") and spec["mem_mb"] > info["mem_mb"]:
        problems.append(f"the job asks {spec['mem_mb']} MiB, the held job has {info['mem_mb']} MiB")
    if spec["gpus"] > info["gpus"]:
        problems.append(f"the job asks {spec['gpus']} GPUs, the held job has {info['gpus']}")
    usable, wanted = usable_seconds(info), spec.get("time_seconds")
    if usable is not None and usable < 60:
        problems.append(f"the held job has {format_duration(info['left_seconds'])} left, too little for a step")
    elif usable is not None and wanted and wanted > usable and not _flag("HOLD_ALLOW_SHORT"):
        problems.append(f"the job asks {format_duration(wanted)} but the held job has {format_duration(usable)} "
                        f"left before its end margin (HOLD_ALLOW_SHORT=1 runs it with its limit cut to that, "
                        f"or ask a shorter time)")
    node = info["node"]
    if node and node in expand_hosts(spec.get("exclude")):
        problems.append(f"the job excludes {node}, the held job's node")
    wanted_nodes = expand_hosts(spec.get("nodelist"))
    if node and wanted_nodes and wanted_nodes != [node]:
        problems.append(f"the job asks for nodes {spec['nodelist']}, the held job runs on {node}")
    return problems


# shim job records


class Record:
    """One shim job: <state dir>/<shim id>/ with spec.json, supervisor.json,
    heartbeat, srun.json, step.json, cancel.json, ended.json (srun has
    exited), final.json, srun.log and script."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.job_id = self.path.name

    @classmethod
    def find(cls, job_id: str) -> Record | None:
        root = state_dir()
        path = root / job_id
        if is_shim_id(job_id) and not root.is_dir():
            # the records live on shared storage that should be there: a
            # storage fault, not an unknown job (see main: status tools retry)
            raise OSError(f"the shim state directory {root} is unreadable")
        return cls(path) if is_shim_id(job_id) and (path / "spec.json").is_file() else None

    def spec(self) -> dict:
        return read_json(self.path / "spec.json") or {}

    def final(self) -> dict | None:
        return read_json(self.path / "final.json")

    def step(self) -> dict | None:
        return read_json(self.path / "step.json")

    def cancel(self) -> dict | None:
        return read_json(self.path / "cancel.json")

    def ended(self) -> bool:
        return (self.path / "ended.json").exists()

    def write(self, name: str, value: dict) -> None:
        atomic_write(self.path / name, json.dumps(value, indent=1, sort_keys=True) + "\n")

    def touch(self) -> None:
        (self.path / "heartbeat").touch()

    def heartbeat_age(self) -> float:
        try:
            return time.time() - (self.path / "heartbeat").stat().st_mtime
        except OSError:
            return float("inf")

    def finalize(self, state: str, exit_code: str, reason: str = "") -> dict:
        existing = self.final()
        if existing:
            return existing
        step = self.step() or {}
        value = {"state": state, "exit": exit_code, "step": step.get("step"), "node": step.get("node"),
                 "end": time.time(), "reason": reason}
        self.write("final.json", value)
        return value


def all_records() -> list[Record]:
    root = state_dir()
    if not root.is_dir():
        return []
    return sorted((Record(path) for path in root.iterdir() if is_shim_id(path.name) and (path / "spec.json").is_file()),
                  key=lambda record: int(record.job_id))


def protected_holds() -> set[str]:
    holds = {record.spec().get("hold") for record in all_records()}
    hold = hold_job()
    if hold:
        holds.add(hold)
    return {item for item in holds if item}


def step_accounting(step: str) -> tuple[str, str, float | None] | None:
    """(State, ExitCode, End as epoch seconds or None) of a step from sacct,
    None while accounting lacks it."""
    completed = run_real("sacct", ["--noheader", "--parsable2", f"--jobs={step}",
                                   "--format=JobIDRaw,State,ExitCode,End"])
    if completed.returncode:
        return None
    for line in completed.stdout.splitlines():
        fields = line.strip().split("|")
        if len(fields) >= 3 and fields[0] == step:
            end = None
            if len(fields) > 3:
                try:
                    end = time.mktime(time.strptime(fields[3].strip(), "%Y-%m-%dT%H:%M:%S"))
                except ValueError:
                    end = None  # Unknown: still running
            return fields[1].strip(), fields[2].strip(), end
    return None


def hold_running(hold: str) -> bool | None:
    """Whether the held job still runs (None when Slurm cannot be asked)."""
    try:
        info = hold_info(hold)
    except ShimError:
        return None
    return info is not None and info["state"] == "RUNNING"


def _accounting_terminal(accounting) -> bool:
    return bool(accounting) and accounting[0].split(" ", 1)[0].upper() in TERMINAL


def _early_completed(accounting, returncode: int | None, hold: str) -> bool:
    """A COMPLETED step row that may not be the step's own end yet: when the
    held job ends under a running step, Slurm first records the step with
    the job's end (COMPLETED 0:0) and only then its own (CANCELLED 0:15, as
    seen live). It is suspect while srun saw the task fail or die, or while
    the held job no longer runs."""
    if not _accounting_terminal(accounting) or not accounting[0].upper().startswith("COMPLETED"):
        return False
    return (returncode is not None and returncode != 0) or hold_running(hold) is False


def _cancelled_state(record: Record, state: str) -> str:
    """A job cancelled before its step ended reads CANCELLED, as a cancelled
    batch job does, even when its script caught SIGTERM and exited 0 (the
    step's own record then says COMPLETED). scancel refuses once the step
    has ended, so a cancel record always predates the end."""
    cancel = record.cancel()
    if cancel:
        return f"CANCELLED by {cancel.get('uid', os.getuid())}"
    return state


def job_status(record: Record) -> dict:
    """The shim job's state: final.json once written, else PENDING, RUNNING
    or COMPLETING (srun has exited, accounting is awaited) while its
    supervisor beats, else read back from Slurm."""
    final = record.final()
    if final:
        return {**final, "terminal": True}
    step = record.step()
    if record.heartbeat_age() <= _env_float("HOLD_STALE_SECONDS", 120.0):
        state = "COMPLETING" if record.ended() else "RUNNING" if step else "PENDING"
        return {"state": state, "exit": "0:0", "terminal": False,
                "step": (step or {}).get("step"), "node": (step or {}).get("node")}
    # The supervisor is gone (a login node restart, a kill): Slurm ends a
    # step whose srun died, so read the step back from accounting.
    if step:
        accounting = step_accounting(step["step"])
        if _accounting_terminal(accounting):
            age = time.time() - (accounting[2] or time.time())
            if age < _env_float("HOLD_ACCOUNTING_WAIT", 180.0) and _early_completed(
                    accounting, None, record.spec().get("hold", "")):
                # the held job has ended: wait for the step's own end record
                return {"state": "COMPLETING", "exit": "0:0", "terminal": False, "step": step["step"],
                        "node": step.get("node")}
            final = record.finalize(_cancelled_state(record, accounting[0]), accounting[1],
                                    "supervisor lost; state from the step's accounting")
            return {**final, "terminal": True}
        return {"state": "RUNNING", "exit": "0:0", "terminal": False, "step": step["step"], "node": step.get("node")}
    log_path = record.path / "srun.log"
    step = scan_step(record, log_path)
    if step:
        return job_status(record)
    alive = _srun_alive(record)
    if alive and not record.cancel():
        return {"state": "PENDING", "exit": "0:0", "terminal": False, "step": None, "node": None}
    srun_host = (read_json(record.path / "srun.json") or {}).get("host")
    if srun_host and srun_host != socket.gethostname() and not record.ended() and not record.cancel():
        # Its srun may still wait for resources on that login node; only
        # that host can tell, so nothing is decided from here.
        return {"state": "PENDING", "exit": "0:0", "terminal": False, "step": None, "node": None,
                "reason": f"supervisor lost; its srun on {srun_host} can be checked from there only"}
    if alive:
        _signal_srun(record, signal.SIGTERM)  # drop the step it still waits for
    if record.cancel():
        final = record.finalize(f"CANCELLED by {record.cancel().get('uid', os.getuid())}", "0:0", "cancelled while pending")
    else:
        final = record.finalize("FAILED", "1:0", "supervisor lost before the step started")
    return {**final, "terminal": True}


def _srun_alive(record: Record) -> bool:
    """Whether the job's srun still runs, when this host can tell (it runs
    on the submitting login node; elsewhere it counts as gone)."""
    value = read_json(record.path / "srun.json") or {}
    pid = value.get("pid")
    if not pid or value.get("host") != socket.gethostname():
        return False
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, PermissionError):
        return False
    try:
        return b"srun" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return True  # no /proc here: the pid check alone


def _signal_srun(record: Record, number: int) -> None:
    pid = (read_json(record.path / "srun.json") or {}).get("pid")
    try:
        os.kill(int(pid), number)
    except (TypeError, ValueError, ProcessLookupError, PermissionError):
        pass


# sbatch

SBATCH_SHORT = {"J": "job-name", "p": "partition", "N": "nodes", "n": "ntasks", "c": "cpus-per-task",
                "t": "time", "A": "account", "q": "qos", "C": "constraint", "G": "gpus", "x": "exclude",
                "w": "nodelist", "o": "output", "e": "error", "i": "input", "D": "chdir"}
SBATCH_VALUES = set(SBATCH_SHORT.values()) | {
    "ntasks-per-node", "mem", "mem-per-cpu", "export", "gres", "tmp", "open-mode", "signal", "wrap",
    "comment", "mail-type", "mail-user", "wckey"}
SBATCH_FLAGS = {"parsable", "test-only", "requeue", "no-requeue", "exclusive"}
# Recorded only: properties of an allocation, which the held job already has.
SBATCH_ALLOCATION_ONLY = ("partition", "account", "qos", "constraint", "tmp", "exclusive", "requeue",
                          "no-requeue", "mail-type", "mail-user", "comment", "wckey")


def parse_sbatch_options(tokens: list[str], options: dict, *, directives: bool = False) -> list[str]:
    """Parse sbatch options into ``options``; return what follows them
    (the script and its arguments)."""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return tokens[index + 1:]
        if token.startswith("--"):
            name, has_value, value = token[2:].partition("=")
            if name in SBATCH_FLAGS:
                if has_value and name != "exclusive":
                    raise ShimError(f"sbatch option --{name} takes no value")
                options[name] = value if has_value else True
            elif name in SBATCH_VALUES:
                if not has_value:
                    index += 1
                    if index >= len(tokens):
                        raise ShimError(f"sbatch option --{name} needs a value")
                    value = tokens[index]
                options[name] = value
            else:
                raise ShimError(f"the held shim does not support the sbatch option --{name}")
        elif token.startswith("-") and len(token) > 1:
            letter = token[1]
            if letter not in SBATCH_SHORT:
                raise ShimError(f"the held shim does not support the sbatch option -{letter}")
            value = token[2:]
            if not value:
                index += 1
                if index >= len(tokens):
                    raise ShimError(f"sbatch option -{letter} needs a value")
                value = tokens[index]
            options[SBATCH_SHORT[letter]] = value
        else:
            if directives:
                raise ShimError(f"cannot read the #SBATCH line value {token!r}")
            return tokens[index:]
        index += 1
    return []


def script_directives(text: str) -> list[str]:
    tokens: list[str] = []
    for line in text.splitlines()[1:]:
        stripped = line.strip()
        if stripped.startswith("#SBATCH"):
            tokens.extend(shlex.split(stripped[len("#SBATCH"):], comments=True))
        elif stripped and not stripped.startswith("#"):
            break
    return tokens


def build_spec(args: list[str], hold: str) -> tuple[dict, bytes]:
    cli: dict = {}
    rest = parse_sbatch_options(list(args), cli)
    if "wrap" in cli:
        if rest:
            raise ShimError("sbatch --wrap takes no script")
        script = f"#!/bin/sh\n{cli['wrap']}\n".encode()
        script_path, script_args = "", []
    elif rest:
        script_path, script_args = rest[0], rest[1:]
        try:
            script = Path(script_path).read_bytes()
        except OSError as error:
            raise ShimError(f"Unable to open file {script_path}: {error.strerror}") from None
    else:
        script, script_path, script_args = sys.stdin.buffer.read(), "", []
    if not script.startswith(b"#!"):
        raise ShimError("This does not look like a batch script. The first line must start with #! "
                        "followed by the path to an interpreter.")
    options: dict = {}
    parse_sbatch_options(script_directives(script.decode(errors="replace")), options, directives=True)
    options.update(cli)
    for refused in ("signal",):
        if refused in options and str(options[refused]).startswith("B:"):
            raise ShimError("the held shim cannot signal a batch shell only (--signal=B:...)")
    nodes = str(options.get("nodes", "1"))
    if max(int(part) for part in nodes.split("-") if part) > 1:
        raise ShimError(f"the held shim runs one node jobs only (--nodes={nodes})")
    for name in ("ntasks", "ntasks-per-node"):
        if name in options and int(options[name]) > 1:
            raise ShimError(f"the held shim runs one task jobs only (--{name}={options[name]})")
    workdir = os.path.abspath(options.get("chdir") or os.getcwd())
    time_value = options.get("time")
    spec = {
        "hold": hold,
        "name": options.get("job-name") or (Path(script_path).name if script_path else "wrap" if "wrap" in cli else "sbatch"),
        "user": user_name(),
        "uid": os.getuid(),
        "submitted": time.time(),
        "submit_host": socket.gethostname(),
        "workdir": workdir,
        "script_source": os.path.abspath(script_path) if script_path else "",
        "script_args": script_args,
        "cpus": int(options.get("cpus-per-task", 1)),
        "mem": options.get("mem"),
        "mem_mb": parse_memory_mb(options["mem"]) if options.get("mem") not in (None, "0") else None,
        "mem_per_cpu": options.get("mem-per-cpu"),
        "gres": options.get("gres"),
        "gpus_option": options.get("gpus"),
        "gpus": gpu_count(options.get("gres"), options.get("gpus")),
        "time": time_value,
        "time_seconds": parse_duration(time_value) if time_value else None,
        "export": options.get("export", "ALL"),
        "output": options.get("output"),
        "error": options.get("error"),
        "input": options.get("input"),
        "open_mode": options.get("open-mode"),
        "signal": options.get("signal"),
        "exclude": options.get("exclude"),
        "nodelist": options.get("nodelist"),
        "parsable": bool(options.get("parsable")),
        "test_only": bool(options.get("test-only")),
        "allocation_options": {key: options[key] for key in SBATCH_ALLOCATION_ONLY if key in options},
        "argv": list(args),
    }
    return spec, script


@contextlib.contextmanager
def hold_lock(hold: str):
    """Serialize the GPU check and the record creation of one held job
    across processes (and login nodes: a POSIX lock on shared storage)."""
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(root / f".lock-{hold}", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.lockf(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)  # closing releases the lock


def active_jobs(hold: str) -> list[tuple[str, dict, str]]:
    """(shim id, spec, state) of the pending or running shim jobs of a held
    job; a job whose srun has exited no longer holds anything."""
    out = []
    for record in all_records():
        spec = record.spec()
        if spec.get("hold") != hold or record.ended():
            continue
        status = job_status(record)
        if not status["terminal"]:
            out.append((record.job_id, spec, status["state"].split(" ", 1)[0]))
    return out


def share_problem(spec: dict, info: dict) -> str | None:
    """Why the job does not fit beside the held job's active shim jobs: its
    GPUs (two 8 GPU runs never share the node), CPUs or memory. Refused
    rather than queued, so that no step waits unseen behind another and
    every step limit is cut when it starts."""
    if _flag("HOLD_QUEUE"):
        return None
    busy = active_jobs(spec["hold"])
    checks = [("gpus", "GPUs", info["gpus"])]
    if not _flag("HOLD_OVERLAP"):  # overlapping steps share CPUs and memory by design
        checks += [("cpus", "CPUs", info["cpus"]), ("mem_mb", "MiB of memory", info["mem_mb"])]
    for key, label, total in checks:
        wanted = spec.get(key) or 0
        holders = [(job_id, other.get(key) or 0, state) for job_id, other, state in busy if other.get(key)]
        used = sum(count for _, count, _ in holders)
        if not total or not wanted or used + wanted <= total:
            continue
        jobs = ", ".join(f"{job_id} ({state}, {count} {label})" for job_id, count, state in holders)
        return (f"the job asks {wanted} {label} but shim jobs {jobs} already hold {used} of the held job's "
                f"{total}; submit it when they end (HOLD_QUEUE=1 lets it wait for them instead)")
    return None


def new_record(hold: str) -> Path:
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    base = SHIM_BASE + int(hold) * SEQ_LIMIT
    used = [int(path.name) - base for path in root.iterdir()
            if path.name.isdigit() and base < int(path.name) < base + SEQ_LIMIT]
    seq = max(used, default=0) + 1
    while seq < SEQ_LIMIT:
        path = root / str(base + seq)
        try:
            path.mkdir(mode=0o700)
            return path
        except FileExistsError:
            seq += 1
    raise ShimError(f"the held job {hold} has used all {SEQ_LIMIT - 1} shim job ids")


def sbatch_main(args: list[str]) -> int:
    hold = hold_job()
    if hold is None:
        exec_real("sbatch", args)
    spec, script = build_spec(args, hold)
    if release_requested():
        raise ShimError(f"the release file of the held job {hold} exists ({os.environ['HOLD_RELEASE']})")
    info = hold_info(hold)
    if info is None or info["state"] not in ("PENDING", "CONFIGURING", "RUNNING", "REQUEUED"):
        state = "unknown to Slurm" if info is None else info["state"]
        raise ShimError(f"the held job {hold} is {state}; unset HOLD_JOB to submit to Slurm or hold a new node")
    problems = fit_problems(spec, info)
    if problems:
        raise ShimError("; ".join(problems))
    with hold_lock(hold):
        # Checked and recorded under one lock: of two concurrent 8 GPU
        # submissions exactly one is accepted.
        problem = share_problem(spec, info)
        if problem:
            raise ShimError(problem)
        if spec["test_only"]:
            print(f"sbatch: held shim: the job would run as a step of the held job {hold} ({info['state']})",
                  file=sys.stderr)
            return 0
        path = new_record(hold)
        record = Record(path)
        try:
            spec["job_id"] = record.job_id
            (path / "script").write_bytes(script)
            (path / "script").chmod(0o700)
            record.touch()
            record.write("spec.json", spec)
        except BaseException:
            shutil.rmtree(path, ignore_errors=True)
            raise
    try:
        log = open(path / "supervisor.log", "ab")
        try:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_supervise", str(path)],
                             cwd=spec["workdir"], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             start_new_session=True, close_fds=True)
        finally:
            log.close()
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise
    print(record.job_id if spec["parsable"] else f"Submitted batch job {record.job_id}", flush=True)
    print(f"sbatch: held shim: job {record.job_id} runs as a step of the held job {hold}", file=sys.stderr)
    return 0


# the supervisor


def expand_filename(pattern: str | None, spec: dict, node: str, default: str) -> str:
    """sbatch's filename patterns, expanded here because the step's own
    expansion would name the held job; the result is escaped for srun."""
    numbers = {"A": spec["job_id"], "j": spec["job_id"], "J": spec["job_id"], "a": "4294967294",
               "n": "0", "t": "0"}

    def replace(match: re.Match) -> str:
        width, kind = match.group(1), match.group(2)
        if kind == "%":
            return "%"
        if kind in numbers:
            return numbers[kind].zfill(int(width)) if width else numbers[kind]
        return {"x": spec["name"], "u": spec["user"], "N": node.split(".")[0], "s": "batch"}[kind]

    expanded = SBATCH_PATTERN.sub(replace, pattern or default)
    if not os.path.isabs(expanded):
        expanded = os.path.join(spec["workdir"], expanded)
    return expanded


def step_argv(spec: dict, info: dict, record: Record, time_limit: str | None = None) -> list[str]:
    output = expand_filename(spec.get("output"), spec, info["node"], "slurm-%j.out")
    error = expand_filename(spec.get("error"), spec, info["node"], "") if spec.get("error") else output
    argv = [real_binary("srun"), f"--jobid={spec['hold']}", f"--job-name={spec['name']}", "--nodes=1",
            "--ntasks=1", f"--cpus-per-task={spec['cpus']}", "--exact", f"--export={spec['export']}",
            f"--chdir={spec['workdir']}", "--output=" + output.replace("%", "%%"),
            "--error=" + error.replace("%", "%%"), "--verbose"]
    argv.append("--input=" + spec["input"].replace("%", "%%") if spec.get("input") else "--input=none")
    if spec.get("mem_mb"):
        argv.append(f"--mem={spec['mem_mb']}M")
    elif spec.get("mem_per_cpu"):
        argv.append(f"--mem-per-cpu={spec['mem_per_cpu']}")
    if spec.get("gpus_option"):
        argv.append(f"--gpus={spec['gpus_option']}")
    if spec.get("gres"):
        argv.append(f"--gres={spec['gres']}")
    elif not spec.get("gpus_option"):
        argv.append("--gres=none")  # a step otherwise gets every GPU of the held job
    if time_limit or spec.get("time"):
        argv.append(f"--time={time_limit or spec['time']}")
    if spec.get("open_mode"):
        argv.append(f"--open-mode={spec['open_mode']}")
    if spec.get("signal"):
        argv.append(f"--signal={spec['signal']}")
    if _flag("HOLD_OVERLAP"):
        argv.append("--overlap")
    argv += [str(record.path / "script"), *spec["script_args"]]
    return argv


def step_environment(spec: dict) -> dict:
    """The submission environment without Slurm's input variables, which
    would steer srun (a batch job starts with fresh ones too)."""
    environment = {key: value for key, value in os.environ.items()
                   if not (key.startswith(("SLURM_", "SRUN_", "SALLOC_", "SBATCH_")) and key != "SLURM_CONF")}
    environment["HELD_SHIM_JOB_ID"] = spec["job_id"]
    environment["HELD_SHIM_HOLD_JOB"] = spec["hold"]
    environment["SLURM_SUBMIT_DIR"] = spec["workdir"]
    return environment


def _heartbeat(record: Record, stop: threading.Event) -> None:
    interval = max(0.02, min(poll_seconds(), 15.0))
    while not stop.is_set():
        try:
            record.touch()
        except OSError:
            pass
        stop.wait(interval)


def scan_step(record: Record, log_path: Path) -> dict | None:
    """The step id from srun's verbose log, recorded once srun names it."""
    step = record.step()
    if step:
        return step
    try:
        match = STEP_RE.search(log_path.read_text(errors="replace"))
    except OSError:
        return None
    if match is None:
        return None
    try:
        record.write("step.json", {"step": match.group(1), "node": match.group(2) or "", "start": time.time()})
    except OSError:
        return None  # shared storage hiccup: the next scan records it
    return record.step()


def _last_error(log_path: Path) -> str:
    try:
        lines = [line.strip() for line in log_path.read_text().splitlines() if "error" in line.lower()]
    except OSError:
        return ""
    return lines[-1][:300] if lines else ""


def supervise(record: Record) -> dict:
    spec = record.spec()
    hold = spec["hold"]
    poll = poll_seconds()
    # 1. wait until the held job runs
    failures = 0
    while True:
        if record.cancel():
            return record.finalize(f"CANCELLED by {record.cancel().get('uid', os.getuid())}", "0:0",
                                   "cancelled while pending")
        if release_requested():
            return record.finalize("FAILED", "1:0", f"the release file of the held job {hold} exists")
        try:
            info = hold_info(hold)
        except ShimError:
            failures += 1  # a slurmctld timeout: retry, as the harness's own poll does
            if failures >= 30:
                raise
            time.sleep(poll)
            continue
        failures = 0
        if info is None or info["state"] in TERMINAL:
            state = "unknown to Slurm" if info is None else info["state"]
            return record.finalize("FAILED", "1:0", f"the held job {hold} is {state}")
        if info["state"] == "RUNNING" and info["node"]:
            break
        time.sleep(poll)
    problems = fit_problems(spec, info)
    if problems:
        return record.finalize("FAILED", "1:0", "; ".join(problems))
    # The step's limit ends HOLD_END_MARGIN before the held job does: a step
    # Slurm stops at its own limit reads TIMEOUT and gets SIGTERM and KillWait,
    # where the held job's end would take it down at once.
    usable, wanted = usable_seconds(info), spec.get("time_seconds")
    limit_seconds = wanted if usable is None or (wanted and wanted <= usable) else usable
    time_limit = None if limit_seconds == wanted else format_duration(limit_seconds)
    # 2. run the batch script as one step of the held job
    # srun writes its own log (not a pipe to this process) and runs in its own
    # session, so the step does not end with this supervisor.
    log_path = record.path / "srun.log"
    with open(log_path, "ab") as log:
        process = subprocess.Popen(step_argv(spec, info, record, time_limit), cwd=spec["workdir"],
                                   env=step_environment(spec), stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True)
    SRUN["process"] = process
    launched = {"pid": process.pid, "host": socket.gethostname(), "start": time.time(),
                "limit_seconds": limit_seconds, "limit_cut": time_limit is not None}
    for attempt in range(30):
        try:
            record.write("srun.json", launched)
            break
        except OSError:
            if attempt == 29:
                process.send_signal(signal.SIGTERM)  # an untracked step must not run on
                process.wait()
                raise
            time.sleep(1)
    aborted = False
    terminated_at = None
    killed = False
    signalled = False
    while process.poll() is None:
        cancel = record.cancel()
        step = scan_step(record, log_path)
        if cancel:
            if step is None and not aborted:
                process.send_signal(signal.SIGTERM)  # srun drops a step it is still waiting for
                aborted = True
            elif step is not None:
                requested = float(cancel.get("time", time.time()))
                grace = min(5.0, max(1.0, _env_float("HOLD_KILL_WAIT", 30.0) / 3))
                if not signalled and cancel.get("signalled") != step["step"]:
                    if time.time() - requested < grace:
                        time.sleep(min(poll, 0.2))  # scancel may still be signalling it
                        continue
                    # scancel found no step yet (srun had just created it) or
                    # was interrupted before it signalled: SIGTERM it here
                    run_real("scancel", ["--signal=CONT", step["step"]])
                    run_real("scancel", ["--signal=TERM", step["step"]])
                    terminated_at = time.time()
                signalled = True
                terminated_at = terminated_at or requested
                if not killed and time.time() - terminated_at >= _env_float("HOLD_KILL_WAIT", 30.0):
                    run_real("scancel", [step["step"]])  # SIGKILL, as Slurm ends a job after KillWait
                    killed = True
        time.sleep(min(poll, 1.0))
    returncode = process.returncode
    try:
        record.write("ended.json", {"time": time.time(), "returncode": returncode})
    except OSError:
        pass  # only the COMPLETING view and late cancels depend on it
    step = scan_step(record, log_path)
    # 3. the step's own accounting gives the state and the exit code
    if step:
        deadline = time.time() + _env_float("HOLD_ACCOUNTING_WAIT", 180.0)
        accounting = None
        while True:
            accounting = step_accounting(step["step"])
            if _accounting_terminal(accounting) and not _early_completed(accounting, returncode, hold):
                break
            if time.time() >= deadline:
                break
            time.sleep(min(poll, 5.0))
        if _accounting_terminal(accounting):
            if _early_completed(accounting, returncode, hold):
                if returncode != 0 and hold_running(hold) is False:
                    return record.finalize(_cancelled_state(record, "CANCELLED"), exit_from_status(returncode),
                                           f"the held job ended under the step; srun saw status {returncode} "
                                           f"while its accounting still read {accounting[0]} {accounting[1]}")
                return record.finalize(_cancelled_state(record, accounting[0]), accounting[1],
                                       f"srun ended with status {returncode}; accounting read {accounting[0]}")
            return record.finalize(_cancelled_state(record, accounting[0]), accounting[1])
        exit_code = exit_from_status(returncode)
        return record.finalize(_cancelled_state(record, "COMPLETED" if exit_code == "0:0" else "FAILED"), exit_code,
                               "no accounting record of the step; state from srun's exit status")
    if record.cancel():
        return record.finalize(f"CANCELLED by {record.cancel().get('uid', os.getuid())}", "0:0",
                               "cancelled while waiting for step resources")
    exit_code = exit_from_status(returncode)
    return record.finalize("FAILED", "1:0" if exit_code == "0:0" else exit_code,
                           _last_error(log_path) or f"srun ended with status {returncode} before the step started")


def exit_from_status(returncode: int) -> str:
    """Slurm's code:signal from a process status (negative: killed by a
    signal; above 128: a shell's report of one)."""
    if returncode < 0:
        return f"0:{-returncode}"
    if returncode > 128:
        return f"0:{returncode - 128}"
    return f"{returncode}:0"


SRUN: dict = {}  # the supervisor's srun, once launched


def supervise_main(path: str) -> int:
    record = Record(Path(path))
    record.write("supervisor.json", {"pid": os.getpid(), "host": socket.gethostname(), "start": time.time()})
    stop = threading.Event()
    beat = threading.Thread(target=_heartbeat, args=(record, stop), daemon=True)
    beat.start()
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        supervise(record)
    except BaseException as error:
        process = SRUN.get("process")
        if process is not None and process.poll() is None:
            # Its srun still runs the step: leave the record open. Once the
            # heartbeat stops, readers take the step's end from accounting
            # (the path a killed supervisor takes), so no FAILED is written
            # while the step still holds the GPUs.
            print(f"shim supervisor error with srun {process.pid} alive: {type(error).__name__}: {error}",
                  file=sys.stderr, flush=True)
            raise
        record.finalize("FAILED", "1:0", f"shim supervisor error: {type(error).__name__}: {error}")
        raise
    finally:
        stop.set()
    return 0


# squeue

SQUEUE_VALUES_SHORT = set("AMoOijLnpqRSstuw")
SQUEUE_VALUES_LONG = {"account", "clusters", "format", "Format", "iterate", "jobs", "licenses", "name",
                      "partition", "qos", "reservation", "sort", "steps", "states", "user", "nodelist",
                      "nodelist-filter"}
SQUEUE_DEFAULT = "%.18i %.9P %.8j %.8u %.2t %.10M %.6D %R"
SQUEUE_LONG = "%.18i %.9P %.8j %.8u %.8T %.10M %.9l %.6D %R"
SQUEUE_HEADERS = {"i": "JOBID", "A": "JOBID", "j": "NAME", "T": "STATE", "t": "ST", "u": "USER",
                  "P": "PARTITION", "N": "NODELIST", "M": "TIME", "l": "TIME_LIMIT", "L": "TIME_LEFT",
                  "D": "NODES", "C": "CPUS", "m": "MIN_MEMORY", "b": "TRES_PER_NODE", "q": "QOS",
                  "a": "ACCOUNT", "R": "NODELIST(REASON)", "V": "SUBMIT_TIME", "S": "START_TIME",
                  "e": "END_TIME", "Z": "WORK_DIR", "o": "COMMAND", "k": "COMMENT"}
FORMAT_RE = re.compile(r"%(\.?)(\d*)([A-Za-z])")


def parse_options(tokens: list[str], short_values: set, long_values: set) -> tuple[list[tuple[str, str | None]], list[str]]:
    """(option, value) pairs in order and the positional words."""
    pairs: list[tuple[str, str | None]] = []
    words: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("--") and len(token) > 2:
            name, has_value, value = token[2:].partition("=")
            if name in long_values and not has_value and index + 1 < len(tokens):
                index += 1
                value, has_value = tokens[index], "="
            pairs.append(("--" + name, value if has_value else None))
        elif token.startswith("-") and len(token) > 1:
            letter = token[1]
            if letter in short_values:
                value = token[2:]
                if not value and index + 1 < len(tokens):
                    index += 1
                    value = tokens[index]
                pairs.append(("-" + letter, value))
            else:
                pairs.extend(("-" + item, None) for item in token[1:])
        else:
            words.append(token)
        index += 1
    return pairs, words


def option(pairs, *names: str) -> str | None:
    found = None
    for name, value in pairs:
        if name in names:
            found = value if value is not None else ""
    return found


def rebuild(pairs, words, *, replace: dict) -> list[str]:
    out: list[str] = []
    for name, value in pairs:
        if name in replace:
            continue
        out.append(name if value is None else (f"{name}={value}" if name.startswith("--") else f"{name}{value}"))
    for name, value in replace.items():
        if value is not None:
            out.append(f"{name}={value}" if name.startswith("--") else f"{name}{value}")
    return out + words


def _job_fields(record: Record, status: dict) -> dict:
    spec = record.spec()
    step = record.step() or {}
    start = step.get("start")
    end = status.get("end") if status["terminal"] else None
    used = (end or time.time()) - start if start else 0
    state = status["state"].split(" ", 1)[0]
    launched = read_json(record.path / "srun.json") or {}
    limit = launched["limit_seconds"] if "limit_seconds" in launched else spec.get("time_seconds")
    reason = status.get("node") if state == "RUNNING" else f"(HeldJob={spec.get('hold')})"
    return {"id": record.job_id, "name": spec.get("name", ""), "state": status["state"], "state_short": state,
            "compact": COMPACT.get(state, state[:2]), "user": spec.get("user", ""),
            "partition": spec.get("allocation_options", {}).get("partition", ""),
            "node": status.get("node") or "", "used": used, "limit": limit,
            "left": None if limit is None else limit - used, "cpus": spec.get("cpus", 1),
            "mem": spec.get("mem") or "", "gpus": spec.get("gpus", 0),
            "qos": spec.get("allocation_options", {}).get("qos", ""),
            "account": spec.get("allocation_options", {}).get("account", ""),
            "reason": reason or "", "submitted": spec.get("submitted"), "start": start, "end": end,
            "workdir": spec.get("workdir", ""), "command": spec.get("script_source", ""),
            "comment": f"held step {status.get('step') or 'pending'} of job {spec.get('hold')}",
            "exit": status.get("exit", "0:0"), "step": status.get("step") or ""}


def squeue_value(kind: str, fields: dict) -> str:
    values = {
        "i": fields["id"], "A": fields["id"], "j": fields["name"], "T": fields["state_short"],
        "t": fields["compact"], "u": fields["user"], "P": fields["partition"], "N": fields["node"],
        "M": format_duration(fields["used"]), "l": format_duration(fields["limit"]),
        "L": format_duration(fields["left"]), "D": "1", "C": str(fields["cpus"]), "m": fields["mem"],
        "b": f"gres/gpu:{fields['gpus']}" if fields["gpus"] else "N/A", "q": fields["qos"],
        "a": fields["account"], "R": fields["reason"], "V": iso(fields["submitted"]),
        "S": iso(fields["start"]), "e": iso(fields["end"]), "Z": fields["workdir"], "o": fields["command"],
        "k": fields["comment"],
    }
    return values.get(kind, "")


def render_squeue(fmt: str, fields: dict | None) -> str:
    out, last = [], 0
    for match in FORMAT_RE.finditer(fmt):
        out.append(fmt[last:match.start()].replace("%%", "%"))
        right, width, kind = match.group(1), match.group(2), match.group(3)
        value = SQUEUE_HEADERS.get(kind, kind.upper()) if fields is None else squeue_value(kind, fields)
        if width:
            value = value[:int(width)]
            value = value.rjust(int(width)) if right else value.ljust(int(width))
        out.append(value)
        last = match.end()
    out.append(fmt[last:].replace("%%", "%"))
    return "".join(out).rstrip() if fields is None else "".join(out)


def _names_shim_id(args: list[str], short_values: set, long_values: set) -> bool:
    pairs, _ = parse_options(args, short_values, long_values)
    jobs = option(pairs, "-j", "--jobs") or ""
    return any(is_shim_id(item.split(".")[0]) for item in jobs.split(","))


def squeue_main(args: list[str]) -> int:
    records = all_records()
    if not records and not _names_shim_id(args, SQUEUE_VALUES_SHORT, SQUEUE_VALUES_LONG):
        exec_real("squeue", args)
    pairs, words = parse_options(args, SQUEUE_VALUES_SHORT, SQUEUE_VALUES_LONG)
    noheader = option(pairs, "-h", "--noheader") is not None
    fmt = option(pairs, "-o", "--format")
    if fmt is None or option(pairs, "-O", "--Format") is not None:
        fmt = SQUEUE_LONG if option(pairs, "-l", "--long") is not None else SQUEUE_DEFAULT
    jobs = option(pairs, "-j", "--jobs")
    shown: list[str] = []
    if jobs:
        ids = [item for item in jobs.split(",") if item]
        shim_ids = [item for item in ids if is_shim_id(item)]
        if not shim_ids:
            exec_real("squeue", args)
        real_ids = [item for item in ids if not is_shim_id(item)]
        rc = 0
        header_done = noheader
        if real_ids:
            completed = run_real("squeue", rebuild(pairs, words, replace={"--jobs": ",".join(real_ids), "-j": None}))
            rc = forward(completed)
            header_done = True
        known = False
        for job_id in shim_ids:
            record = Record.find(job_id)
            if record is None:
                continue
            known = True
            status = job_status(record)
            if not status["terminal"]:
                shown.append(render_squeue(fmt, _job_fields(record, status)))
        if not known and not real_ids:
            print("slurm_load_jobs error: Invalid job id specified", file=sys.stderr)
            return 1
        if not header_done:
            print(render_squeue(fmt, None))
        for line in shown:
            print(line)
        return rc
    completed = run_real("squeue", args)
    rc = forward(completed)
    if rc:
        return rc
    blocked = ("-s", "--steps", "-w", "--nodelist", "-A", "--account", "-q", "--qos", "-R", "--reservation",
               "-L", "--licenses", "-M", "--clusters", "-p", "--partition", "-r", "--array")
    if any(name in blocked for name, _ in pairs):
        return rc
    users = option(pairs, "-u", "--user")
    if users and not ({user_name(), str(os.getuid())} & set(users.split(","))):
        return rc
    names = option(pairs, "-n", "--name")
    states = option(pairs, "-t", "--states")
    for record in records:
        status = job_status(record)
        if status["terminal"]:
            continue
        fields = _job_fields(record, status)
        if names and fields["name"] not in names.split(","):
            continue
        if states and states.lower() != "all":
            wanted = {item.upper() for item in states.split(",")}
            if fields["state_short"] not in wanted and fields["compact"] not in wanted:
                continue
        print(render_squeue(fmt, fields))
    return rc


# sacct

SACCT_VALUES_SHORT = set("AjoMSEsuCNrLTkKwWxq")
SACCT_VALUES_LONG = {"accounts", "jobs", "format", "starttime", "endtime", "state", "user", "uid",
                     "clusters", "partition", "nodelist", "name", "qos", "constraints", "reason",
                     "delimiter", "timelimit-min", "timelimit-max", "wckeys", "gid", "group"}
SACCT_DEFAULT = "JobID,JobName,Partition,Account,AllocCPUS,State,ExitCode"
SACCT_BRIEF = "JobID,State,ExitCode"


def sacct_value(name: str, fields: dict) -> str:
    key = name.lower()
    values = {
        "jobid": fields["id"], "jobidraw": fields["id"], "jobname": fields["name"],
        "partition": fields["partition"], "account": fields["account"], "user": fields["user"],
        "alloccpus": str(fields["cpus"]), "ncpus": str(fields["cpus"]), "reqcpus": str(fields["cpus"]),
        "state": fields["state"], "exitcode": fields["exit"], "derivedexitcode": "0:0",
        "start": iso(fields["start"]) if fields["start"] else "Unknown", "end": iso(fields["end"]) if fields["end"] else "Unknown",
        "submit": iso(fields["submitted"]), "elapsed": format_duration(fields["used"]),
        "nodelist": fields["node"] or "None assigned", "nnodes": "1", "timelimit": format_duration(fields["limit"]),
        "reqmem": fields["mem"], "workdir": fields["workdir"], "comment": fields["comment"],
        "qos": fields["qos"],
    }
    return values.get(key, "")


def sacct_main(args: list[str]) -> int:
    records = all_records()
    if not records and not _names_shim_id(args, SACCT_VALUES_SHORT, SACCT_VALUES_LONG):
        exec_real("sacct", args)
    pairs, words = parse_options(args, SACCT_VALUES_SHORT, SACCT_VALUES_LONG)
    jobs = option(pairs, "-j", "--jobs")
    if not jobs:
        exec_real("sacct", args)
    ids = [item for item in jobs.split(",") if item]
    shim_ids = [item for item in ids if is_shim_id(item.split(".")[0])]
    if not shim_ids:
        exec_real("sacct", args)
    real_ids = [item for item in ids if item not in shim_ids]
    noheader = option(pairs, "-n", "--noheader") is not None
    parsable2 = option(pairs, "-P", "--parsable2") is not None
    parsable = option(pairs, "-p", "--parsable") is not None
    delimiter = option(pairs, "--delimiter") or "|"
    fmt = option(pairs, "-o", "--format")
    if not fmt:
        fmt = SACCT_BRIEF if option(pairs, "-b", "--brief") is not None else SACCT_DEFAULT
    names = [item.strip() for item in fmt.split(",") if item.strip()]
    columns = []
    for item in names:
        name, _, width = item.partition("%")
        wide = 18 if name.lower() in ("jobid", "jobidraw") else 10  # a shim id has 16 digits
        columns.append((name, int(width) if width.isdigit() else max(wide, len(name))))
    rc = 0
    header_done = noheader
    if real_ids:
        rc = forward(run_real("sacct", rebuild(pairs, words, replace={"--jobs": ",".join(real_ids), "-j": None})))
        header_done = True

    def line(values: list[str]) -> str:
        if parsable2 or parsable:
            return delimiter.join(values) + (delimiter if parsable and not parsable2 else "")
        return " ".join(value[:width].rjust(width) for value, (_, width) in zip(values, columns))

    if not header_done:
        print(line([name for name, _ in columns]))
        if not (parsable or parsable2):
            print(" ".join("-" * width for _, width in columns))
    for job_id in shim_ids:
        record = Record.find(job_id)
        if record is None or "." in job_id:
            continue
        status = job_status(record)
        fields = _job_fields(record, status)
        print(line([sacct_value(name, fields) for name, _ in columns]))
    return rc


# scancel

SCANCEL_VALUES_SHORT = set("AMnpqRstuw")
SCANCEL_VALUES_LONG = {"account", "clusters", "name", "jobname", "partition", "qos", "reservation", "signal",
                       "state", "user", "nodelist", "wckey", "sibling"}
SCANCEL_FILTERS = ("-A", "--account", "-n", "--name", "--jobname", "-p", "--partition", "-q", "--qos",
                   "-R", "--reservation", "-t", "--state", "-u", "--user", "-w", "--nodelist", "--wckey",
                   "--me", "-c", "--cron")


def cancel_shim(job_id: str, signal_name: str | None) -> int:
    record = Record.find(job_id)
    if record is None:
        print(f"scancel: error: Kill job error on job id {job_id}: Invalid job id specified", file=sys.stderr)
        return 1
    status = job_status(record)
    # Once srun has exited the job is completing: Slurm refuses a cancel
    # then (a signal to an ended step would succeed silently and change
    # nothing), so the job keeps the state its step ended with.
    if status["terminal"] or record.ended():
        print(f"scancel: error: Kill job error on job id {job_id}: Job/step already completing or completed",
              file=sys.stderr)
        return 1
    step = record.step()
    if signal_name:
        if step is None:
            print(f"scancel: error: Kill job error on job id {job_id}: Job is pending execution", file=sys.stderr)
            return 1
        return forward(run_real("scancel", [f"--signal={signal_name}", step["step"]]))
    cancel = record.cancel()
    if not cancel:
        cancel = {"time": time.time(), "uid": os.getuid(), "host": socket.gethostname(), "signalled": None}
        record.write("cancel.json", cancel)
    if step is not None:
        run_real("scancel", ["--signal=CONT", step["step"]])
        completed = run_real("scancel", ["--signal=TERM", step["step"]])
        if not completed.returncode:
            # the supervisor sends SIGTERM itself when this record lacks it
            record.write("cancel.json", {**cancel, "signalled": step["step"]})
        if record.heartbeat_age() <= _env_float("HOLD_STALE_SECONDS", 120.0):
            # The cancel is recorded and the supervisor carries it out (its
            # own SIGTERM if this one failed, SIGKILL after the kill wait),
            # so a signal that missed a step ending meanwhile is no error.
            return 0
        completed = run_real("scancel", [step["step"]])  # no supervisor left to escalate later
        if completed.returncode and "already completing" not in completed.stderr:
            return forward(completed)
    elif record.heartbeat_age() > _env_float("HOLD_STALE_SECONDS", 120.0):
        job_status(record)  # finalizes it as cancelled
    return 0


def scancel_main(args: list[str]) -> int:
    protected = protected_holds()
    pairs, words = parse_options(args, SCANCEL_VALUES_SHORT, SCANCEL_VALUES_LONG)
    shim_ids = [word for word in words if is_shim_id(word.split(".")[0].split("_")[0])]
    if not protected and not shim_ids:
        exec_real("scancel", args)
    if option(pairs, "-i", "--interactive") is not None:
        raise ShimError("the held shim does not support an interactive scancel")
    filters = [name for name, _ in pairs if name in SCANCEL_FILTERS]
    if filters:
        raise ShimError(f"refusing a scancel by filter ({', '.join(sorted(set(filters)))}) while the held job "
                        f"{', '.join(sorted(protected))} exists: it could match the held job; name job ids")
    if not words:
        raise ShimError("scancel names no job id")
    for word in words:
        base = re.match(r"[0-9]*", word).group(0)
        if plain_id(base) in protected and not re.fullmatch(rf"{base}\.[0-9]+", word):
            raise ShimError(f"refusing to cancel {word}: it is the held job or one of its own steps; "
                            f"create its release file to end it")
        if word in shim_ids and not re.fullmatch(r"[0-9]+", word):
            raise ShimError(f"shim job {word.split('.')[0].split('_')[0]} has no steps or array tasks of its own")
    unsupported = [name for name, _ in pairs if name not in ("-s", "--signal", "-Q", "--quiet", "-v", "--verbose",
                                                             "-b", "--batch", "-f", "--full", "-H", "--hurry")]
    if shim_ids and unsupported:
        raise ShimError(f"the held shim does not support {', '.join(unsupported)} for shim jobs")
    signal_name = option(pairs, "-s", "--signal")
    rc = 0
    real_words = [word for word in words if word not in shim_ids]
    if real_words:
        rc = forward(run_real("scancel", rebuild(pairs, [], replace={}) + real_words))
    for job_id in shim_ids:
        rc = max(rc, cancel_shim(job_id, signal_name))
    return rc


# scontrol

SCONTROL_READ = {"show", "listpids", "ping", "version", "getaddrs", "listjobs", "liststeps", "pidinfo",
                 "wait_job", "help", "-h", "--help", "-V", "--version"}


def scontrol_main(args: list[str]) -> int:
    records = all_records()
    protected = protected_holds()
    if not records and not protected:
        exec_real("scontrol", args)
    words = [word for word in args if not word.startswith("-")]
    command = words[0].lower() if words else ""
    if command == "show" and len(words) >= 3 and words[1].lower() in ("job", "jobs", "jobid") and is_shim_id(words[2]):
        record = Record.find(words[2])
        if record is None:
            print("slurm_load_jobs error: Invalid job id specified", file=sys.stderr)
            return 1
        status = job_status(record)
        fields = _job_fields(record, status)
        spec = record.spec()
        print(" ".join([
            f"JobId={fields['id']}", f"JobName={fields['name']}", f"UserId={fields['user']}({spec.get('uid')})",
            f"JobState={fields['state_short']}", f"ExitCode={fields['exit']}", f"HeldJob={spec.get('hold')}",
            f"StepId={fields['step'] or '(null)'}", f"NodeList={fields['node'] or '(null)'}",
            f"RunTime={format_duration(fields['used'])}", f"TimeLimit={format_duration(fields['limit'])}",
            f"SubmitTime={iso(fields['submitted'])}", f"StartTime={iso(fields['start'])}",
            f"EndTime={iso(fields['end'])}", f"NumCPUs={fields['cpus']}", f"MinMemoryNode={fields['mem'] or '0'}",
            f"TresPerNode=gres/gpu:{fields['gpus']}", f"WorkDir={fields['workdir']}", f"Command={fields['command']}",
        ]))
        return 0
    if command and command not in SCONTROL_READ:
        mentioned = {plain_id(item) for item in re.findall(r"[0-9]+", " ".join(words[1:]))}
        if mentioned & protected:
            raise ShimError(f"refusing scontrol {command} on the held job {', '.join(sorted(mentioned & protected))}")
        if any(is_shim_id(item) for item in mentioned):
            raise ShimError(f"scontrol {command} cannot change a shim job; cancel it and submit again")
    exec_real("scontrol", args)
    return 0


# srun


def srun_main(args: list[str]) -> int:
    args = list(args)
    position, job_id, separate = None, None, False
    for index, token in enumerate(args):
        if token == "--jobid" and index + 1 < len(args):
            position, job_id, separate = index, args[index + 1], True
            break
        if token.startswith("--jobid="):
            position, job_id = index, token.split("=", 1)[1]
            break
    from_environment = False
    if job_id is None:
        for name in ("SLURM_JOB_ID", "SLURM_JOBID"):
            if is_shim_id(os.environ.get(name, "")):
                job_id, from_environment = os.environ[name], True
                break
    if job_id is None or not is_shim_id(job_id):
        exec_real("srun", args)
    record = Record.find(job_id)
    if record is None:
        print(f"srun: error: Unable to confirm allocation for job {job_id}: Invalid job id specified", file=sys.stderr)
        return 1
    status = job_status(record)
    if status["state"] != "RUNNING":
        detail = "Job is pending execution" if not status["terminal"] else "Job/step already completing or completed"
        print(f"srun: error: Unable to confirm allocation for job {job_id}: {detail}", file=sys.stderr)
        return 1
    hold = record.spec()["hold"]
    if from_environment:
        for name in ("SLURM_JOB_ID", "SLURM_JOBID"):
            if name in os.environ:
                os.environ[name] = hold
    elif separate:
        args[position + 1] = hold
    else:
        args[position] = f"--jobid={hold}"
    exec_real("srun", args)
    return 0


# operator view


def jobs_main(args: list[str]) -> int:
    """List the shim jobs: id, name, held job, state, exit code, step, submit time, reason."""
    rows = [("JOBID", "NAME", "HOLD", "STATE", "EXIT", "STEP", "SUBMITTED", "REASON")]
    for record in all_records():
        status = job_status(record)
        spec = record.spec()
        rows.append((record.job_id, spec.get("name", ""), spec.get("hold", ""), status["state"],
                     status.get("exit", ""), status.get("step") or "", iso(spec.get("submitted")),
                     status.get("reason", "")))
    widths = [max(len(str(row[column])) for row in rows) for column in range(len(rows[0]) - 1)]
    for row in rows:
        print("  ".join(str(value).ljust(width) for value, width in zip(row, widths)) + "  " + str(row[-1]))
    return 0


def release_main(args: list[str]) -> int:
    """Create the held job's release file, refused while one of its shim
    jobs is active (its step would end with the held job); --force skips
    that check."""
    unknown = [arg for arg in args if arg != "--force"]
    if unknown:
        raise ShimError(f"release takes only --force, not {' '.join(unknown)}")
    hold = hold_job()
    path = os.environ.get("HOLD_RELEASE", "").strip()
    if not hold or not path:
        raise ShimError("release needs HOLD_JOB and HOLD_RELEASE")
    active = [(record.job_id, job_status(record)["state"]) for record in all_records()
              if record.spec().get("hold") == hold]
    active = [(job_id, state) for job_id, state in active if ACTIVE_STATES.get(state.split(" ", 1)[0], False)]
    if active and "--force" not in args:
        raise ShimError(f"shim jobs of the held job {hold} are active ({', '.join(f'{j} {s}' for j, s in active)}); "
                        f"their steps would end with it: wait for them, cancel them, or pass --force")
    Path(path).expanduser().touch()
    print(f"created {path}: the held job {hold} ends once its loop sees it")
    return 0


MAINS = {"sbatch": sbatch_main, "squeue": squeue_main, "sacct": sacct_main, "scancel": scancel_main,
         "scontrol": scontrol_main, "srun": srun_main, "jobs": jobs_main, "release": release_main}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(f"usage: heldslurm.py {{{','.join(MAINS)}}} [ARGS...]", file=sys.stderr)
        return 2
    tool, args = argv[0], argv[1:]
    if tool == "_supervise":
        return supervise_main(args[0])
    if tool not in MAINS:
        print(f"heldslurm.py: unknown command {tool!r}", file=sys.stderr)
        return 2
    try:
        return MAINS[tool](args)
    except ShimError as error:
        print(f"{tool if tool in TOOLS else 'heldslurm'}: error: held shim: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        if tool not in ("squeue", "sacct"):
            raise
        # The harness retries a status query only on a transient Slurm error
        # (its _TRANSIENT_ERRORS); a shared storage fault while reading the
        # records is one, and any other error would end its wait at once.
        print(f"slurm_load_jobs error: Socket timed out on send/recv operation "
              f"(held shim: cannot read the shim job records: {error})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
