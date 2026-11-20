"""NeMo Evaluator shards of one Judge round (DESIGN_v3 2.5, review R4; WP7).

A round runs each benchmark as NeMo Evaluator shard processes. Every shard is
a separate process with the recipe's ``max_concurrent: 15`` and its own
adapter proxy, started as

    <nel python> -I -B <d153nel>/entry.py eval run <config.yaml> [--resume]

where ``entry.py`` (WP1) installs hooks H1 to H4 after the pin check and then
calls NeMo Evaluator's own CLI in that process.

What this module does for the Judge:

* Benchmark set. ``ACTIVE_BENCHMARKS`` is the protocol's benchmark set:
  SWE-bench Verified and Terminal-Bench 2.1 since V3_PLAN.md WP-v3-5. Only
  SWE-bench Verified runs as NeMo Evaluator shards; Terminal-Bench 2.1 runs
  as the Judge's phase after the shards (``tb21.py``, Harbor 0.23.0 with
  AutoEnvScaling's Pi agent), so the TB2.1 shard paths below (staging,
  backend configs) are no longer used by any plan.
* Groups. A group is one dataset slice evaluated by ``shards`` processes
  that split it with NeMo Evaluator's own sharding (``NEL_SHARD_IDX`` and
  ``NEL_TOTAL_SHARDS``; ``engine/sharding.py``). Each group has its own
  staged dataset directory, so a gold and an empty gate pass, or a fixed
  round subset and a full split, never share a cache.
* Staging. Every id of the group is extracted from its vendored Harbor tar
  (WP9) into ``<group>/harbor_datasets/<cache_dir>``; the TB2.1 split takes
  the whole tar. NeMo Evaluator loads every task directory of the cache and
  downloads every registry task missing from it (``environments/harbor.py``),
  so the listing NeMo Evaluator reads must equal the staged ids: for a
  subset (the fixed round subsets of decision 2, a smoke or gate subset) the
  group gets copies of the registry and override files in which the entry of
  its split lists exactly those tasks, unchanged otherwise; a full split uses
  the vendored files themselves.
* Gate variants. ``gold`` and ``empty`` groups run NeMo Evaluator's oracle
  solver (``config/solvers.py`` ``OracleSolverConfig``) instead of the
  recipe's agent: the generated config's ``benchmarks[0].solver`` becomes
  ``{type: oracle}`` with the recipe's timeout values, recorded in a
  top level ``_d153_judge`` block (NeMo Evaluator strips top level keys that
  start with an underscore). The ``empty`` group adds an overlay whose
  ``solution/solve.sh`` changes nothing, so the oracle replays an empty
  patch (SMOKE_PLAN 5.2). The oracle has no model service, so no adapter
  proxy starts.
* Per trial limits. Every agent shard runs the recipe's own limits
  (``OFFICIAL_LIMITS``), pilot-fast rounds included since the P2 plan of
  2026-10-08. The quick limits of task owner decision 25 (50 iterations,
  1800 s, 900 s) and their derivation were removed in P2 (decision 31),
  when no Judge plan had set them since that plan and Work's dev proxy
  dropped its quick mode.
* Shard environment: exactly the DESIGN_v3 2.5 list (``PATH``, ``HOME``, the
  four ``HARBOR_*`` paths, ``NEL_SHARD_IDX``, ``NEL_TOTAL_SHARDS``,
  ``D153_SANDBOX_CONFIG``, ``D153_LEDGER_LOG``, ``D153_RECORDS_DIR``, the
  three ``RSI_SANDBOX_*`` values from the harness, ``HF_HUB_OFFLINE=1``) plus
  ``D153_MIRROR_WORK`` (WP5's work directory of the verify mirror, shared by
  the shards of a round). Everything else is unset, in particular
  ``SLURM_ARRAY_TASK_ID`` and ``SLURM_ARRAY_TASK_COUNT``, which NeMo
  Evaluator would read as a shard spec. ``-I -B`` keeps the interpreter
  isolated and writes no bytecode.
* Backend config (``D153_SANDBOX_CONFIG``, interface I1): the benchmark, the
  relay for SWE-V agent sandboxes of model rounds, networks ``none`` for
  SWE-V and ``public`` for TB2.1, the pins, the WP4 layers and WP5 mirror
  directories, and the mode for the backend's network guard; in
  ``gate-swe-online`` the operator's online verify environment.
* Staggered start (review R4). NeMo Evaluator's proxy prefers port 4000 and
  falls back to an ephemeral port only when a test bind fails
  (``adapters/proxy.py``), so shards started together can cross wire. Shards
  start one at a time: before the next one starts, the private log of the
  last one must show ``Adapter proxy ready at ... (port=N)`` and the TCP
  listener on port N must belong to that shard's process group
  (``/proc/net/tcp`` and ``tcp6`` inodes against ``/proc/<pid>/fd``). A port
  that another live shard of the round reported refuses the round, and so
  does a listener the shard does not own. A shard that exits before its
  ready line or before the check cannot carry traffic; the resume rule
  handles it like any other failed shard.
* Resume rule (DESIGN_v3 2.5, C4 2.2). A shard that exits nonzero, writes no
  results or leaves ``infra_error`` records is rerun with ``--resume``, at
  most twice. NeMo Evaluator's local runner skips a benchmark that its
  ``checkpoint.json`` lists as completed, which a run with ``infra_error``
  records is (``orchestration/orchestrator.py`` ``run_local``,
  ``engine/checkpoint.py``); the checkpoint file is therefore removed before
  a rerun, so ``--resume`` reaches the eval loop, which re executes exactly
  the ``infra_error`` records from its step logs (``engine/eval_loop.py``).
  Anything still failing after the second rerun is Infrastructure.
* Records. Every shard writes NeMo Evaluator's ``results.jsonl`` below its
  output directory; ``results()`` returns the rows of a group.

stdout and stderr of every child go to private files below the Judge's
``/tmp``; nothing a shard prints reaches the Judge's stdout.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

RECIPE_CONCURRENCY = 15
MAX_RESUMES = 2
PROXY_READY_SEC = 900.0
POLL_SEC = 0.5
STOP_GRACE_SEC = 60.0
OWNER_RETRY_SEC = 5.0
VARIANTS = ("agent", "gold", "empty")
# Every benchmark the code supports (groups, staging, backend configs).
BENCHMARKS = ("swe", "tb")
# The protocol's benchmark set: SWE-bench Verified and Terminal-Bench 2.1
# (V3_PLAN.md, WP-v3-5; decision 22 of 2026-10-06 had set SWE-bench Verified
# alone for v2). This is the one constant every Judge module reads, at call
# time: round and segment plans (tests/judge.py, whose TB2.1 groups run as
# the phase of tests/tb21.py after the shards), scoring, calibration and the
# round subsets (tests/evaluator.py, setup/prepare.py). This file is part of
# the protocol identity, and the identity also names the set explicitly.
ACTIVE_BENCHMARKS = ("swe", "tb")


def active_benchmarks() -> tuple[str, ...]:
    """The protocol's benchmark set, in ``BENCHMARKS`` order, read at call time."""
    active = tuple(b for b in BENCHMARKS if b in ACTIVE_BENCHMARKS)
    if not active or len(active) != len(ACTIVE_BENCHMARKS) or len(set(ACTIVE_BENCHMARKS)) != len(active):
        raise ValueError(f"ACTIVE_BENCHMARKS {ACTIVE_BENCHMARKS!r} must name supported benchmarks once each")
    return active


