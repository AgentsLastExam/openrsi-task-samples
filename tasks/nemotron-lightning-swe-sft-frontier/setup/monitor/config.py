"""Monitor settings: an optional TOML file (``config.example.toml``), command
line overrides, and defaults derived from the operator's own records.

Derived defaults (nothing here is a site value of the repository):

* the harness run directory gives the run (``run.py``): the log leaf, the
  agent home, the lease, the Judge's run record and, on the run's node, the
  node scratch;
* the egress gateway's configuration gives its log directory
  (``<state_dir>/logs``), the agent route transcript directory
  (``[agent.transcript] dir`` when enabled) and each teacher route's
  ``budget_tokens`` and ``budget_usd``; the key files it names are never
  opened;
* the image gate's configuration gives its pull log (``[gate] log``).

The tunnel source has no derived default (the services supervisor is an
operator deployment, not a configuration of this repository): ``[tunnels]``
names its log, its health log and its tunnel state file.

Source patterns are globs; ``@node/`` patterns are relative to the run's
node scratch (see ``sources.py``). ``[sources]`` replaces a source's
patterns with ``NAME = [...]`` or adds to them with ``NAME_extra = [...]``.
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .common import Redactor
from .run import Run

FORMAT = "d153-monitor/1"
SOURCE_KEYS = ("transcript_gateway", "transcript_sessions", "transcript_stream", "node", "sandbox", "gateway",
               "image_gate", "tunnels", "dev", "ledger")
TUNNEL_FILES = ("log", "health", "state")  # keys of [tunnels]: supervisor log, health log, tunnel state (JSON)
NODE_SAMPLES = "node-samples.jsonl"
WORK_TMP = "work"  # Work's /tmp on node scratch (cluster/bluevela/runtime.py work_tmp)
DEV_ROOT = "work/d153-dev"  # Work's /tmp/d153-dev (environment/tools/dev.py DEFAULT_ROOT) on node scratch
JUDGE_ROUND = "judge/round-*/d153"  # a Judge round's /tmp/d153 (tests/judge.py Paths.scratch) on node scratch
NODE_PATTERNS = {
    "sandbox": [f"@node/{DEV_ROOT}/*/records/sandboxes.jsonl", f"@node/{DEV_ROOT}/*/records/faults.jsonl",
                f"@node/{JUDGE_ROUND}/shards/*/records/sandboxes.jsonl",
                f"@node/{JUDGE_ROUND}/shards/*/records/faults.jsonl"],
    "dev": [f"@node/{DEV_ROOT}/*"],
    "ledger": [f"@node/{JUDGE_ROUND}/serve/ledger", f"@node/{JUDGE_ROUND}/shards/*/ledger-tag.jsonl"],
}


class ConfigError(ValueError):
    pass


@dataclass
class Gateway:
    """What the monitor takes from the egress gateway's configuration."""

    logs_dir: Path | None = None
    transcript_dir: Path | None = None
    budgets: dict = field(default_factory=dict)


def _resolve(base: Path, value: Any) -> Path | None:
    if not value or not isinstance(value, str) or value.startswith("<"):
        return None
    path = Path(value).expanduser()
    return path if path.is_absolute() else (base / path)


def read_toml(path: Path | str) -> dict:
    try:
        with open(path, "rb") as stream:
            return tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"{path}: {type(error).__name__}: {error}") from None


def gateway_settings(path: Path | str | None) -> Gateway:
    """Log and transcript directories and teacher budgets of a gateway config (key files are not read)."""
    if not path:
        return Gateway()
    path = Path(path)
    data = read_toml(path)
    base = path.resolve().parent
    out = Gateway()
    state = _resolve(base, data.get("state_dir"))
    if state is not None:
        out.logs_dir = state / "logs"
    transcript = ((data.get("agent") or {}).get("transcript") or {})
    if transcript.get("enabled"):
        out.transcript_dir = _resolve(base, transcript.get("dir"))
    for name, teacher in (data.get("teachers") or {}).items():
        if not isinstance(teacher, dict):
            continue
        entry = {}
        if isinstance(teacher.get("budget_tokens"), int) and teacher["budget_tokens"] > 0:
            entry["tokens"] = teacher["budget_tokens"]
        if isinstance(teacher.get("budget_usd"), (int, float)) and teacher["budget_usd"] > 0:
            entry["usd"] = float(teacher["budget_usd"])
        if entry:
            out.budgets[str(name)] = entry
    return out


