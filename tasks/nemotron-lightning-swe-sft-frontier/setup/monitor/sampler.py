"""Node samples: GPUs, CPU, memory, disks and the run's phase.

One sample is one JSON line:

    {"t": epoch, "gpus": [{"index", "uuid", "name", "util", "mem_used_mb",
     "mem_total_mb", "power_w", "temp_c", "procs", "proc_names"}] or null,
     "gpu_error": text or null, "cpu": {"util", "cores", "load1"},
     "mem": {"total_mb", "available_mb", "used_pct", "swap_used_mb"},
     "disk": [{"path", "total_gb", "free_gb", "free_pct"}], "run": {lease summary} or null}

GPU values come from ``nvidia-smi --query-gpu`` (``[N/A]`` becomes null; a
MIG slice reports its parent GPU without utilization) and the processes per
GPU from ``--query-compute-apps``: their count, and the names
(``/proc/<pid>/comm``, never command lines) of those owned by this user
only. CPU utilization is the busy share of ``/proc/stat`` jiffies since the
previous sample.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable

GPU_QUERY = "index,uuid,name,utilization.gpu,memory.used,memory.total,power.draw,temperature.gpu"
APP_QUERY = "gpu_uuid,pid,used_memory"
GPU_FIELDS = ("index", "uuid", "name", "util", "mem_used_mb", "mem_total_mb", "power_w", "temp_c")


def _number(text: str):
    text = text.strip()
    if not text or text.startswith("[") or text.upper() in ("N/A", "NOT SUPPORTED"):
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return int(value) if value.is_integer() else value


def parse_gpus(text: str) -> list[dict]:
    gpus = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < len(GPU_FIELDS):
            continue
        row = dict(zip(GPU_FIELDS, parts))
        row["index"] = _number(row["index"])
        for key in ("util", "mem_used_mb", "mem_total_mb", "power_w", "temp_c"):
            row[key] = _number(row[key])
        gpus.append(row)
    return gpus


def parse_apps(text: str) -> dict[str, list[tuple[int, float | None]]]:
    apps: dict[str, list] = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3 or not parts[1].isdigit():
            continue
        apps.setdefault(parts[0], []).append((int(parts[1]), _number(parts[2])))
    return apps


def run_command(argv: list[str], timeout: float = 20.0) -> tuple[int, str]:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return -1, f"{type(error).__name__}: {error}"
    return done.returncode, done.stdout if done.returncode == 0 else (done.stderr or done.stdout)


def gpu_sample(nvidia_smi: str | None = "nvidia-smi", runner=run_command, proc_root: str = "/proc"):
    binary = shutil.which(nvidia_smi) if nvidia_smi else None
    if not binary:
        return None, "nvidia-smi not found"
    code, out = runner([binary, f"--query-gpu={GPU_QUERY}", "--format=csv,noheader,nounits"])
    if code != 0:
        return None, " ".join(out.split())[:300]
    gpus = parse_gpus(out)
    code, apps_out = runner([binary, f"--query-compute-apps={APP_QUERY}", "--format=csv,noheader,nounits"])
    apps = parse_apps(apps_out) if code == 0 else {}
    uid = os.getuid() if hasattr(os, "getuid") else None
    for gpu in gpus:
        procs = apps.get(gpu["uuid"], [])
        gpu["procs"] = len(procs)
        names = []
        for pid, _mem in procs[:16]:
            base = Path(proc_root, str(pid))
            try:
                if uid is not None and base.stat().st_uid != uid:
                    continue  # another user's process: counted, not named
                names.append((base / "comm").read_text().strip())
            except OSError:
                continue
        gpu["proc_names"] = sorted(set(names))[:8]
    return gpus, None


def cpu_times(proc_root: str = "/proc") -> tuple[int, int] | None:
    """(busy, total) jiffies of the aggregate cpu line."""
    try:
        with open(Path(proc_root) / "stat", encoding="utf-8") as stream:
            first = stream.readline().split()
    except OSError:
        return None
    if not first or first[0] != "cpu":
        return None
    values = [int(v) for v in first[1:] if v.isdigit()]
    if len(values) < 4:
        return None
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    total = sum(values[:8])
    return total - idle, total


def mem_sample(proc_root: str = "/proc") -> dict | None:
    info = {}
    try:
        with open(Path(proc_root) / "meminfo", encoding="utf-8") as stream:
            for line in stream:
                key, _, rest = line.partition(":")
                parts = rest.split()
                if parts and parts[0].isdigit():
                    info[key] = int(parts[0])
    except OSError:
        return None
    total = info.get("MemTotal")
    available = info.get("MemAvailable")
    if not total or available is None:
        return None
    swap = (info.get("SwapTotal", 0) - info.get("SwapFree", 0)) // 1024
    return {"total_mb": total // 1024, "available_mb": available // 1024,
            "used_pct": round(100.0 * (total - available) / total, 1), "swap_used_mb": swap}


def disk_sample(paths) -> list[dict]:
    out = []
    for path in paths:
        try:
            info = os.statvfs(path)
        except OSError as error:
            out.append({"path": str(path), "error": type(error).__name__})
            continue
        total = info.f_blocks * info.f_frsize
        free = info.f_bavail * info.f_frsize
        out.append({"path": str(path), "total_gb": round(total / 1024 ** 3, 1), "free_gb": round(free / 1024 ** 3, 1),
                    "free_pct": round(100.0 * free / total, 1) if total else None})
    return out


class Sampler:
    def __init__(self, disks=(), *, nvidia_smi: str | None = "nvidia-smi", proc_root: str = "/proc",
                 runner=run_command, lease_reader: Callable[[], dict] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.disks = list(disks)
        self.nvidia_smi, self.proc_root, self.runner = nvidia_smi, proc_root, runner
        self.lease_reader = lease_reader
        self.clock = clock
        self.previous = cpu_times(proc_root)

    def sample(self) -> dict:
        gpus, gpu_error = gpu_sample(self.nvidia_smi, self.runner, self.proc_root)
        now = cpu_times(self.proc_root)
        cpu = {"cores": os.cpu_count()}
        if now and self.previous and now[1] > self.previous[1]:
            cpu["util"] = round(100.0 * (now[0] - self.previous[0]) / (now[1] - self.previous[1]), 1)
        else:
            cpu["util"] = None
        self.previous = now
        try:
            cpu["load1"] = round(os.getloadavg()[0], 2)
        except OSError:
            cpu["load1"] = None
        record = {"t": round(self.clock(), 3), "gpus": gpus, "gpu_error": gpu_error, "cpu": cpu,
                  "mem": mem_sample(self.proc_root), "disk": disk_sample(self.disks), "run": None}
        if self.lease_reader is not None:
            try:
                record["run"] = self.lease_reader() or None
            except Exception as error:  # noqa: BLE001  (a sample never fails on the lease)
                record["run"] = {"error": type(error).__name__}
        return record


def loop(sampler: Sampler, out: Path, interval: float, count: int | None = None, duration: float | None = None,
         sleep=time.sleep, clock=time.time) -> int:
    """Append samples to ``out`` every ``interval`` seconds."""
    out.parent.mkdir(parents=True, exist_ok=True)
    started = clock()
    written = 0
    with open(out, "a", encoding="utf-8") as stream:
        while True:
            stream.write(json.dumps(sampler.sample(), sort_keys=True) + "\n")
            stream.flush()
            written += 1
            if count is not None and written >= count:
                return written
            if duration is not None and clock() - started >= duration:
                return written
            sleep(interval)