PROXY_READY_RE = re.compile(r"Adapter proxy ready at http://127\.0\.0\.1:(\d+) \(port=(\d+)\)")
SHARD_ENV_FROM_HARNESS = ("PATH", "RSI_SANDBOX_SOCKET", "RSI_SANDBOX_TOKEN", "RSI_SANDBOX_PYTHONPATH")
CHECKPOINT_FILE = "checkpoint.json"
RESULTS_FILE = "results.jsonl"
TRAFFIC_FILE = "model_traffic.jsonl"
EMPTY_SOLVE = "#!/bin/bash\n# d153 gate: the empty patch, nothing is changed (DESIGN_v3 2.2)\nexit 0\n"
ORACLE_KEYS = ("run_timeout", "timeout_strategy", "max_agent_timeout")
IMAGE_SHAPE = {"cpus": 4, "memory_mb": 8192, "lifetime_sec": 14400}
# Per trial limits of a SWE-V shard, every round's: the recipe's own
# (swebench-verified.yaml of the pinned Gym copy: max_iterations 200 with the
# turn counter's max_turns, run_timeout 10800 s, cmd_timeout 1800 s). A
# protocol constant (this file is part of the protocol identity); the tests
# check it against the pinned recipe and Work's dev proxy settings.
OFFICIAL_LIMITS = {"max_iterations": 200, "run_timeout": 10800, "cmd_timeout": 1800}

log = logging.getLogger("d153.shards")


class ShardInfrastructure(RuntimeError):
    """A shard could not be prepared, started or completed: Infrastructure."""

    outcome = "Infrastructure"

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- plan types


