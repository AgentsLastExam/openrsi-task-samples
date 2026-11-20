"""Readers of every operator record the monitor merges, as timeline events.

An event is ``{"t", "source", "kind", "summary", "data"}`` with ``t`` in
epoch seconds (``t_inferred`` in ``data`` when the record carries no time
and the file time or the read time stands in). Each source keeps one cursor
per file, so the same object serves the after the fact report (one full
read) and the live monitor (a read per poll).

Sources and the files they read (patterns are site values from the monitor
configuration; ``config.py`` derives the defaults from the harness and task
layouts):

=================  ===========================================================
transcript         the egress gateway's operator transcript of the agent
                   route (``wire.py``), Claude Code's session files under the
                   agent home, the harness Agent output (stream-json)
subscription       the Claude subscription's use (windows, statuses, resets)
                   and the agent route's 429 answers, from the headers the
                   gateway transcript keeps (``wire.py``)
tunnel             the operator services supervisor's log (``TUNNEL DOWN``,
                   ``TUNNEL URL CHANGED``, ``FATAL``, its start and stop), its
                   health log and its tunnel state file with history
node               samples written by ``monitor sample`` or ``monitor live``
sandbox            ``sandboxes.jsonl`` and ``faults.jsonl`` of the d153
                   sandbox backend (Work dev runs and Judge shards on node
                   scratch)
gateway, hf,       the egress gateway's ``logs/*.jsonl`` (refusals and errors
pypi, arxiv,       of the access log, agent route completions, provider tool
teacher            strips, events, Hub discovery and downloads with screening
                   statistics, PyPI, arXiv, teacher calls with charged tokens
                   and USD)
image_gate         the image gate's pull log
dev                Work dev runs: ``dev-run.json``, ``summary.json`` and the
                   ledger tag log (one line per model call)
ledger             engine token ledgers (``identity.jsonl``,
                   ``engine-*.jsonl``) and ledger tag logs
judge, run         harness submissions with the Judge's feedback lines, the
                   Judge's step lines while a round runs, the Judge's operator
                   run record, the lease, start and end
=================  ===========================================================

Node scratch: a pattern that starts with ``@node/`` is relative to the run's
node scratch (``RSI_HARNESS_NODE_TMP``: Work's ``/tmp`` is ``work/``, a
Judge round's ``/tmp`` is ``judge/round-<digest>/``) and to the live
monitor's mirror of it. The harness deletes a Judge round's scratch after
the round and all node scratch at the end of the run, so the live monitor
copies every node file it consumes into ``<out>/mirror`` (same relative
paths), and a later report reads the mirror where the original is gone.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import transcript as tx
from .common import Cursor, clip, human_bytes, iso, match_paths, one_line, parse_time, read_regular
from .run import RAW_RUN_KINDS, ROUND_RE, UNOFFICIAL_LABEL, Run, lease_summary

NODE = "@node/"
KV_RE = re.compile(r"(\w+)=(\S+)")
# Row screen reasons of the gateway (build_assets.screen_row, policy.preview_reasons)
# that are red line hits: leakage screens and excluded generators.
# generator_undeclared and parse or encoding failures are not.
RED_LINE_REASONS = re.compile(r"^(repo_attribution|canary|instance_id|repo_url|repo_identifier|diff_path|"
                              r"terminal_bench_statement|generator_(?!undeclared$)\w+|repo:.*|denied_repo)$")
JUDGE_STEP_RE = re.compile(r"^d153 judge mode=(\S+) run_kind=(\S+) segment=(\S+) step=([a-z_]+) status=ok"
                           r"(?: " + re.escape(UNOFFICIAL_LABEL) + r")?$")
# Lines of the operator services supervisor (a time in brackets first) and of
# its health log; the state file's history keys name the same tunnels.
STAMP_RE = re.compile(r"^\[([^\]]+)\]\s*")
TUNNEL_DOWN_RE = re.compile(r"\bTUNNEL DOWN: (\S+) \(was ([^)\s]*)\)")
TUNNEL_CHANGED_RE = re.compile(r"\bTUNNEL URL CHANGED: (\S+) now (\S+)")
FATAL_RE = re.compile(r"\bFATAL\b")
# The supervisor's own start and its stop (a signal: scancel or the services
# job's time limit), which takes the gateway, the image gate and both tunnels.
SUPERVISOR_RE = re.compile(r"^(?:supervisor (start)\b(.*)|(shutdown requested)\b|supervisor (end)\b)")
HEALTH_RE = re.compile(r"\b(\w+_(?:local|tunnel))=(\d{3})\b")
TUNNEL_FIELDS = (("gateway_url", "gateway"), ("image_gate_url", "imagegate"))
# Access log lines of routes that another gateway log records in full are
# left out unless they are refusals or errors.
LOGGED_ROUTES = ("agent", "hf", "pypi", "arxiv", "teacher")


def _label(value) -> str:
    return " ".join(str(v) for v in value) if isinstance(value, (list, tuple)) else str(value)


def ev(t, source: str, kind: str, summary: str, /, **data) -> dict:
    return {"t": t, "source": source, "kind": kind, "summary": summary, "data": data}


@dataclass
class Context:
    """What every source shares: the transcript state, the clock, node
    scratch mirroring and the directories Work can write.

    ``untrusted`` names the directories whose files Work writes (its
    ``/tmp`` on node scratch, the agent's home; ``config.py``). A file there
    is read only when it is a regular file reached without any symbolic
    link out of that directory, so Work cannot make the monitor (which runs
    with the operator's rights) read or mirror an operator file.
    """

    live: bool = False
    clock: Callable[[], float] = None  # type: ignore[assignment]
    node_tmp: Path | None = None
    mirror_dir: Path | None = None
    state: tx.TranscriptState = field(default_factory=tx.TranscriptState)
    untrusted: tuple = ()
    utc_offset: float = 0.0  # the digest clock, for times that events print (subscription resets)

    def now(self) -> float:
        return (self.clock or time.time)()

    def untrusted_root(self, path: Path) -> Path | None:
        """The Work writable directory that ``path`` lies in (by its own name, links not resolved)."""
        absolute = Path(os.path.abspath(path))
        for root in self.untrusted:
            base = Path(os.path.abspath(root))
            if absolute == base or base in absolute.parents:
                return base
        return None

    def allowed(self, path: Path, base: Path | None = None) -> bool:
        """Whether a matched path may be read: inside ``base`` (a node scratch
        root or the mirror) after resolving links, and, in a Work writable
        directory, inside that directory after resolving and not itself a link."""
        roots = [r for r in (base, self.untrusted_root(path)) if r is not None]
        try:
            real = Path(os.path.realpath(path))
            for root in roots:
                top = Path(os.path.realpath(root))
                if real != top and top not in real.parents:
                    return False
            if self.untrusted_root(path) is not None and os.path.islink(path):
                return False
        except (OSError, ValueError):
            return False
        return True

    def nofollow(self, path: Path) -> bool:
        return self.untrusted_root(path) is not None

    def _mirror_target(self, path: Path) -> Path | None:
        if not self.live or self.mirror_dir is None or self.node_tmp is None:
            return None
        try:
            relative = Path(path).resolve().relative_to(Path(self.node_tmp).resolve())
        except (ValueError, OSError):
            return None
        return Path(self.mirror_dir) / relative

    def mirror_for(self, path: Path):
        """A callback that copies consumed bytes of a node scratch file to the mirror (live only)."""
        target = self._mirror_target(path)
        if target is None:
            return None

        def write(_path: Path, chunk: bytes, start: int) -> None:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "wb" if start == 0 else "ab") as stream:
                    stream.write(chunk)
            except OSError:
                pass  # the mirror is best effort; the event still goes out
        return write

    def mirror_copy(self, path: Path, data: bytes) -> None:
        """A whole file snapshot of node scratch into the mirror (live only)."""
        target = self._mirror_target(path)
        if target is None:
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError:
            pass


class Source:
    """Line oriented JSON files matched by glob patterns."""

    name = "base"
    kind = "file"

    def __init__(self, patterns, ctx: Context) -> None:
        self.patterns = [str(p) for p in patterns if p]
        self.ctx = ctx
        self.cursors: dict[str, Cursor] = {}
        self.records = 0

    def targets(self, kind: str | None = None) -> list[tuple[str, Path]]:
        """(key, path) of every match. Node scratch matches are keyed by their
        relative path and found under the node scratch or, where the original
        is gone, under the mirror."""
        kind = kind or self.kind
        out: dict[str, Path] = {}
        plain = [p for p in self.patterns if not p.startswith(NODE)]
        for path in match_paths(plain, kind):
            if self.ctx.allowed(path):
                out[str(path)] = path
        node = [p[len(NODE):] for p in self.patterns if p.startswith(NODE)]
        if node:
            for base in (self.ctx.mirror_dir, self.ctx.node_tmp):  # the original wins over the mirror
                if base is None:
                    continue
                base = Path(base)
                for path in match_paths([str(base / q) for q in node], kind):
                    if not self.ctx.allowed(path, base):
                        continue
                    try:
                        out[NODE + path.relative_to(base).as_posix()] = path
                    except ValueError:
                        continue
        return sorted(out.items())

    def cursor(self, key: str, path: Path) -> tuple[Cursor, bool]:
        cursor = self.cursors.get(key)
        if cursor is None:
            cursor = self.cursors[key] = Cursor(path, on_bytes=self.ctx.mirror_for(path),
                                                nofollow=self.ctx.nofollow(path))
            return cursor, True
        return cursor, False

    def fallback_time(self, path: Path, first: bool) -> float:
        if self.ctx.live and not first:
            return self.ctx.now()
        try:
            return os.stat(path).st_mtime
        except OSError:
            return self.ctx.now()

    def poll(self) -> list[dict]:
        out = []
        for key, path in self.targets():
            cursor, first = self.cursor(key, path)
            out.extend(self.read(cursor, cursor.path, self.fallback_time(cursor.path, first)))
        return out

    def read(self, cursor: Cursor, path: Path, fallback: float) -> list[dict]:
        out = []
        for record in cursor.read_all():
            self.records += 1
            out.extend(self.parse(record, path, fallback))
        return out

    def parse(self, record: dict, path: Path, fallback: float) -> list[dict]:
        return []

    def describe(self) -> dict:
        return {"patterns": self.patterns, "files": len(self.cursors), "records": self.records,
                "invalid": sum(c.invalid for c in self.cursors.values())}


def _stamp(event: dict, fallback: float) -> dict:
    if event.get("t") is None:
        event["t"] = fallback
        event["data"]["t_inferred"] = True
    return event


class SessionTranscript(Source):
    name = "transcript"

    def parse(self, record, path, fallback):
        return [_stamp(e, fallback) for e in tx.session_entry_events(record, self.ctx.state)]


class StreamTranscript(Source):
    """The harness Agent output: stream-json lines (no times)."""

    name = "transcript"

    def read(self, cursor, path, fallback):
        out = []
        for raw in cursor.read_raw():
            self.records += 1
            line = raw.decode("utf-8", errors="replace")
            out.extend(_stamp(e, fallback) for e in tx.stream_line_events(line, self.ctx.state, None))
        return out


class GatewayTranscript(Source):
    """The gateway's operator transcript of the agent route (directories; see
    ``wire.py``): transcript events, and subscription events from the
    answers' headers."""

    name = "transcript"
    kind = "dir"

    def __init__(self, patterns, ctx: Context) -> None:
        super().__init__(patterns, ctx)
        from . import wire
        self.wire = wire
        self.readers: dict[str, object] = {}
        self.assembler = wire.TranscriptAssembler(ctx.state, offset=ctx.utc_offset)

    def poll(self) -> list[dict]:
        out = []
        for key, directory in self.targets():
            reader = self.readers.get(key)
            if reader is None:
                reader = self.readers[key] = self.wire.SegmentReader(directory)
            for record in reader.read():
                self.records += 1
                out.extend(_stamp(e, self.ctx.now()) for e in self.assembler.feed(record))
        out.extend(self.assembler.flush_stale(self.ctx.now() if self.ctx.live else None))
        return out

    def describe(self) -> dict:
        return {"patterns": self.patterns, "files": len(self.readers), "records": self.records,
                "invalid": sum(r.invalid for r in self.readers.values()), "exchanges": self.assembler.exchanges,
                "websocket_exchanges": self.assembler.ws, "subscription_answers": self.assembler.usage_answers,
                "agent_429": self.assembler.refusals}


class NodeSamples(Source):
    name = "node"

    def parse(self, record, path, fallback):
        t = parse_time(record.get("t")) or fallback
        gpus = record.get("gpus") or []
        util = [g.get("util") for g in gpus]
        known = [u for u in util if isinstance(u, (int, float))]
        mem = record.get("mem") or {}
        disk = {d.get("path"): d.get("free_pct") for d in record.get("disk") or [] if isinstance(d, dict)}
        cpu = record.get("cpu") or {}
        data = {"gpu_util": util, "gpu_mem_mb": [g.get("mem_used_mb") for g in gpus],
                "gpu_procs": [g.get("procs") for g in gpus], "gpu_error": record.get("gpu_error"),
                "cpu_util": cpu.get("util"), "load1": cpu.get("load1"), "mem_used_pct": mem.get("used_pct"),
                "mem_available_mb": mem.get("available_mb"), "mem_total_mb": mem.get("total_mb"), "disk_free_pct": disk,
                "run": record.get("run")}
        mean = round(sum(known) / len(known), 1) if known else None
        gpu = (f"gpu {mean}% x{len(gpus)}" if mean is not None else f"gpu n/a x{len(gpus)}") if gpus else "gpu none"
        summary = gpu + f", cpu {cpu.get('util')}%, mem {mem.get('used_pct')}%"
        return [ev(t, "node", "sample", summary, gpu_mean=mean, **data)]


class SandboxJournal(Source):
    """The d153 sandbox backend's records (Work dev runs and Judge shards)."""

    name = "sandbox"

    @staticmethod
    def scope(path: Path, record: dict | None = None) -> str:
        """``work`` for Work's dev runs (backend mode ``dev``), ``judge`` for Judge shards."""
        mode = (record or {}).get("mode") or ((record or {}).get("config") or {}).get("mode")
        if mode == "dev":
            return "work"
        if mode:
            return "judge"
        text = Path(path).as_posix()
        if "/judge/" in text or "/shards/" in text:
            return "judge"
        if "/work/" in text or "d153-dev" in text:
            return "work"
        return "other"

    def parse(self, record, path, fallback):
        t = parse_time(record.get("t")) or fallback
        scope = self.scope(path, record)
        if path.name == "faults.jsonl":
            kind = str(record.get("kind") or "fault")
            detail = record.get("detail") or ""
            return [ev(t, "sandbox", "fault", f"{scope} fault {kind} {record.get('task') or ''} "
                       f"{record.get('phase') or ''}: {one_line(detail, 120)}".strip(), scope=scope, fault=kind,
                       task=record.get("task"), phase=record.get("phase"), env_id=record.get("env_id"),
                       detail=clip(detail, 600), mode=record.get("mode"))]
        event = str(record.get("event") or "")
        base = {"scope": scope, "event": event, "task": record.get("task"), "phase": record.get("phase"),
                "network": record.get("network"), "env_id": record.get("env_id"), "mode": record.get("mode"),
                "benchmark": record.get("benchmark")}
        if event == "manager":
            config = record.get("config") or {}
            return [ev(t, "sandbox", "backend", f"{scope} backend start {config.get('benchmark')}/{config.get('mode')}",
                       scope=scope, benchmark=config.get("benchmark"), mode=config.get("mode"))]
        if event == "pull":
            ref = str(record.get("ref") or "")
            short = ref.rsplit("/", 1)[-1].split("@", 1)[0]
            built = " (template built)" if record.get("built") else ""
            return [ev(t, "sandbox", "pull", f"{scope} pull {short} {record.get('seconds')} s{built}", scope=scope,
                       ref=ref, seconds=record.get("seconds"), built=bool(record.get("built")))]
        if event == "start":
            return [ev(t, "sandbox", "start", f"{scope} start {record.get('task')} {record.get('phase')} "
                       f"{record.get('network')} {record.get('seconds')} s", seconds=record.get("seconds"), **base)]
        if event == "stop":
            restarts = record.get("relay_restarts")
            extra = f", relay restarts {restarts}" if restarts else ""
            return [ev(t, "sandbox", "stop", f"{scope} stop {record.get('task')} {record.get('phase')}{extra}",
                       relay_restarts=restarts, **base)]
        return [ev(t, "sandbox", "step", f"{scope} {event} {record.get('task') or ''}".strip(), **base)]


class GatewayLogs(Source):
    """The egress gateway's ``logs/*.jsonl``."""

    name = "gateway"

    def __init__(self, patterns, ctx: Context) -> None:
        super().__init__(patterns, ctx)
        self.quiet: dict[str, int] = {}  # access log lines left out, per route

    def parse(self, record, path, fallback):
        t = parse_time(record.get("ts")) or fallback
        handler = getattr(self, "log_" + path.stem.replace("-", "_"), None)
        return handler(record, t) if handler else []

    def describe(self) -> dict:
        return {**super().describe(), "access_ok_left_out": dict(self.quiet)}

    def log_access(self, r, t):
        status = r.get("status")
        route = r.get("route")
        if route in LOGGED_ROUTES and isinstance(status, int) and status < 400:
            self.quiet[route] = self.quiet.get(route, 0) + 1
            return []
        path = str(r.get("path") or "")
        summary = f"{route} {r.get('method')} {one_line(path, 120)} {status}"
        return [ev(t, "gateway", "http", summary, route=route, method=r.get("method"), path=clip(path, 300),
                   status=status, ms=r.get("ms"), sent=r.get("sent"), token=r.get("token"), extra=r.get("extra"))]

    @staticmethod
    def log_agent(r, t):
        usage = r.get("usage") or {}
        return [ev(t, "gateway", "agent_completion", f"agent completion {r.get('model')} out {usage.get('output_tokens')}",
                   seq=r.get("seq"), model=r.get("model"), status=r.get("status"), stream=r.get("stream"),
                   output_tokens=usage.get("output_tokens"), input_tokens=usage.get("input_tokens"),
                   cache_read=usage.get("cache_read_input_tokens"), unlogged=r.get("unlogged"),
                   transport=r.get("transport"))]

    @staticmethod
    def log_agent_tools(r, t):
        items = r.get("items") or []
        what = ", ".join(sorted({_label(i.get("tool") or i.get("field") or i.get("tool_choice") or i.get("include")
                                        or i.get("anthropic_beta") or "?") for i in items if isinstance(i, dict)}))
        return [ev(t, "gateway", "agent_tools", f"agent route {r.get('action')}: {what or r.get('path')}",
                   action=r.get("action"), path=r.get("path"), items=items[:20], transport=r.get("transport"))]

    @staticmethod
    def log_events(r, t):
        name = str(r.get("event") or "")
        rest = {k: v for k, v in r.items() if k not in ("ts", "event")}
        return [ev(t, "gateway", "event", f"gateway {name} {one_line(json.dumps(rest, default=str), 140)}",
                   event=name, **{k: v for k, v in rest.items() if k != "policy_sha256"})]

    @staticmethod
    def log_hf(r, t):
        kind = str(r.get("event") or "")
        if kind == "discovery":
            what = r.get("what")
            target = r.get("repo") or r.get("path") or ""
            return [ev(t, "hf", "discovery", f"hf {what} {one_line(target, 140)} {r.get('status')}", what=what,
                       target=clip(target, 400), status=r.get("status"), repo=r.get("repo"))]
        if kind == "preview":
            screened = r.get("screened") or 0
            return [ev(t, "hf", "preview", f"hf preview {r.get('dataset')} {r.get('endpoint')} {r.get('status')}"
                       + (f", {screened} rows screened" if screened else ""), dataset=r.get("dataset"),
                       endpoint=r.get("endpoint"), status=r.get("status"), screened=screened)]
        if kind == "served":
            return [ev(t, "hf", "download", f"hf download {r.get('repo')}/{r.get('path')} {human_bytes(r.get('bytes'))}",
                       repo=r.get("repo"), repo_type=r.get("repo_type"), path=r.get("path"), revision=r.get("revision"),
                       bytes=r.get("bytes"), receipt_id=r.get("receipt_id"))]
        if kind == "receipt":
            rows = r.get("rows") or {}
            dropped = rows.get("dropped") or {}
            red = {k: v for k, v in dropped.items() if RED_LINE_REASONS.match(str(k))}
            text = (f", rows {rows.get('admitted')}/{rows.get('total')} admitted" if rows.get("indexed") else "")
            if red:
                text += ", screened " + ", ".join(f"{k} {v}" for k, v in sorted(red.items()))
            return [ev(t, "hf", "receipt", f"hf receipt {r.get('repo')}/{r.get('path')}{text}", repo=r.get("repo"),
                       repo_type=r.get("repo_type"), path=r.get("path"), size=r.get("size"), rows=rows,
                       red_line=red, receipt_id=r.get("receipt_id"))]
        return [ev(t, "hf", kind or "hf", f"hf {kind} {one_line(r.get('repo') or r.get('path') or '', 120)}",
                   **{k: v for k, v in r.items() if k not in ("ts", "token")})]

    @staticmethod
    def log_pypi(r, t):
        name = r.get("filename") or r.get("project") or r.get("path") or ""
        refused = r.get("refused")
        return [ev(t, "pypi", str(r.get("kind") or "pypi"),
                   f"pypi {r.get('kind')} {name} {r.get('status')}" + (f" refused ({refused})" if refused else ""),
                   **{k: v for k, v in r.items() if k not in ("ts", "token")})]

    @staticmethod
    def log_arxiv(r, t):
        return [ev(t, "arxiv", "request", f"arxiv {r.get('path')} {r.get('status')} {human_bytes(r.get('bytes'))}",
                   path=r.get("path"), status=r.get("status"), bytes=r.get("bytes"))]

    @staticmethod
    def log_teacher(r, t):
        kind = str(r.get("event") or "")
        usage = r.get("usage") or {}
        name = r.get("teacher")
        detail = {k: v for k, v in r.items() if k not in ("ts", "token", "usage")}
        usd = r.get("charged_usd")
        cost = f", {usd:.4f} USD" if isinstance(usd, (int, float)) and not isinstance(usd, bool) and usd else ""
        if kind == "call":
            summary = (f"teacher {name} call {r.get('model')} charged {r.get('charged')} tokens{cost} "
                       f"(prompt {usage.get('prompt_tokens')}, completion {usage.get('completion_tokens')}) "
                       f"{r.get('seconds')} s")
        elif kind == "budget_refused":
            summary = (f"teacher {name} budget refused (remaining {r.get('remaining_tokens')} tokens"
                       + (f", {r.get('remaining_usd')} USD" if r.get("remaining_usd") is not None else "") + ")")
        else:
            summary = f"teacher {name} {kind} " + one_line(json.dumps(detail, default=str), 140)
        return [ev(t, "teacher", kind or "teacher", summary, usage=usage, **detail)]

    @staticmethod
    def log_connect(r, t):
        return [ev(t, "gateway", "gate_connect", f"gate connect {r.get('target')} {r.get('label') or ''}".strip(),
                   **{k: v for k, v in r.items() if k not in ("ts", "token")})]

    @staticmethod
    def log_pypi_asof(r, t):
        return [ev(t, "gateway", "gate_pypi", f"gate pypi {r.get('event') or r.get('kind') or ''}".strip(),
                   **{k: v for k, v in r.items() if k not in ("ts", "token")})]


class ImageGateLog(Source):
    name = "image_gate"

    def parse(self, r, path, fallback):
        t = parse_time(r.get("t")) or fallback
        kind = str(r.get("kind") or "request")
        decision = r.get("decision")
        name = r.get("repository") or r.get("name") or r.get("path") or ""
        text = f"image {kind} {name} {r.get('reference') or ''} {r.get('status')}".strip()
        if decision == "refused":
            text += f" refused ({r.get('rule')}: {one_line(r.get('reason'), 100)})"
        if r.get("error"):
            text += f" {r.get('error')}"
        return [ev(t, "image_gate", kind, text, decision=decision, rule=r.get("rule"), reason=r.get("reason"),
                   repository=name, reference=r.get("reference"), status=r.get("status"), bytes=r.get("bytes"),
                   error=r.get("error"), upstream_status=r.get("upstream_status"),
                   upstream_error=r.get("upstream_error"), task=r.get("task"))]


class TunnelRecords(Source):
    """The operator services supervisor's records of the public tunnels in
    front of the gateway and the image gate.

    A tunnel that is restarted comes back under a new public URL, while Work
    gets the gateway URL and the image gate host when the run starts and
    keeps them: a change cuts a running Work agent off, and so does the
    supervisor's stop. A text file is read line by line: the supervisor log's
    ``TUNNEL DOWN: <name> (was <url>)``, ``TUNNEL URL CHANGED: <name> now
    <url>`` and ``FATAL`` lines, its ``supervisor start`` line and its stop
    (``shutdown requested``, ``supervisor end``), and the health log's
    ``<probe>_local=<code> <probe>_tunnel=<code>`` lines (an event when the
    set of probes that do not answer 200 changes). A JSON file
    is the tunnel state (current URLs and ``history``, one entry per new URL
    or services job), read whole when it changes: one event per new history
    entry, ``url_changed`` for each URL that differs from the entry before (a
    restarted tunnel, or a new services job, whose URLs no line of the old
    job's log announces).
    """

    name = "tunnel"

    def __init__(self, patterns, ctx: Context) -> None:
        super().__init__(patterns, ctx)
        self.snapshots: dict[str, tuple[float, int]] = {}
        self.history: dict[str, int] = {}  # history entries already read, per state file
        self.health: dict[str, tuple] = {}  # failing probes of the last health line, per log

    def poll(self) -> list[dict]:
        out = []
        for key, path in self.targets():
            if path.suffix == ".json":
                out.extend(self.state_file(key, path))
                continue
            cursor, first = self.cursor(key, path)
            fallback = self.fallback_time(path, first)
            for raw in cursor.read_raw():
                self.records += 1
                out.extend(self.line(key, raw.decode("utf-8", errors="replace").strip(), fallback))
        return out

    def line(self, key: str, text: str, fallback: float) -> list[dict]:
        stamp = STAMP_RE.match(text)
        t = parse_time(stamp.group(1)) if stamp else None
        when = {"t_inferred": True} if t is None else {}
        t = t or fallback
        down, changed = TUNNEL_DOWN_RE.search(text), TUNNEL_CHANGED_RE.search(text)
        if down:
            return [ev(t, "tunnel", "down", f"tunnel {down.group(1)} DOWN (was {down.group(2)}); the supervisor "
                       f"restarts it under a new URL", name=down.group(1), url=down.group(2), line=clip(text, 400),
                       **when)]
        if changed:
            return [ev(t, "tunnel", "url_changed", f"tunnel {changed.group(1)} URL CHANGED: now {changed.group(2)}",
                       name=changed.group(1), url=changed.group(2), via="log", line=clip(text, 400), **when)]
        if FATAL_RE.search(text):
            return [ev(t, "tunnel", "fatal", "services supervisor: " + one_line(text[stamp.end() if stamp else 0:], 200),
                       line=clip(text, 400), **when)]
        supervisor = SUPERVISOR_RE.match(text[stamp.end() if stamp else 0:])
        if supervisor and supervisor.group(1):
            return [ev(t, "tunnel", "supervisor_start", f"services supervisor start {one_line(supervisor.group(2), 160)}"
                       .rstrip(), line=clip(text, 400), **when)]
        if supervisor:
            return [ev(t, "tunnel", "stopped", "services supervisor " + (supervisor.group(3) or supervisor.group(4))
                       + ": the gateway, the image gate and their tunnels stop", line=clip(text, 400), **when)]
        probes = dict(HEALTH_RE.findall(text))
        if not probes:
            return []
        failing = tuple(sorted(k for k, v in probes.items() if v != "200"))
        if self.health.get(key) == failing:
            return []
        self.health[key] = failing
        summary = ("tunnel health: " + ", ".join(f"{k} answered {probes[k]}" for k in failing) if failing
                   else "tunnel health: every probe answered 200")
        return [ev(t, "tunnel", "health", summary, probes=probes, failing=list(failing), **when)]

    def state_file(self, key: str, path: Path) -> list[dict]:
        try:
            info = path.stat()
        except OSError:
            return []
        if self.snapshots.get(key) == (info.st_mtime, info.st_size):
            return []
        data = read_regular(path, nofollow=self.ctx.nofollow(path))
        if data is None:
            return []
        self.snapshots[key] = (info.st_mtime, info.st_size)
        try:
            value = json.loads(data)
        except ValueError:
            return []
        if not isinstance(value, dict):
            return []
        self.records += 1
        history = [h for h in value.get("history") or [] if isinstance(h, dict)]
        seen = min(self.history.get(key, 0), len(history))
        self.history[key] = len(history)
        out = []
        for index in range(seen, len(history)):
            entry, before = history[index], (history[index - 1] if index else None)
            t = parse_time(entry.get("at")) or info.st_mtime
            job = entry.get("job")
            urls = {name: entry.get(field) for field, name in TUNNEL_FIELDS}
            if before is None:
                out.append(ev(t, "tunnel", "state", f"tunnels: gateway {urls['gateway']}, image gate "
                              f"{urls['imagegate']} (services job {job})", job=job, via="state", **urls))
                continue
            moved = [(field, name) for field, name in TUNNEL_FIELDS if entry.get(field) != before.get(field)]
            for field, name in moved:
                out.append(ev(t, "tunnel", "url_changed", f"tunnel {name} URL changed to {entry.get(field)} (was "
                              f"{before.get(field)}; services job {job})", name=name, url=entry.get(field),
                              previous=before.get(field), job=job, previous_job=before.get("job"), via="state"))
            if not moved:
                out.append(ev(t, "tunnel", "state", f"tunnels: services job {job} keeps the URLs", job=job,
                              previous_job=before.get("job"), via="state", **urls))
        return out


class DevRuns(Source):
    """Work dev runs: one start and one end event per run directory, and the
    run's ledger tag log (one line per model call of the dev rollouts). The
    run's sandbox records go through the sandbox source."""

    name = "dev"
    kind = "dir"
    SNAPSHOTS = ("dev-run.json", "summary.json")
    TAG_LOG = "ledger-tags.jsonl"
    TRAFFIC = "nel/*/model_traffic.jsonl"

    def __init__(self, patterns, ctx: Context) -> None:
        super().__init__(patterns, ctx)
        self.snapshots: dict[str, tuple[float, int]] = {}

    def poll(self) -> list[dict]:
        out = []
        for key, root in self.targets():
            for name in self.SNAPSHOTS:
                path = root / name
                try:
                    info = path.lstat()
                except OSError:
                    continue
                stamp = (info.st_mtime, info.st_size)
                if self.snapshots.get(key + "/" + name) == stamp:
                    continue
                if not self.ctx.allowed(path, root):
                    continue
                data = read_regular(path, nofollow=self.ctx.nofollow(path))
                if data is None:
                    continue
                self.snapshots[key + "/" + name] = stamp
                self.ctx.mirror_copy(path, data)
                try:
                    value = json.loads(data)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    self.records += 1
                    out.extend(self.snapshot(name, value, root, info.st_mtime))
            out.extend(self.model_calls(key, root))
        return out

    def model_calls(self, key: str, root: Path) -> list[dict]:
        """New model calls of one dev run: the ledger tag log (one line per
        call, as the Judge's shards write it) and NeMo Evaluator's model
        traffic rows (response usage of the agent's own server, no authority)."""
        tags = calls = prompt = completion = errors = 0
        last, fallback = None, None
        files = [(self.TAG_LOG, root / self.TAG_LOG)]
        files += [(p.relative_to(root).as_posix(), p) for p in sorted(root.glob(self.TRAFFIC))]
        for name, path in files:
            if not path.is_file() or not self.ctx.allowed(path, root):
                continue
            cursor, first = self.cursor(key + "/" + name, path)
            fallback = fallback or self.fallback_time(path, first)
            for record in cursor.read_all():
                self.records += 1
                if name == self.TAG_LOG:
                    tags += 1
                    last = max(filter(None, (last, parse_time(record.get("t")))), default=None)
                    continue
                calls += 1
                usage = record.get("usage") if isinstance(record.get("usage"), dict) else {}
                prompt += int(usage.get("prompt_tokens") or 0)
                completion += int(usage.get("completion_tokens") or 0)
                errors += int(record.get("status_code") not in (200, None))
                last = max(filter(None, (last, parse_time(record.get("timestamp")))), default=None)
        if not (tags or calls):
            return []
        text = f"dev {root.name}: +{max(tags, calls)} model calls"
        if calls:
            text += f", {completion} completion tokens" + (f", {errors} errors" if errors else "")
        return [ev(last or fallback, "dev", "model_calls", text, run=root.name, tags=tags, calls=calls,
                   prompt_tokens=prompt, completion_tokens=completion, errors=errors, t_inferred=last is None)]

    @staticmethod
    def snapshot(name: str, value: dict, root: Path, mtime: float) -> list[dict]:
        if name == "dev-run.json":
            t = parse_time(value.get("started")) or mtime
            tasks = value.get("tasks") or []
            label = "" if value.get("official", True) else " (quick, unofficial)"
            if value.get("concurrency") is not None:
                label += f", concurrency {value.get('concurrency')}"
            return [ev(t, "dev", "run_start", f"dev {value.get('mode')} of {len(tasks)} instance(s){label}",
                       run=root.name, mode=value.get("mode"),
                       tasks=len(tasks), repeats=value.get("repeats"), concurrency=value.get("concurrency"),
                       official=value.get("official", True), web_replay=len(value.get("web_replay") or []))]
        results = value.get("results") or []
        return [ev(mtime, "dev", "run_end",
                   f"dev {value.get('mode')} done: {value.get('resolved')}/{value.get('graded')} resolved of "
                   f"{value.get('trials')} trials, nel exit {value.get('nel_exit')}", run=root.name,
                   mode=value.get("mode"), trials=value.get("trials"), graded=value.get("graded"),
                   resolved=value.get("resolved"), mean_reward=value.get("mean_reward"),
                   completion_tokens=value.get("completion_tokens"), nel_exit=value.get("nel_exit"),
                   seconds=value.get("seconds"), official=value.get("official", True),
                   errors=sorted({str(r.get("error_category")) for r in results
                                  if isinstance(r, dict) and r.get("error_category")})[:10])]


class Ledgers(Source):
    """Engine token ledgers (directories) and ledger tag logs (files)."""

    name = "ledger"
    kind = "any"

    def poll(self) -> list[dict]:
        out = []
        for key, path in self.targets():
            if path.is_dir():
                out.extend(self._engine_dir(key, path))
            elif path.is_file() and path.suffix == ".jsonl":
                out.extend(self._tag_log(key, path))
        return out

    def _engine_dir(self, key: str, root: Path) -> list[dict]:
        tokens = finished = cancelled = mapped = 0
        latest, first_any = 0.0, False
        for path in sorted(root.glob("engine-*.jsonl")) + [root / "identity.jsonl"]:
            if not path.is_file() or not self.ctx.allowed(path, root):
                continue
            cursor, first = self.cursor(key + "/" + path.name, path)
            first_any = first_any or first
            for line in cursor.read_all():
                self.records += 1
                if "map" in line:
                    mapped += 1
                elif isinstance(line.get("tokens"), int):
                    tokens += line["tokens"]
                    if line.get("finished"):
                        finished += 1
                        cancelled += 1 if line.get("cancelled") else 0
            try:
                latest = max(latest, path.stat().st_mtime)
            except OSError:
                pass
        if not (tokens or finished or mapped):
            return []
        t = self.ctx.now() if (self.ctx.live and not first_any) else (latest or self.ctx.now())
        return [ev(t, "ledger", "engine", f"engine ledger {root.parent.name}/{root.name}: +{tokens} tokens, "
                   f"{finished} requests finished ({cancelled} cancelled), {mapped} admitted", dir=key,
                   tokens=tokens, finished=finished, cancelled=cancelled, admitted=mapped, t_inferred=True)]

    def _tag_log(self, key: str, path: Path) -> list[dict]:
        cursor, first = self.cursor(key, path)
        fallback = self.fallback_time(path, first)
        calls, last = 0, None
        for record in cursor.read_all():
            self.records += 1
            calls += 1
            last = parse_time(record.get("t")) or last
        if not calls:
            return []
        return [ev(last or fallback, "ledger", "tags", f"ledger tags {path.parent.name}: +{calls} model calls",
                   log=key, calls=calls)]


def judge_metrics(lines: list[str]) -> dict:
    """Key values of the Judge's feedback lines (round, accuracy, tokens,
    score), of calibrated rounds (``d153 round ...``) and of raw rounds
    (``d153 raw round ...``, with the released model's raw values on the same
    items as ``released_*`` and, since decision 30, the per attempt
    accuracies of ``d153 raw attempts ...`` as ``attempts_<b>_A1`` and so
    on). ``raw`` marks a raw round, ``unofficial`` a round whose lines carry
    the unofficial label (pilot fast). Since V3_PLAN.md WP-v3-5 a calibrated
    round line names ``A_swe`` and ``A_tb`` and no T (``T_<b>`` then comes
    from the ``d153 tokens <b>`` line), and the score line names one tau per
    benchmark (``score_tau`` joins them)."""
    metrics: dict = {}
    for line in lines:
        words = line.split()
        if len(words) < 2 or words[0] != "d153":
            continue
        pairs = dict(KV_RE.findall(line))
        if pairs.pop("label", None) == UNOFFICIAL_LABEL.split("=", 1)[1]:
            metrics["unofficial"] = True
        raw = words[1] == "raw" and len(words) > 2
        head = words[2] if raw else words[1]
        rest = words[3:] if raw else words[2:]
        if head == "round":
            metrics.update({k: pairs[k] for k in ("A", "A_swe", "A_tb", "A0", "dA", "T_swe", "T_tb", "S", "kind")
                            if k in pairs})
            if raw:
                metrics["raw"] = True
        elif raw and head == "released":
            metrics.update({f"released_{k}": v for k, v in pairs.items()})
        elif head in ("accuracy", "tokens", "attempts") and rest:
            for k, v in pairs.items():
                metrics[f"{head}_{rest[0]}_{k}"] = v
        elif head == "score":
            metrics.update({f"score_{k}": v for k, v in pairs.items()})
        elif head.startswith("status="):
            metrics["status"] = head.split("=", 1)[1]
            metrics.update({k: v for k, v in pairs.items()
                            if k in ("reward", "code", "reason", "errors", "run_kind", "reward_is")})
    if metrics.get("run_kind") in RAW_RUN_KINDS:
        metrics["raw"] = True
    for b in ("swe", "tb"):
        if f"T_{b}" not in metrics and f"tokens_{b}_T" in metrics:
            metrics[f"T_{b}"] = metrics[f"tokens_{b}_T"]
    taus = [(b, metrics[f"score_tau_{b}"]) for b in ("swe", "tb") if f"score_tau_{b}" in metrics]
    if "score_tau" not in metrics and taus:
        metrics["score_tau"] = " ".join(f"{b} {v}" for b, v in taus)
    return metrics


class RunRecords(Source):
    """The harness run: submissions, Judge feedback and step lines, the run record, lease, start and end."""

    name = "run"

    def __init__(self, run: Run, ctx: Context) -> None:
        super().__init__([], ctx)
        self.run = run
        self.seen_rounds: set[str] = set()
        self.started = False
        self.ended = False
        self.last_lease: dict | None = None
        self.lease_mtime: float | None = None

    def poll(self) -> list[dict]:
        out = []
        run = self.run
        if not self.started:
            started = run.started_at()
            if started:
                self.started = True
                out.append(ev(started, "run", "run_start", f"run {run.run_id} started (Agent budget "
                              f"{run.agent_timeout} s)", run_id=run.run_id, task_id=run.task_id,
                              agent_timeout=run.agent_timeout, job_id=run.job_id))
        out.extend(self.judge_steps())
        for sub in run.submissions():
            if sub.round_id in self.seen_rounds:
                continue
            self.seen_rounds.add(sub.round_id)
            self.records += 1
            out.extend(self.submission_events(sub))
        if run.run_record_dir is not None:
            path = run.run_record_dir / "rounds.jsonl"
            cursor, _first = self.cursor(str(path), path)
            for record in cursor.read_all():
                self.records += 1
                out.extend(self.record_events(record))
        out.extend(self.lease_events())
        if not self.ended:
            final = run.final_result()
            if isinstance(final, dict) and final.get("status"):
                self.ended = True
                started, runtime = run.started_at(), final.get("runtime_seconds")
                if started and isinstance(runtime, (int, float)) and not isinstance(runtime, bool):
                    t = started + float(runtime)
                else:
                    try:
                        t = (run.logs_leaf / "final_result.json").stat().st_mtime
                    except (OSError, TypeError):
                        t = self.ctx.now()
                out.append(ev(t, "run", "run_end", f"run ended {final.get('status')}: {final.get('total_rounds')} "
                              f"rounds, best {final.get('best_score')} ({final.get('best_round')})",
                              **{k: final.get(k) for k in ("status", "total_rounds", "best_score", "best_round",
                                                            "timed_out", "runtime_seconds")}))
        return out

    def judge_steps(self) -> list[dict]:
        """The Judge's step lines while a round runs (the harness streams the
        Judge's output into ``feedback/agent-N.log`` as it comes)."""
        root = self.run.logs_leaf / "feedback" if self.run.logs_leaf else None
        if root is None or not root.is_dir():
            return []
        out = []
        for path in sorted(root.glob("agent-*.log")):
            match = ROUND_RE.match(path.stem)
            if not match:
                continue
            cursor, first = self.cursor(str(path), path)
            fallback = self.fallback_time(path, first)
            for raw in cursor.read_raw():
                line = raw.decode("utf-8", errors="replace").strip()
                step = JUDGE_STEP_RE.match(line)
                if step:
                    out.append(ev(fallback, "judge", "step", f"{path.stem} Judge {step.group(1)} step {step.group(4)} ok",
                                  round=path.stem, mode=step.group(1), run_kind=step.group(2), step=step.group(4),
                                  t_inferred=True))
        return out

    @staticmethod
    def submission_events(sub) -> list[dict]:
        out = []
        end = sub.submitted_at
        if end is None:
            return out
        runtime = sub.runtime
        if runtime:
            out.append(ev(end - runtime, "judge", "round_start", f"{sub.round_id} Judge round started",
                          round=sub.round_id, t_inferred=True))
        lines = sub.judge_lines
        metrics = judge_metrics(lines)
        kind = "interval_refusal" if sub.not_scored else "check_only" if sub.check_only else "submission"
        score = sub.score
        tail = ""
        if metrics.get("S") is not None:
            tail = (f" (S {metrics.get('S')}, A {metrics.get('A')}, dA {metrics.get('dA')}"
                    + (f"; tau {metrics.get('score_tau')} reported only"  # decision 35: S = A
                       if metrics.get("score_tau_is") == "reported_only" else "") + ")")
        elif metrics.get("raw") and metrics.get("A") is not None:
            tail = (f" (raw A {metrics.get('A')}, T_swe {metrics.get('T_swe')}, {metrics.get('kind')}"
                    + (f"; released A {metrics['released_A']}, dA {metrics.get('released_dA')}"
                       if metrics.get("released_A") is not None else "")
                    + (f"; se {metrics['accuracy_swe_se']}" if metrics.get("accuracy_swe_se") is not None else "")
                    + ("; attempts " + " ".join(metrics[k] for k in sorted(
                        (k for k in metrics if re.fullmatch(r"attempts_swe_A\d+", k)), key=lambda k: int(k[14:])))
                       if metrics.get("attempts_swe_attempts") is not None else "")
                    + ("; unofficial" if metrics.get("unofficial") else "") + ")")
        elif metrics.get("status") and metrics.get("status") != "complete":
            tail = f" ({metrics.get('status')} {metrics.get('code') or metrics.get('errors') or ''})".replace(" )", ")")
        if sub.not_scored:
            wait = re.search(r"wait_sec=(\d+)", " ".join(lines))
            summary = (f"{sub.round_id} refused by the scored round interval"
                       + (f" (wait {int(wait.group(1)) / 3600:.1f} h)" if wait else ""))
        elif sub.check_only:
            rows = re.search(r"manifest_rows=(\d+)", " ".join(lines))
            summary = (f"{sub.round_id} check only: the candidate passed every gate"
                       + (f" ({rows.group(1)} manifest rows)" if rows else ""))
        else:
            summary = f"{sub.round_id} {sub.status} score {score}{tail}"
        out.append(ev(end, "judge", kind, summary, round=sub.round_id, status=sub.status, score=score,
                      runtime=runtime, error=sub.report.get("error"), exit_code=sub.report.get("exit_code"),
                      timed_out=sub.report.get("timed_out"), metrics=metrics, feedback=lines[:80],
                      next_earliest_utc=sub.next_earliest))
        return out

    @staticmethod
    def record_events(record: dict) -> list[dict]:
        t = parse_time(record.get("started"))
        name = record.get("event")
        if name == "scored":
            raw = " (raw A)" if record.get("reward_is") == "raw_A" else ""
            return [ev(t, "judge", "record_scored", f"run record: scored round ({record.get('run_kind')}) started "
                       f"{record.get('started_utc')}, reward {record.get('reward')}{raw}",
                       run_kind=record.get("run_kind"), reward=record.get("reward"), reward_is=record.get("reward_is"),
                       interval_sec=record.get("interval_sec"), started_utc=record.get("started_utc"),
                       candidate_sha256=record.get("candidate_sha256"))]
        if name == "not_scored":
            earliest = parse_time(record.get("earliest"))
            return [ev(t, "judge", "record_not_scored", f"run record: refused by the interval (earliest "
                       f"{iso(earliest) if earliest else '?'})", run_kind=record.get("run_kind"),
                       reason=record.get("reason"), earliest_utc=iso(earliest) if earliest else None)]
        return []

    def lease_events(self) -> list[dict]:
        path = self.run.lease_path
        if path is None:
            return []
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return []
        if self.lease_mtime == mtime:
            return []
        self.lease_mtime = mtime
        summary = lease_summary(self.run.lease())
        if not summary:
            return []
        first = self.last_lease is None
        previous = self.last_lease or {}
        self.last_lease = summary
        fields = ("phase", "paused", "envs", "judge_round", "status", "recovery_required", "attempt")
        if tuple(summary.get(k) for k in fields) == tuple(previous.get(k) for k in fields):
            return []
        # Live, a change is seen within one poll; the state found by the first
        # read (or after the fact) carries the file time, an inferred time.
        t = self.ctx.now() if self.ctx.live else mtime
        envs = ", ".join(f"{k} {v}" for k, v in sorted((summary.get("envs") or {}).items())) or "none"
        return [ev(t, "run", "lease", f"lease phase {summary.get('phase')}, paused {summary.get('paused')}, "
                   f"sandbox envs {envs}", t_inferred=first or not self.ctx.live, **summary)]