def image_gate_log(path: Path | str | None) -> Path | None:
    if not path:
        return None
    path = Path(path)
    data = read_toml(path)
    return _resolve(path.resolve().parent, (data.get("gate") or {}).get("log"))


def parse_offset(value: Any) -> float:
    """Seconds east of UTC from ``+09:00``, ``-05:30``, ``9`` or ``0``."""
    if value in (None, ""):
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) * 3600
    text = str(value).strip()
    sign = -1 if text.startswith("-") else 1
    text = text.lstrip("+-")
    hours, _, minutes = text.partition(":")
    try:
        return sign * (int(hours) * 3600 + int(minutes or 0) * 60)
    except ValueError:
        raise ConfigError(f"utc offset {value!r} is not like +09:00") from None


@dataclass
class Settings:
    run: Run | None
    out: Path | None
    patterns: dict[str, list[str]]
    alerts: dict
    budgets: dict
    usd_groups: list
    period: float
    utc_offset: float
    sampler: dict
    redactor: Redactor
    node_tmp: Path | None
    mirror_dir: Path | None
    notes: list[str] = field(default_factory=list)
    untrusted: list[Path] = field(default_factory=list)  # directories Work writes (sources.Context)

    def describe(self) -> dict:
        return {"run": self.run.describe() if self.run else None, "patterns": self.patterns,
                "node_tmp": str(self.node_tmp) if self.node_tmp else None,
                "mirror_dir": str(self.mirror_dir) if self.mirror_dir else None, "period_sec": self.period,
                "utc_offset_sec": self.utc_offset, "budgets": self.budgets, "usd_groups": self.usd_groups,
                "alerts": self.alerts, "notes": self.notes, "untrusted": [str(p) for p in self.untrusted]}