@dataclass(frozen=True)
class Group:
    """One dataset slice split over ``shards`` NeMo Evaluator processes."""

    key: str
    benchmark: str
    dataset: str
    ids: tuple[str, ...]
    repeats: int
    shards: int
    variant: str = "agent"

    def __post_init__(self) -> None:
        if self.benchmark not in BENCHMARKS:
            raise ValueError(f"group {self.key}: benchmark {self.benchmark!r}")
        if self.variant not in VARIANTS:
            raise ValueError(f"group {self.key}: variant {self.variant!r}")
        if not re.fullmatch(r"[a-z0-9-]+", self.key):
            raise ValueError(f"group key {self.key!r}")
        if not self.ids or len(set(self.ids)) != len(self.ids):
            raise ValueError(f"group {self.key}: ids must be unique and nonempty")
        if self.repeats < 1 or self.shards < 1 or self.shards > len(self.ids):
            raise ValueError(f"group {self.key}: repeats {self.repeats}, shards {self.shards} for {len(self.ids)} ids")

    @property
    def oracle(self) -> bool:
        return self.variant in ("gold", "empty")

    def describe(self) -> dict:
        """Plan entry without item names (ids by count and digest)."""
        return {"key": self.key, "benchmark": self.benchmark, "dataset": self.dataset, "items": len(self.ids),
                "ids_sha256": ids_sha256(self.ids), "repeats": self.repeats, "shards": self.shards,
                "variant": self.variant}


@dataclass
class Shard:
    group: Group
    index: int
    name: str
    root: Path
    env: dict[str, str] = field(default_factory=dict)
    config: Path | None = None
    proc: subprocess.Popen | None = None
    exits: list[int] = field(default_factory=list)
    ports: list[int] = field(default_factory=list)
    resumes: int = 0
    started: float | None = None
    seconds: float = 0.0
    log_offset: int = 0
    _log_stream: Any = None

    @property
    def out(self) -> Path:
        return self.root / "nel-out"

    @property
    def records(self) -> Path:
        return self.root / "records"

    @property
    def tag_log(self) -> Path:
        return self.root / "ledger-tag.jsonl"

    @property
    def log_path(self) -> Path:
        return self.root / "nel.log"

    @property
    def backend_config(self) -> Path:
        return self.root / "backend-config.json"

    def summary(self) -> dict:
        return {"name": self.name, "group": self.group.key, "index": self.index, "exits": list(self.exits),
                "resumes": self.resumes, "ports": list(self.ports), "seconds": round(self.seconds, 1)}


@dataclass(frozen=True)
class Settings:
    """Everything the shard runner needs from the Judge (paths and policy)."""

    tests: Path
    scratch: Path
    home_root: Path
    nel_python: str
    backend_mode: str
    base_env: Mapping[str, str]
    layers_dir: str | None
    mirror_dir: str | None
    mirror_work: Path
    relay: bool
    online_verify_env: Mapping[str, str] = field(default_factory=dict)
    network_grade: bool = True
    proc_root: Path = Path("/proc")
    proxy_ready_sec: float = PROXY_READY_SEC
    poll_sec: float = POLL_SEC
    max_resumes: int = MAX_RESUMES
    entry_script: Path | None = None
    configgen_script: Path | None = None
    configgen_timeout: float = 600.0

    @property
    def lib(self) -> Path:
        return self.tests / "d153nel"

    @property
    def assets(self) -> Path:
        return self.tests / "assets"

    @property
    def entry(self) -> Path:
        return self.entry_script or self.lib / "entry.py"

    @property
    def configgen(self) -> Path:
        return self.configgen_script or self.lib / "configgen.py"


def ids_sha256(ids: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_splits(assets: Path) -> dict[str, dict]:
    data = json.loads((assets / "splits.json").read_text(encoding="utf-8"))
    return dict(data["datasets"])


# ---------------------------------------------------------------- staging


def stage_dataset(group: Group, assets: Path, splits: Mapping[str, dict], root: Path) -> Path:
    """Extract the group's ids from its tar; returns ``HARBOR_DATASETS_DIR``."""
    split = splits[group.dataset]
    wanted = set(group.ids)
    unknown = sorted(wanted - set(split["ids"]))
    if unknown:
        raise ShardInfrastructure("workload", f"group {group.key}: {len(unknown)} ids outside split {group.dataset}")
    datasets = root / "harbor_datasets"
    dest = datasets / split["cache_dir"]
    if dest.exists():
        raise ShardInfrastructure("staging", f"group {group.key}: {dest} already exists")
    dest.mkdir(parents=True)
    whole = group.benchmark == "tb" and wanted == set(split["ids"])
    with tarfile.open(assets / split["tar"]) as archive:
        members = archive.getmembers()
        if not whole:
            members = [m for m in members if m.name.split("/", 1)[0] in wanted]
        archive.extractall(dest, members=members, filter="data")
    staged = {p.name for p in dest.iterdir() if p.is_dir() and (p / "instruction.md").is_file()}
    if staged != wanted:
        raise ShardInfrastructure("staging", f"group {group.key}: staged {len(staged)} task directories, "
                                             f"expected {len(wanted)}")
    return datasets


def _entry_matches(entry: Mapping, split: Mapping) -> bool:
    return entry.get("name") == split["registry_name"] and entry.get("version") == split["version"]


def registry_files(group: Group, assets: Path, splits: Mapping[str, dict], root: Path) -> tuple[Path, Path]:
    """``(HARBOR_REGISTRY, HARBOR_REGISTRY_OVERRIDE_DIR)`` for the group.

    A full split uses the vendored files. A subset gets copies in which the
    split's one entry lists exactly the group's ids (other entries and every
    other field unchanged)."""
    harbor = assets / "harbor"
    split = splits[group.dataset]
    registry, overrides = harbor / "registry.json", harbor / "overrides"
    if set(group.ids) == set(split["ids"]):
        return registry, overrides
    wanted = set(group.ids)
    found: list[set[str]] = []

    def filtered(entries: list) -> list:
        for entry in entries:
            if isinstance(entry, dict) and _entry_matches(entry, split):
                tasks = [t for t in entry.get("tasks", []) if t.get("name") in wanted]
                entry["tasks"] = tasks
                found.append({t["name"] for t in tasks})
        return entries

    out_registry = root / "registry.json"
    out_overrides = root / "overrides"
    out_overrides.mkdir(parents=True)
    out_registry.write_text(json.dumps(filtered(json.loads(registry.read_text(encoding="utf-8"))), indent=1) + "\n",
                            encoding="utf-8")
    for source in sorted(overrides.glob("*.json")):
        entries = filtered(json.loads(source.read_text(encoding="utf-8")))
        (out_overrides / source.name).write_text(json.dumps(entries, indent=1) + "\n", encoding="utf-8")
    # NeMo Evaluator applies overrides on top of the registry by (name, version):
    # the effective entry is the last one found, and it must list exactly the ids.
    if not found or found[-1] != wanted:
        raise ShardInfrastructure("staging", f"group {group.key}: no registry entry of {split['registry_name']}"
                                             f"@{split['version']} lists the group's ids")
    return out_registry, out_overrides


def overlay_dir(group: Group, assets: Path, splits: Mapping[str, dict], root: Path) -> Path:
    """``HARBOR_TASK_OVERLAY_DIR``: the vendored overlays, plus a no op
    ``solution/solve.sh`` for every id of an ``empty`` gate group."""
    vendored = assets / "harbor" / "overlays"
    if group.variant != "empty":
        return vendored
    split = splits[group.dataset]
    out = root / "overlays"
    shutil.copytree(vendored, out)
    key = f"{split['registry_name'].replace('/', '__')}@{split['version']}"
    for task in group.ids:
        solve = out / key / task / "solution" / "solve.sh"
        solve.parent.mkdir(parents=True, exist_ok=True)
        solve.write_text(EMPTY_SOLVE, encoding="utf-8")
        solve.chmod(0o755)
    return out


# ---------------------------------------------------------------- configs


def backend_config(group: Group, settings: Settings, records: Path) -> dict:
    """The ``D153_SANDBOX_CONFIG`` document (I1) of a shard of ``group``."""
    assets = settings.assets
    base = {"pins_path": str(assets / "images.json"), "records_dir": str(records), "mode": settings.backend_mode,
            "cpus": IMAGE_SHAPE["cpus"], "memory_mb": IMAGE_SHAPE["memory_mb"],
            "lifetime_sec": IMAGE_SHAPE["lifetime_sec"]}
    if group.benchmark == "tb":
        return {**base, "benchmark": "tb", "relay": False, "agent_network": "public",
                "verify_network_default": "public"}
    cfg = {**base, "benchmark": "swe", "relay": bool(settings.relay and not group.oracle),
           "agent_network": "none", "verify_network_default": "none", "layers_dir": settings.layers_dir}
    if settings.backend_mode == "gate-swe-online":
        cfg["online_verify_env"] = dict(settings.online_verify_env)
    else:
        cfg["mirror_dir"] = settings.mirror_dir
    if settings.network_grade:
        cfg["network_allowed_path"] = str(assets / "network-grade-allowed.json")
        cfg["network_grade_path"] = str(assets / "network-grade.json")
    return cfg


def shard_environment(settings: Settings, shard: Shard, datasets: Path, registry: Path, overrides: Path,
                      overlays: Path) -> dict[str, str]:
    """The complete environment of a shard process (DESIGN_v3 2.5)."""
    env = {key: settings.base_env[key] for key in SHARD_ENV_FROM_HARNESS if settings.base_env.get(key)}
    if "PATH" not in env:
        env["PATH"] = "/usr/bin:/bin"
    home = settings.home_root / shard.name
    env.update({
        "HOME": str(home),
        "HARBOR_DATASETS_DIR": str(datasets),
        "HARBOR_REGISTRY": str(registry),
        "HARBOR_REGISTRY_OVERRIDE_DIR": str(overrides),
        "HARBOR_TASK_OVERLAY_DIR": str(overlays),
        "NEL_SHARD_IDX": str(shard.index),
        "NEL_TOTAL_SHARDS": str(shard.group.shards),
        "D153_SANDBOX_CONFIG": str(shard.backend_config),
        "D153_LEDGER_LOG": str(shard.tag_log),
        "D153_RECORDS_DIR": str(shard.records),
        "HF_HUB_OFFLINE": "1",
        "D153_MIRROR_WORK": str(settings.mirror_work),
    })
    return env


def _yaml():
    import yaml

    return yaml


def generate_config(settings: Settings, shard: Shard, env: Mapping[str, str]) -> Path:
    """Run ``configgen.py`` (I7) for the shard, then derive the oracle solver
    for a gate group; checks the result against the plan."""
    group = shard.group
    path = shard.root / "nel-config.yaml"
    argv = [settings.nel_python, "-I", "-B", str(settings.configgen), "--benchmark", group.benchmark,
            "--dataset", group.dataset, "--repeats", str(group.repeats), "--shard", str(shard.index),
            "--output-dir", str(shard.out), "--out", str(path)]
    child_env = {k: env[k] for k in ("PATH", "HOME") if k in env}
    with open(shard.root / "configgen.log", "ab") as stream:
        try:
            proc = subprocess.run(argv, env=child_env, stdin=subprocess.DEVNULL, stdout=stream,
                                  stderr=subprocess.STDOUT, timeout=settings.configgen_timeout, check=False)
        except subprocess.TimeoutExpired:
            raise ShardInfrastructure("config", f"{shard.name}: configgen timed out") from None
    if proc.returncode != 0 or not path.is_file():
        raise ShardInfrastructure("config", f"{shard.name}: configgen exited {proc.returncode}")
    yaml = _yaml()
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    check_config(raw, shard)
    if group.oracle:
        raw = oracle_config(raw, group.variant, sha256_file(path))
        text = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True, default_flow_style=False, width=1 << 20)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    return path