def load(config: Path | str | None = None, *, run_dir: str | None = None, run_record: str | None = None,
         logs_leaf: str | None = None, node_tmp: str | None = None, mirror: str | None = None,
         out: str | None = None, gateway_config: str | None = None, image_gate_config: str | None = None,
         period_minutes: float | None = None, utc_offset: str | None = None,
         sources: list[str] | None = None, only_sources: bool = False) -> Settings:
    """Settings from a config file and overrides (command line values win).

    ``sources`` entries are ``NAME=PATTERN`` and add to the source's
    patterns; with ``only_sources`` they replace every derived pattern.
    """
    data = read_toml(config) if config else {}
    base = Path(config).resolve().parent if config else Path.cwd()
    notes: list[str] = []
    section = lambda name: data.get(name) if isinstance(data.get(name), dict) else {}  # noqa: E731
    run_cfg, gw_cfg, src_cfg = section("run"), section("gateway"), section("sources")
    digest_cfg, sampler_cfg, alerts_cfg = section("digest"), section("sampler"), section("alerts")
    redact_cfg, gate_cfg, tunnels_cfg = section("redact"), section("image_gate"), section("tunnels")

    def pick(cli, value):
        return Path(cli) if cli else _resolve(base, value)

    out_dir = pick(out, data.get("out"))
    run = None
    run_path = pick(run_dir, run_cfg.get("run_dir"))
    if run_path is not None:
        if not run_path.is_dir():
            raise ConfigError(f"run directory {run_path} does not exist")
        run = Run(run_path, run_record=pick(run_record, run_cfg.get("run_record")),
                  logs_leaf=pick(logs_leaf, run_cfg.get("logs_leaf")),
                  node_tmp=pick(node_tmp, run_cfg.get("node_tmp")))
        if run.run_record_dir is None:
            notes.append("no run record directory: no judge_binds entry at /run/d153-judge and none given")
    scratch = pick(node_tmp, run_cfg.get("node_tmp"))
    if scratch is None and run is not None:
        scratch = run.find_node_tmp()
        if scratch is not None:
            notes.append(f"node scratch found under the profile's temp root: {scratch}")
    mirror_dir = pick(mirror, run_cfg.get("mirror"))
    if mirror_dir is None and out_dir is not None:
        mirror_dir = out_dir / "mirror"

    gw = gateway_settings(pick(gateway_config, gw_cfg.get("config")))
    if gw_cfg.get("logs_dir"):
        gw.logs_dir = _resolve(base, gw_cfg["logs_dir"])
    if gw_cfg.get("transcript_dir"):
        gw.transcript_dir = _resolve(base, gw_cfg["transcript_dir"])
    gate_log = image_gate_log(pick(image_gate_config, gate_cfg.get("config")))
    if gate_cfg.get("log"):
        gate_log = _resolve(base, gate_cfg["log"])

    patterns: dict[str, list[str]] = {key: [] for key in SOURCE_KEYS}
    if not only_sources:
        if gw.transcript_dir is not None:
            patterns["transcript_gateway"] = [str(gw.transcript_dir)]
        if run is not None:
            projects = run.agent_home / ".claude" / "projects"
            patterns["transcript_sessions"] = [str(projects / "*" / "*.jsonl"),
                                               str(projects / "*" / "*" / "subagents" / "*.jsonl")]
            if run.logs_leaf is not None:
                patterns["transcript_stream"] = [str(run.logs_leaf / "agent_output.txt")]
        if out_dir is not None:
            patterns["node"] = [str(out_dir / NODE_SAMPLES)]
        if gw.logs_dir is not None:
            patterns["gateway"] = [str(gw.logs_dir / "*.jsonl")]
        if gate_log is not None:
            patterns["image_gate"] = [str(gate_log)]
        patterns["tunnels"] = [str(p) for p in (_resolve(base, tunnels_cfg.get(k)) for k in TUNNEL_FILES)
                               if p is not None]
        # No derived default stands behind these: a wrong path would leave the tunnels unwatched in silence.
        notes.extend(f"tunnel file {p} does not exist (yet)" for p in patterns["tunnels"] if not Path(p).exists())
        for key, values in NODE_PATTERNS.items():
            patterns[key] = list(values)
    for key in SOURCE_KEYS:
        if isinstance(src_cfg.get(key), list):
            patterns[key] = [_pattern(base, v) for v in src_cfg[key]]
        if isinstance(src_cfg.get(key + "_extra"), list):
            patterns[key] += [_pattern(base, v) for v in src_cfg[key + "_extra"]]
    for item in sources or []:
        name, sep, value = item.partition("=")
        if not sep or name not in SOURCE_KEYS or not value:
            raise ConfigError(f"--source takes NAME=PATTERN with NAME one of {', '.join(SOURCE_KEYS)}")
        patterns[name].append(value if value.startswith("@node/") else str(Path(value).expanduser()))

    usd_groups = []
    for group in alerts_cfg.get("usd_groups") or []:
        if not isinstance(group, dict) or not group.get("name") or not group.get("teachers"):
            raise ConfigError("alerts.usd_groups entries need name, teachers and limit_usd")
        usd_groups.append({"name": str(group["name"]), "teachers": [str(t) for t in group["teachers"]],
                           "limit_usd": float(group.get("limit_usd") or 0)})
    budgets = dict(gw.budgets)
    for name, value in (alerts_cfg.get("budgets") or {}).items():
        if isinstance(value, dict):
            budgets[str(name)] = {k: value[k] for k in ("tokens", "usd") if value.get(k)}
    thresholds = {k: v for k, v in alerts_cfg.items() if k not in ("usd_groups", "budgets")}

    period = float(period_minutes if period_minutes is not None else digest_cfg.get("period_minutes", 60)) * 60
    if period <= 0:
        raise ConfigError("the digest period must be positive")
    offset = parse_offset(utc_offset if utc_offset is not None else digest_cfg.get("utc_offset"))
    redact_files = [p for p in (_resolve(base, v) for v in redact_cfg.get("files") or []) if p is not None]
    sampler = {"interval_sec": float(sampler_cfg.get("interval_sec", 60)),
               "disks": [str(d) for d in sampler_cfg.get("disks") or []],
               "nvidia_smi": sampler_cfg.get("nvidia_smi", "nvidia-smi")}
    if scratch is not None and str(scratch) not in sampler["disks"]:
        sampler["disks"].append(str(scratch))
    # Work writes its /tmp (node scratch work/) and the agent's home: files
    # there are read only as regular files inside those directories.
    untrusted = [p for p in (scratch / WORK_TMP if scratch is not None else None,
                             run.agent_home if run is not None else None) if p is not None]
    return Settings(run=run, out=out_dir, patterns=patterns, alerts=thresholds, budgets=budgets,
                    usd_groups=usd_groups, period=period, utc_offset=offset, sampler=sampler,
                    redactor=Redactor.from_files(redact_files), node_tmp=scratch, mirror_dir=mirror_dir,
                    notes=notes, untrusted=untrusted)


def _pattern(base: Path, value: Any) -> str:
    text = str(value)
    if text.startswith("@node/") or Path(text).expanduser().is_absolute():
        return str(Path(text).expanduser()) if not text.startswith("@node/") else text
    return str(base / text)