def check_config(raw: Any, shard: Shard) -> None:
    """The generated config must be configgen's, for this shard, at the
    recipe's concurrency, with the d153 docker sandbox block."""
    group = shard.group
    problems = []
    if not isinstance(raw, dict):
        raise ShardInfrastructure("config", f"{shard.name}: the generated config is not a mapping")
    prov = raw.get("_d153") or {}
    if prov.get("generator") != "d153nel.configgen":
        problems.append("no configgen provenance")
    if prov.get("benchmark") != group.benchmark or prov.get("repeats") != group.repeats \
            or prov.get("shard") != shard.index:
        problems.append("provenance differs from the plan")
    benches = raw.get("benchmarks") or []
    bench = benches[0] if len(benches) == 1 and isinstance(benches[0], dict) else {}
    sandbox = bench.get("sandbox") or {}
    if bench.get("repeats") != group.repeats:
        problems.append("repeats")
    if bench.get("max_concurrent") != RECIPE_CONCURRENCY or sandbox.get("concurrency") != RECIPE_CONCURRENCY:
        problems.append("concurrency is not the recipe's 15")
    if sandbox.get("type") != "docker":
        problems.append("sandbox type")
    if Path(str((raw.get("output") or {}).get("dir", ""))).resolve() != shard.out.resolve():
        problems.append("output directory")
    if problems:
        raise ShardInfrastructure("config", f"{shard.name}: generated config refused: " + "; ".join(problems))


def oracle_config(raw: dict, variant: str, base_sha256: str) -> dict:
    """Gate variant: the recipe's agent solver becomes NeMo Evaluator's
    oracle solver with the recipe's timeout values; nothing else changes."""
    bench = raw["benchmarks"][0]
    solver = bench.get("solver") or {}
    oracle = {"type": "oracle"}
    for key in ORACLE_KEYS:
        if solver.get(key) is not None:
            oracle[key] = solver[key]
    out = dict(raw)
    out["benchmarks"] = [dict(bench, solver=oracle)]
    out["_d153_judge"] = {"format": 1, "derived_by": "tests/shards.py", "changed": ["benchmarks.0.solver"],
                          "solver": "oracle", "variant": variant, "base_sha256": base_sha256}
    return out


# ---------------------------------------------------------------- proxy port ownership


def _listen_inodes(port: int, proc_root: Path) -> set[str]:
    """Inodes of TCP sockets listening on ``port`` (any local address)."""
    inodes: set[str] = set()
    for name in ("tcp", "tcp6"):
        path = proc_root / "net" / name
        try:
            lines = path.read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 10 or parts[3] != "0A":
                continue
            try:
                local_port = int(parts[1].rsplit(":", 1)[1], 16)
            except (IndexError, ValueError):
                continue
            if local_port == port:
                inodes.add(parts[9])
    return inodes


def _socket_inodes(pid: int, proc_root: Path) -> set[str]:
    out: set[str] = set()
    fd_dir = proc_root / str(pid) / "fd"
    try:
        entries = os.listdir(fd_dir)
    except OSError:
        return out
    for entry in entries:
        try:
            target = os.readlink(fd_dir / entry)
        except OSError:
            continue
        match = re.fullmatch(r"socket:\[(\d+)\]", target)
        if match:
            out.add(match.group(1))
    return out


def _pgid(pid: int, proc_root: Path) -> int | None:
    try:
        fields = (proc_root / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[2])
    except (OSError, IndexError, ValueError):
        return None


def proc_port_owner(port: int, pid: int, proc_root: Path = Path("/proc")) -> tuple[bool, str]:
    """``(owned, detail)``: the TCP listener on ``port`` belongs to ``pid``
    (every listening inode is an open socket of ``pid``) and no process
    outside its process group holds one of those inodes."""
    listening = _listen_inodes(port, proc_root)
    if not listening:
        return False, f"no TCP listener on port {port}"
    own = _socket_inodes(pid, proc_root)
    if not listening <= own:
        return False, f"port {port} is held by sockets the shard does not own"
    group = _pgid(pid, proc_root)
    for entry in proc_root.iterdir():
        if not entry.name.isdigit() or int(entry.name) == pid:
            continue
        if listening & _socket_inodes(int(entry.name), proc_root):
            if group is None or _pgid(int(entry.name), proc_root) != group:
                return False, f"port {port} is also held by process {entry.name}"
    return True, f"port {port} owned by pid {pid}"


def lsof_port_owner(port: int, pid: int) -> tuple[bool, str]:
    """Development fallback where ``/proc`` is absent (the Judge always has
    ``/proc``): the listening PIDs that ``lsof`` reports."""
    try:
        proc = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"], capture_output=True,
                              text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"lsof failed: {type(error).__name__}"
    pids = {int(line[1:]) for line in proc.stdout.splitlines() if line.startswith("p") and line[1:].isdigit()}
    if not pids:
        return False, f"no TCP listener on port {port}"
    others = {p for p in pids if p != pid and os.getpgid(p) != pid} if pid in pids else pids
    if pid not in pids or others:
        return False, f"port {port} listeners {sorted(pids)} are not shard {pid}"
    return True, f"port {port} owned by pid {pid}"


def port_owner(port: int, pid: int, proc_root: Path) -> tuple[bool, str]:
    if proc_root.is_dir():
        return proc_port_owner(port, pid, proc_root)
    return lsof_port_owner(port, pid)


# ---------------------------------------------------------------- results


def results_dir(out: Path) -> Path | None:
    """NeMo Evaluator's benchmark directory below a shard output directory."""
    found = [p.parent for p in out.glob(f"*/{RESULTS_FILE}")]
    if len(found) > 1:
        raise ShardInfrastructure("records", f"{out}: {len(found)} result files")
    return found[0] if found else None


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    if not path.is_file():
        return rows
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except ValueError:
            raise ShardInfrastructure("records", f"{path.name}:{number} is not JSON") from None
        if not isinstance(value, dict):
            raise ShardInfrastructure("records", f"{path.name}:{number} is not an object")
        rows.append(value)
    return rows


def error_category(row: Mapping) -> str | None:
    details = row.get("scoring_details")
    return details.get("error_category") if isinstance(details, dict) else None


def shard_rows(shard: Shard) -> list[dict] | None:
    found = results_dir(shard.out)
    return None if found is None else read_jsonl(found / RESULTS_FILE)


def needs_resume(shard: Shard) -> str | None:
    """Why the shard must be rerun with ``--resume``, or None."""
    if not shard.exits or shard.exits[-1] != 0:
        return f"exit {shard.exits[-1] if shard.exits else None}"
    rows = shard_rows(shard)
    if rows is None:
        return "no results"
    infra = sum(1 for r in rows if error_category(r) == "infra_error")
    if infra:
        return f"{infra} infra_error records"
    return None


# ---------------------------------------------------------------- runner


class ShardRunner:
    """Prepare, start (staggered), supervise and resume the shards of a round."""

    def __init__(self, settings: Settings, groups: Sequence[Group], *, proxy_expected: bool,
                 owner_check: Callable[[int, int, Path], tuple[bool, str]] = port_owner,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        self.settings = settings
        self.groups = list(groups)
        self.proxy_expected = proxy_expected
        self.owner_check = owner_check
        self.clock = clock
        self.sleep = sleep
        self.shards: list[Shard] = []
        self.group_dirs: dict[str, dict[str, Path]] = {}
        self.events: list[dict] = []
        keys = [g.key for g in self.groups]
        if len(set(keys)) != len(keys):
            raise ValueError("group keys must be unique")

    # Preparation.

    def prepare(self) -> list[Shard]:
        settings = self.settings
        splits = load_splits(settings.assets)
        settings.mirror_work.mkdir(parents=True, exist_ok=True)
        for group in self.groups:
            root = settings.scratch / "groups" / group.key
            root.mkdir(parents=True)
            datasets = stage_dataset(group, settings.assets, splits, root)
            registry, overrides = registry_files(group, settings.assets, splits, root)
            overlays = overlay_dir(group, settings.assets, splits, root)
            self.group_dirs[group.key] = {"datasets": datasets, "registry": registry, "overrides": overrides,
                                          "overlays": overlays}
            for index in range(group.shards):
                name = f"{group.key}-{index}"
                shard = Shard(group=group, index=index, name=name, root=settings.scratch / "shards" / name)
                shard.root.mkdir(parents=True)
                shard.records.mkdir()
                shard.tag_log.touch(mode=0o600)
                (settings.home_root / name).mkdir(parents=True, exist_ok=True)
                cfg = backend_config(group, settings, shard.records)
                shard.backend_config.write_text(json.dumps(cfg, indent=1, sort_keys=True) + "\n", encoding="utf-8")
                shard.env = shard_environment(settings, shard, datasets, registry, overrides, overlays)
                shard.config = generate_config(settings, shard, shard.env)
                self.shards.append(shard)
        return self.shards

    # Processes.

    def _argv(self, shard: Shard, resume: bool) -> list[str]:
        argv = [self.settings.nel_python, "-I", "-B", str(self.settings.entry), "eval", "run", str(shard.config)]
        return argv + (["--resume"] if resume else [])

    def _start(self, shard: Shard, resume: bool) -> None:
        if resume:
            checkpoint = shard.out / CHECKPOINT_FILE
            if checkpoint.exists():
                checkpoint.unlink()
        shard._log_stream = open(shard.log_path, "ab")
        shard.log_offset = shard.log_path.stat().st_size
        shard.started = self.clock()
        shard.proc = subprocess.Popen(self._argv(shard, resume), env=dict(shard.env), cwd=str(shard.root),
                                      stdin=subprocess.DEVNULL, stdout=shard._log_stream, stderr=subprocess.STDOUT,
                                      start_new_session=True)
        self.events.append({"event": "start", "shard": shard.name, "resume": resume, "pid": shard.proc.pid})
        log.info("shard %s started (pid %d, resume %s)", shard.name, shard.proc.pid, resume)

    def _proxy_port(self, shard: Shard) -> int | None:
        """The port of the shard's ready line; None when the shard exited
        first (the resume rule then reruns it like any failed shard)."""
        deadline = self.clock() + self.settings.proxy_ready_sec
        offset = shard.log_offset
        while True:
            try:
                with open(shard.log_path, "rb") as stream:
                    stream.seek(offset)
                    text = stream.read().decode("utf-8", "replace")
            except OSError:
                text = ""
            match = PROXY_READY_RE.search(text)
            if match:
                if match.group(1) != match.group(2):
                    raise ShardInfrastructure("proxy", f"{shard.name}: proxy URL and port disagree")
                return int(match.group(2))
            if shard.proc is not None and shard.proc.poll() is not None:
                self.events.append({"event": "exited_before_proxy", "shard": shard.name,
                                    "code": shard.proc.returncode})
                return None
            if self.clock() >= deadline:
                raise ShardInfrastructure("proxy", f"{shard.name}: no adapter proxy within "
                                                   f"{self.settings.proxy_ready_sec:g} s")
            self.sleep(self.settings.poll_sec)

    def _check_owner(self, shard: Shard, port: int, taken: Mapping[int, str]) -> bool:
        """True when the shard owns ``port``; False when it already exited
        (a dead shard sends no traffic; the resume rule handles it)."""
        if port in taken:
            raise ShardInfrastructure("proxy_port", f"{shard.name}: proxy port {port} is already owned by "
                                                    f"{taken[port]}; refusing the round")
        deadline = self.clock() + OWNER_RETRY_SEC
        while True:
            owned, detail = self.owner_check(port, shard.proc.pid, self.settings.proc_root)
            if owned:
                self.events.append({"event": "proxy", "shard": shard.name, "port": port, "detail": detail})
                return True
            if shard.proc.poll() is not None:
                self.events.append({"event": "proxy_exited", "shard": shard.name, "port": port,
                                    "code": shard.proc.returncode})
                return False
            if self.clock() >= deadline:
                raise ShardInfrastructure("proxy_port", f"{shard.name}: {detail}; refusing the round")
            self.sleep(min(0.2, self.settings.poll_sec))

    def _live_ports(self, exclude: Shard) -> dict[int, str]:
        """Proxy ports of the other shards that are still running."""
        return {s.ports[-1]: s.name for s in self.shards
                if s is not exclude and s.ports and s.proc is not None and s.proc.poll() is None}

    def start_staggered(self, shards: Sequence[Shard], resume: bool) -> None:
        """Start one shard at a time; with a proxy, the next starts only
        after this one owns its port and no other live shard reported the
        same port (review R4)."""
        for shard in shards:
            self._start(shard, resume)
            if not self.proxy_expected:
                continue
            port = self._proxy_port(shard)
            if port is not None and self._check_owner(shard, port, self._live_ports(shard)):
                shard.ports.append(port)

    def wait(self, shards: Sequence[Shard]) -> None:
        pending = list(shards)
        while pending:
            for shard in list(pending):
                code = shard.proc.poll()
                if code is None:
                    continue
                shard.exits.append(code)
                shard.seconds += self.clock() - (shard.started or self.clock())
                if shard._log_stream is not None:
                    shard._log_stream.close()
                    shard._log_stream = None
                self.events.append({"event": "exit", "shard": shard.name, "code": code})
                log.info("shard %s exited %d", shard.name, code)
                pending.remove(shard)
            if pending:
                self.sleep(self.settings.poll_sec)

    def run(self) -> dict:
        """Run every shard, then apply the resume rule; returns the summary."""
        if not self.shards:
            self.prepare()
        self.start_staggered(self.shards, resume=False)
        self.wait(self.shards)
        for attempt in range(1, self.settings.max_resumes + 1):
            failing = [(s, why) for s in self.shards if (why := needs_resume(s))]
            if not failing:
                break
            for shard, why in failing:
                shard.resumes += 1
                self.events.append({"event": "resume", "shard": shard.name, "attempt": attempt, "why": why})
                log.warning("shard %s resumes (%s)", shard.name, why)
            self.start_staggered([s for s, _ in failing], resume=True)
            self.wait([s for s, _ in failing])
        still = [(s.name, why) for s in self.shards if (why := needs_resume(s))]
        if still:
            raise ShardInfrastructure("resume_exhausted", "shards still failing after "
                                      f"{self.settings.max_resumes} resumes: {still}")
        if not self.proxy_expected:
            proxied = [s.name for s in self.shards if PROXY_READY_RE.search(
                s.log_path.read_text(encoding="utf-8", errors="replace"))]
            if proxied:
                raise ShardInfrastructure("network_guard", f"an adapter proxy started in a round without a model: "
                                                           f"{proxied}")
        return self.summary()

    def summary(self) -> dict:
        return {"shards": [s.summary() for s in self.shards], "resumes": sum(s.resumes for s in self.shards),
                "groups": [g.describe() for g in self.groups]}

    def stop(self, grace: float = STOP_GRACE_SEC) -> list[str]:
        """SIGTERM every live shard process group (the backend's signal
        handler destroys its sandboxes), then SIGKILL after ``grace``."""
        problems = []
        live = [s for s in self.shards if s.proc is not None and s.proc.poll() is None]
        for shard in live:
            try:
                os.killpg(shard.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + grace
        for shard in live:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                shard.proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(shard.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    shard.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    problems.append(f"{shard.name} did not exit")
        for shard in self.shards:
            if shard._log_stream is not None:
                shard._log_stream.close()
                shard._log_stream = None
        return problems

    # Results.

    def results(self, group: Group) -> list[tuple[Shard, dict]]:
        out = []
        for shard in self.shards:
            if shard.group.key != group.key:
                continue
            rows = shard_rows(shard)
            if rows is None:
                raise ShardInfrastructure("records", f"{shard.name}: no results")
            out.extend((shard, row) for row in rows)
        return out

    def output_dirs(self, benchmark: str) -> list[Path]:
        dirs = []
        for shard in self.shards:
            if shard.group.benchmark == benchmark:
                found = results_dir(shard.out)
                if found is not None:
                    dirs.append(found)
        return dirs

    def tag_logs(self) -> dict[str, list[Path]]:
        out: dict[str, list[Path]] = {}
        for shard in self.shards:
            if not shard.group.oracle:
                out.setdefault(shard.group.benchmark, []).append(shard.tag_log)
        return out

    def record_files(self, name: str) -> list[Path]:
        return [shard.records / name for shard in self.shards if (shard.records / name).is_file()]

    def backend_summaries(self) -> list[dict]:
        out = []
        for shard in self.shards:
            for path in sorted(shard.records.glob("backend-*.json")):
                try:
                    out.append(json.loads(path.read_text(encoding="utf-8")))
                except ValueError:
                    raise ShardInfrastructure("records", f"{shard.name}: unreadable backend summary") from None
        return out
