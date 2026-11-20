"""One timeline of every source, alerts over it, and plain text digests (decision 17 c).

``Monitor.poll()`` reads every source once (a full read the first time,
then what was added) and returns the new events in time order with the
alerts they raise. ``report()`` does one poll and writes the whole timeline
as JSON plus a digest per period; ``Live`` polls on a clock, appends to
JSON lines files, closes each period with a digest and can sample the node.

Every string the monitor writes passes the redactor (``common.Redactor``):
secret shaped strings, bearer and basic credentials, ``*TOKEN*=`` style
assignments, JSON secret fields, credential headers, URL user info and the
exact values of the operator's ``[redact] files``.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import signal
import time
from collections import Counter
from pathlib import Path
from typing import Callable

from . import sources as S
from .alerts import Alerts
from .common import Cursor, human_bytes, iso, local, one_line, parse_time
from .config import FORMAT, NODE_SAMPLES, Settings
from .run import lease_summary
from .sampler import Sampler
from .wire import subscription_text

DIGEST_ALERTS = 10
DIGEST_TEXTS = 3
DIGEST_COMMANDS = 3
DIGEST_DEV = 6
DIGEST_TUNNEL = 6
PLOT_WIDTH = 24  # characters of the longest bar in the rounds plot
USAGE_PLOT_PERIODS = 6  # periods in the subscription use plot
USAGE_PLOT_WIDTH = 20  # characters of a full bar (utilization 1.00)


class Monitor:
    """Every configured source, the transcript state they share, and the alert rules."""

    def __init__(self, settings: Settings, *, live: bool = False, clock: Callable[[], float] = time.time) -> None:
        self.settings = settings
        self.clock = clock
        self.ctx = S.Context(live=live, clock=clock, node_tmp=settings.node_tmp, mirror_dir=settings.mirror_dir,
                             untrusted=tuple(settings.untrusted), utc_offset=settings.utc_offset)
        p = settings.patterns
        # Transcript sources in order of preference: the first one to report a
        # tool call, result, text or model call wins (exact times first).
        self.sources: list[tuple[str, S.Source]] = [
            ("transcript_gateway", S.GatewayTranscript(p["transcript_gateway"], self.ctx)),
            ("transcript_sessions", S.SessionTranscript(p["transcript_sessions"], self.ctx)),
            ("transcript_stream", S.StreamTranscript(p["transcript_stream"], self.ctx)),
            ("node", S.NodeSamples(p["node"], self.ctx)),
            ("sandbox", S.SandboxJournal(p["sandbox"], self.ctx)),
            ("gateway", S.GatewayLogs(p["gateway"], self.ctx)),
            ("image_gate", S.ImageGateLog(p["image_gate"], self.ctx)),
            ("tunnels", S.TunnelRecords(p["tunnels"], self.ctx)),
            ("dev", S.DevRuns(p["dev"], self.ctx)),
            ("ledger", S.Ledgers(p["ledger"], self.ctx)),
        ]
        run = settings.run
        if run is not None:
            self.sources.append(("run", S.RunRecords(run, self.ctx)))
        run_info = {}
        if run is not None:
            run_info = {"start": run.started_at(), "agent_timeout": run.agent_timeout}
        self.alerts = Alerts(settings.alerts, budgets=settings.budgets, usd_groups=settings.usd_groups,
                             run=run_info)
        self.redact = settings.redactor
        self.errors: Counter = Counter()

    def poll(self, *, tick: bool = False) -> tuple[list[dict], list[dict]]:
        events: list[dict] = []
        now = self.clock()
        for name, source in self.sources:
            try:
                events.extend(source.poll())
            except Exception as error:  # noqa: BLE001  (one broken source never stops the monitor)
                self.errors[name] += 1
                events.append(S.ev(now, "monitor", "source_error", f"source {name} failed: {type(error).__name__}: "
                                   f"{one_line(str(error), 160)}", source_name=name, error=type(error).__name__))
        events = [e for e in events if isinstance(e.get("t"), (int, float)) and math.isfinite(e["t"])]
        events.sort(key=lambda e: e["t"])
        alerts: list[dict] = []
        for event in events:
            alerts.extend(self.alerts.feed(event))
        if tick:
            alerts.extend(self.alerts.tick(now))
        return [self.finish(e) for e in events], [self.finish(a) for a in alerts]

    def finish(self, record: dict) -> dict:
        record = self.redact(record)
        record["utc"] = iso(record["t"])
        return record

    def describe(self) -> dict:
        out = {name: source.describe() for name, source in self.sources}
        for name, count in self.errors.items():
            out.setdefault(name, {})["errors"] = count
        return out


# Periods and digests.


def period_start(t: float, period: float, offset: float) -> float:
    """Start of the period holding ``t``; periods align to the local clock of ``offset``."""
    return math.floor((t + offset) / period) * period - offset


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _mean(values) -> float | None:
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def _fmt(value, digits: int = 0, unit: str = "") -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}{unit}"


def _float(value) -> float | None:
    """A metric value of the Judge's lines (a string there) as a number."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


# Rounds over time (the pilot ladder's question: does the agent climb?).


def round_points(events: list[dict]) -> list[dict]:
    """Every completed score round in time order with A and the mean output
    tokens per trial T: calibrated rounds (official; with S) and raw rounds
    (pilot fast; raw A, no S), the released model's raw values on the same
    items when the round printed them, and whether the round's lines were
    labeled unofficial."""
    out = []
    for e in sorted(events, key=lambda e: e["t"]):
        if e.get("source") != "judge" or e.get("kind") != "submission":
            continue
        m = e["data"].get("metrics") or {}
        a = _float(m.get("A"))
        if m.get("status") != "complete" or a is None:
            continue
        out.append({"t": e["t"], "round": e["data"].get("round"), "kind": m.get("kind") or m.get("run_kind"),
                    "A": a, "T": _float(m.get("T_swe")), "S": _float(m.get("S")), "raw": bool(m.get("raw")),
                    "unofficial": bool(m.get("unofficial")), "released_A": _float(m.get("released_A")),
                    "released_T": _float(m.get("released_T_swe"))})
    return out


def _bar(value: float | None, top: float | None, width: int = PLOT_WIDTH) -> str:
    if value is None or not top or top <= 0:
        return " " * width
    filled = 0 if value <= 0 else max(1, round(width * min(value, top) / top))
    return ("#" * filled).ljust(width)


def rounds_plot(points: list[dict], width: int = PLOT_WIDTH) -> list[str]:
    """A plain text plot of A and T over the scored rounds so far: one row per
    round with a bar for each (scaled to the largest value shown), the
    released model's raw values on the same items as a reference row, and the
    change from the first to the last round."""
    if not points:
        return []
    reference = next((p for p in reversed(points) if p["released_A"] is not None), None)
    a_values = [p["A"] for p in points] + ([reference["released_A"]] if reference else [])
    t_values = [p["T"] for p in points if p["T"] is not None]
    if reference and reference["released_T"] is not None:
        t_values.append(reference["released_T"])
    a_top, t_top = max(a_values), (max(t_values) if t_values else None)
    lines = [f"Rounds so far: {len(points)} scored (A in percent, T mean output tokens per trial; bars scaled to "
             f"A {a_top:.2f} and T {_fmt(t_top)}):"]
    if reference:
        lines.append(f"  {'':>3} {'released':<9} {'raw':<11} A {reference['released_A']:6.2f} "
                     f"|{_bar(reference['released_A'], a_top, width)}| T {_fmt(reference['released_T']):>7} "
                     f"|{_bar(reference['released_T'], t_top, width)}| (the released model on the same items)")
    for index, p in enumerate(points, 1):
        kind = p["kind"] or ("raw" if p["raw"] else "?")
        tail = (f" S {p['S']:.3f}" if p["S"] is not None else " raw") + (" unofficial" if p["unofficial"] else "")
        lines.append(f"  {index:>3} {str(p['round'])[:9]:<9} {kind[:11]:<11} A {p['A']:6.2f} |{_bar(p['A'], a_top, width)}| "
                     f"T {_fmt(p['T']):>7} |{_bar(p['T'], t_top, width)}|{tail}")
    if len(points) > 1:
        first, last = points[0], points[-1]
        best = max(points, key=lambda p: p["A"])
        trend = (f"  trend: A {first['A']:.2f} to {last['A']:.2f} ({last['A'] - first['A']:+.2f} over "
                 f"{len(points)} rounds, best {best['A']:.2f} in {best['round']})")
        if first["T"] and last["T"] is not None:
            trend += f"; T {first['T']:.0f} to {last['T']:.0f} ({100 * (last['T'] / first['T'] - 1):+.1f} percent)"
        lines.append(trend)
    return lines


# The Work agent's Claude subscription over time (5 hour and 7 day windows).


def usage_points(events: list[dict]) -> list[dict]:
    """The subscription's state over time, one point per change (``wire.py``), in time order."""
    keys = ("status", "reset", "reset_utc", "reset_local", "claim", "overage_status", "fallback_percentage", "windows")
    return [{"t": e["t"], "utc": iso(e["t"]), **{k: e["data"].get(k) for k in keys}}
            for e in sorted(events, key=lambda e: e["t"])
            if e.get("source") == "subscription" and e.get("kind") == "usage"]


def usage_peak(points: list[dict], start: float, end: float) -> dict[str, float]:
    """Each window's largest utilization in effect during [start, end): the
    state at the start (unless that window reset before it) and every change
    inside."""
    carry = [p for p in points if p["t"] < start][-1:]
    inside = [p for p in points if start <= p["t"] < end]
    peak: dict[str, float] = {}
    for carried, group in ((True, carry), (False, inside)):
        for point in group:
            for name, window in (point.get("windows") or {}).items():
                window = window if isinstance(window, dict) else {}
                used = _num(window.get("utilization"))
                if used is None or (carried and (_num(window.get("reset")) or math.inf) <= start):
                    continue  # unknown, or the carried window has rolled over since
                peak[name] = max(peak.get(name, used), used)
    return peak


def usage_plot(points: list[dict], start: float, end: float, offset: float = 0.0,
               periods: int = USAGE_PLOT_PERIODS) -> list[str]:
    """The largest utilization of each window per period over the last
    ``periods`` periods up to [start, end), one row per period (bars: a full
    bar is 1.00)."""
    period = end - start
    if not points or period <= 0:
        return []
    names = sorted((points[-1].get("windows") or {}).keys())
    rows = []
    for back in range(periods - 1, -1, -1):
        begin = start - back * period
        peak = usage_peak(points, begin, begin + period)
        if not peak:
            continue
        cells = [f"{name} {peak[name]:4.2f} |{_bar(peak[name], 1.0, USAGE_PLOT_WIDTH)}|" if name in peak
                 else f"{name}  n/a" for name in names]
        rows.append(f"  {local(begin, offset)[5:16]}  " + "  ".join(cells))
    if not rows:
        return []
    return [f"Subscription use, last {len(rows)} periods (largest utilization per period; a full bar is 1.00):"] + rows


def usage_lines(points: list[dict], refusals: list[dict], start: float, end: float, offset: float,
                changed: bool) -> list[str]:
    """The digest's subscription block: the state at the end of the period
    with each window's period maximum, the agent route's 429 answers (with
    and without the subscription headers apart) and, when something changed
    in the period, the plot of the last periods."""
    lines = []
    if points:
        peak = usage_peak(points, start, end)
        lines.append("Subscription: " + subscription_text(points[-1])
                     + ("; period max " + ", ".join(f"{k} {v:.2f}" for k, v in sorted(peak.items())) if peak else ""))
    if refusals:
        limited = [e for e in refusals if e["data"].get("unified")]
        other = [e for e in refusals if not e["data"].get("unified")]
        text = f"  agent route 429: {len(limited)} under the subscription limit, {len(other)} without subscription headers"
        if other:
            agents = Counter(e["data"].get("user_agent") or "?" for e in other)
            text += (" (not the subscription window; user agents " + ", ".join(f"{k} x{v}" for k, v in agents.most_common(3))
                     + ")")
        lines.append(text)
    if changed or refusals:
        lines.extend(usage_plot(points, start, end, offset))
    return lines


def digest(events: list[dict], alerts: list[dict], start: float, end: float, *, offset: float = 0.0,
           run=None, partial: bool = False, gpu_idle_pct: float = 5.0, rounds: list[dict] | None = None,
           usage: list[dict] | None = None) -> str:
    """A short plain text summary of one period for a human review. When a
    score round ended in this period the digest plots A and T over every
    scored round so far: ``rounds`` holds the run's scored rounds
    (``round_points``; without it, those of this period). ``usage`` holds
    the subscription's states of the run so far (``usage_points``; without
    it, those of this period): the digest shows the state at the end of the
    period and, when it changed, the use of the last periods."""
    by: dict[tuple[str, str], list[dict]] = {}
    for e in events:
        by.setdefault((e.get("source"), e.get("kind")), []).append(e)

    def of(source, *kinds):
        return [e for k in kinds for e in by.get((source, k), [])]

    head = f"== {local(start, offset)} to {local(end, offset)}"
    if run is not None and run.run_id:
        head += f" | run {run.run_id}"
    if partial:
        head += " | partial"
    lines = [head]

    # Agent.
    calls = of("transcript", "model_call")
    completions = of("gateway", "agent_completion")
    out_tokens = sum(_num(e["data"].get("output_tokens")) or 0 for e in (calls or completions))
    tools = of("transcript", "tool_call")
    results = of("transcript", "tool_result")
    failed = [e for e in results if e["data"].get("is_error") or e["data"].get("exit_code") not in (None, 0)]
    api = of("transcript", "api_error")
    rates = [e for e in api if e["data"].get("rate_limit")]
    by_tool = Counter(e["data"].get("tool") for e in tools)
    agent = (f"Agent: {len(calls) or len(completions)} model calls, {out_tokens:.0f} output tokens; "
             f"{len(tools)} tool calls")
    if by_tool:
        agent += " (" + ", ".join(f"{k} {v}" for k, v in by_tool.most_common(5)) + ")"
    agent += f"; {len(failed)} failed results; {len(api)} API errors ({len(rates)} rate limits)"
    lines.append(agent)
    texts = of("transcript", "assistant_text")
    for e in texts[-DIGEST_TEXTS:]:
        lines.append(f"  says [{local(e['t'], offset)[11:16]}] {one_line(e['data'].get('text'), 200)}")
    repeated = Counter(e["data"].get("key") for e in tools if e["data"].get("key"))
    shown = [(k, n) for k, n in repeated.most_common(DIGEST_COMMANDS) if n >= 2]
    for key, count in shown:
        lines.append(f"  repeated {count}x: {one_line(key, 160)}")
    for e in failed[-2:]:
        lines.append(f"  failed: {one_line(e['summary'], 180)}")
    if not (calls or completions or tools or texts):
        lines.append("  no agent activity in this period")

    # The agent's Claude subscription (from the gateway transcript's answer headers).
    history = usage if usage is not None else usage_points(events)
    lines.extend(usage_lines([p for p in history if p["t"] < end], of("subscription", "agent_429"), start, end,
                             offset, changed=bool(of("subscription", "usage"))))

    # Node.
    samples = of("node", "sample")
    if samples:
        gpu = _mean(_num(e["data"].get("gpu_mean")) for e in samples)
        per_gpu: dict[int, list[float]] = {}
        for e in samples:
            for index, value in enumerate(e["data"].get("gpu_util") or []):
                if _num(value) is not None:
                    per_gpu.setdefault(index, []).append(float(value))
        idle = sorted(i for i, values in per_gpu.items() if _mean(values) is not None and _mean(values) <= gpu_idle_pct)
        cpu = _mean(_num(e["data"].get("cpu_util")) for e in samples)
        mem = max((_num(e["data"].get("mem_used_pct")) or 0 for e in samples), default=None)
        disks: dict[str, float] = {}
        for e in samples:
            for path, free in (e["data"].get("disk_free_pct") or {}).items():
                if _num(free) is not None:
                    disks[path] = min(disks.get(path, 100.0), float(free))
        line = (f"Node: {len(samples)} samples; GPU mean {_fmt(gpu, 0, '%')}"
                + (f", idle (mean <= {gpu_idle_pct:g}%) GPUs {','.join(map(str, idle))}" if idle else "")
                + f"; CPU mean {_fmt(cpu, 0, '%')}; memory max {_fmt(mem, 0, '%')} used")
        if disks:
            line += "; disk min free " + ", ".join(f"{p} {v:.0f}%" for p, v in sorted(disks.items()))
        lines.append(line)

    # Sandboxes.
    starts = of("sandbox", "start")
    faults = of("sandbox", "fault")
    if starts or faults or of("sandbox", "stop"):
        scopes = Counter(e["data"].get("scope") for e in starts)
        kinds = Counter(e["data"].get("fault") for e in faults)
        lines.append(f"Sandboxes: {len(starts)} starts (" + ", ".join(f"{k} {v}" for k, v in sorted(scopes.items()))
                     + f"), {len(of('sandbox', 'stop'))} stops, {len(faults)} faults"
                     + (" (" + ", ".join(f"{k} {v}" for k, v in kinds.most_common(4)) + ")" if faults else ""))
    leases = of("run", "lease")
    if leases:
        last = leases[-1]["data"]
        envs = ", ".join(f"{k} {v}" for k, v in sorted((last.get("envs") or {}).items())) or "none"
        lines.append(f"Lease: {len(leases)} changes, last phase {last.get('phase')}, paused {last.get('paused')}, "
                     f"live sandbox envs {envs}")

    # Data routes.
    hf_disc, hf_down, hf_rec = of("hf", "discovery"), of("hf", "download"), of("hf", "receipt")
    previews = of("hf", "preview")
    if hf_disc or hf_down or hf_rec or previews:
        rows_total = sum(_num((e["data"].get("rows") or {}).get("total")) or 0 for e in hf_rec)
        rows_ok = sum(_num((e["data"].get("rows") or {}).get("admitted")) or 0 for e in hf_rec)
        red = Counter()
        for e in hf_rec:
            red.update(e["data"].get("red_line") or {})
        line = (f"Hub: {len(hf_disc)} discovery, {len(previews)} previews, {len(hf_down)} downloads "
                f"({human_bytes(sum(_num(e['data'].get('bytes')) or 0 for e in hf_down))}), {len(hf_rec)} receipts")
        if rows_total:
            line += f", rows {rows_ok:.0f} of {rows_total:.0f} admitted"
        if red:
            line += "; red line drops " + ", ".join(f"{k} {v}" for k, v in red.most_common(5))
        lines.append(line)
        repos = Counter(e["data"].get("repo") for e in hf_rec + hf_down if e["data"].get("repo"))
        if repos:
            lines.append("  datasets: " + ", ".join(f"{k} ({v})" for k, v in repos.most_common(5)))
    pypi = [e for (src, _k), items in by.items() if src == "pypi" for e in items]
    arxiv = of("arxiv", "request")
    if pypi or arxiv:
        refused = [e for e in pypi if e["data"].get("refused")]
        lines.append(f"PyPI: {len(pypi)} requests ({len(refused)} refused); arXiv: {len(arxiv)} requests")
    teacher = [e for (src, _k), items in by.items() if src == "teacher" for e in items]
    if teacher:
        per: dict[str, list[float]] = {}
        for e in teacher:
            entry = per.setdefault(str(e["data"].get("teacher")), [0, 0, 0.0, 0])
            entry[0] += 1 if e["kind"] == "call" else 0
            entry[1] += _num(e["data"].get("charged")) or 0
            entry[2] += _num(e["data"].get("charged_usd")) or 0
            entry[3] += 1 if e["kind"] not in ("call",) else 0
        lines.append("Teachers: " + "; ".join(f"{name} {v[0]} calls, {v[1]:.0f} tokens, {v[2]:.2f} USD"
                                              + (f", {v[3]} other events" if v[3] else "")
                                              for name, v in sorted(per.items())))
    tools_events = of("gateway", "agent_tools")
    http_errors = [e for e in of("gateway", "http") if (_num(e["data"].get("status")) or 0) >= 400]
    if tools_events or http_errors:
        statuses = Counter(f"{e['data'].get('route')} {e['data'].get('status')}" for e in http_errors)
        lines.append(f"Gateway: {len(tools_events)} provider tool strips or refusals; errors "
                     + (", ".join(f"{k} x{v}" for k, v in statuses.most_common(5)) or "none"))
    gate = [e for (src, _k), items in by.items() if src == "image_gate" for e in items]
    if gate:
        refused = [e for e in gate if e["data"].get("decision") == "refused"]
        lines.append(f"Image gate: {len(gate)} requests, {len(refused)} refused")
    tunnel = sorted((e for (src, _k), items in by.items() if src == "tunnel" for e in items), key=lambda e: e["t"])
    for e in tunnel[-DIGEST_TUNNEL:]:
        lines.append(f"Tunnel [{local(e['t'], offset)[11:16]}]: {one_line(e['summary'], 200)}")

    # Dev and ledgers.
    dev_runs = sorted(of("dev", "run_start", "run_end"), key=lambda e: e["t"])
    if len(dev_runs) > DIGEST_DEV:
        ends = [e for e in dev_runs if e["kind"] == "run_end"]
        resolved = sum(_num(e["data"].get("resolved")) or 0 for e in ends)
        graded = sum(_num(e["data"].get("graded")) or 0 for e in ends)
        lines.append(f"Dev: {len(dev_runs) - len(ends)} runs started, {len(ends)} ended "
                     f"({resolved:.0f} of {graded:.0f} graded trials resolved); the last ones:")
    for e in dev_runs[-DIGEST_DEV:]:
        lines.append(f"Dev [{local(e['t'], offset)[11:16]}]: {one_line(e['summary'], 200)}")
    dev_calls = of("dev", "model_calls")
    if dev_calls:
        lines.append(f"Dev model calls: {sum(max(e['data'].get('tags') or 0, e['data'].get('calls') or 0) for e in dev_calls)}"
                     f", {sum(e['data'].get('completion_tokens') or 0 for e in dev_calls)} completion tokens")
    engine = of("ledger", "engine")
    if engine:
        lines.append(f"Engine ledgers: {sum(e['data'].get('tokens') or 0 for e in engine)} tokens, "
                     f"{sum(e['data'].get('finished') or 0 for e in engine)} requests finished")

    # Judge and run, in time order.
    steps = of("judge", "step")
    if steps:
        lines.append(f"Judge steps: {len(steps)}, last {steps[-1]['data'].get('round')} "
                     f"{steps[-1]['data'].get('step')}")
    marks = sorted(of("run", "run_start", "run_end") + of("judge", "submission", "interval_refusal", "check_only"),
                   key=lambda e: e["t"])
    for e in marks:
        label = "Run" if e["source"] == "run" else "Judge"
        lines.append(f"{label} [{local(e['t'], offset)[11:16]}]: {one_line(e['summary'], 220)}")
        metrics = e["data"].get("metrics") or {}
        if metrics.get("A") is not None:
            lines.append("  " + ("raw: " if metrics.get("raw") else "")
                         + ", ".join(f"{k} {metrics[k]}" for k in ("A", "A_swe", "A_tb", "A0", "dA", "T_swe", "T_tb", "S",
                                                                   "released_A", "released_dA") if k in metrics)
                         + (f"; tau {metrics.get('score_tau')} reported only"  # decision 35: S = A
                            if metrics.get("score_tau_is") == "reported_only" else "")
                         + ("; unofficial" if metrics.get("unofficial") else ""))
    ended = round_points(events)
    if ended:
        upto = max(end, max(p["t"] for p in ended))
        history = rounds if rounds is not None else ended
        lines.extend(rounds_plot([p for p in history if p["t"] <= upto]))

    # Monitor problems and alerts.
    problems = of("monitor", "source_error")
    if problems:
        lines.append(f"Monitor: {len(problems)} source errors (" + ", ".join(sorted({e['data'].get('source_name') for e in problems})) + ")")
    if alerts:
        severities = Counter(a.get("severity") for a in alerts)
        lines.append("Alerts: " + ", ".join(f"{k} {severities[k]}" for k in ("critical", "warn", "info") if severities[k]))
        ranked = sorted(alerts, key=lambda a: ({"critical": 0, "warn": 1}.get(a.get("severity"), 2), a["t"]))
        for a in ranked[:DIGEST_ALERTS]:
            lines.append(f"  [{local(a['t'], offset)[11:16]}] {one_line(a['summary'], 220)}")
        if len(alerts) > DIGEST_ALERTS:
            lines.append(f"  ... {len(alerts) - DIGEST_ALERTS} more in the timeline")
    else:
        lines.append("Alerts: none")
    return "\n".join(line for line in lines if line) + "\n"


def group_periods(records: list[dict], period: float, offset: float) -> dict[float, list[dict]]:
    out: dict[float, list[dict]] = {}
    for record in records:
        out.setdefault(period_start(record["t"], period, offset), []).append(record)
    return out


def window(records: list[dict], since: float | None, until: float | None) -> list[dict]:
    return [r for r in records if (since is None or r["t"] >= since) and (until is None or r["t"] < until)]


def report(settings: Settings, *, since: float | None = None, until: float | None = None,
           clock: Callable[[], float] = time.time) -> dict:
    """The whole timeline after the fact: one full read of every source."""
    monitor = Monitor(settings, live=False, clock=clock)
    events, alerts = monitor.poll()
    events, alerts = window(events, since, until), window(alerts, since, until)
    digests = []
    by_events = group_periods(events, settings.period, settings.utc_offset)
    by_alerts = group_periods(alerts, settings.period, settings.utc_offset)
    gpu_idle = float(monitor.alerts.cfg["gpu_idle_util_pct"])
    points = round_points(events)
    usage = usage_points(events)
    for start in sorted(set(by_events) | set(by_alerts)):
        text = digest(by_events.get(start, []), by_alerts.get(start, []), start, start + settings.period,
                      offset=settings.utc_offset, run=settings.run, gpu_idle_pct=gpu_idle, rounds=points,
                      usage=usage)
        digests.append({"start_utc": iso(start), "end_utc": iso(start + settings.period), "text": text})
    counts = {"events": len(events), "alerts": len(alerts),
              "by_source": dict(Counter(e["source"] for e in events)),
              "alerts_by_rule": monitor.alerts.counts()}
    return {"format": FORMAT, "generated_utc": iso(clock()), "settings": monitor.redact(settings.describe()),
            "window": {"start_utc": iso(events[0]["t"]) if events else None,
                       "end_utc": iso(events[-1]["t"]) if events else None},
            "sources": monitor.describe(), "counts": counts, "events": events, "alerts": alerts,
            "rounds": points, "subscription": usage, "digests": digests}


def write_report(result: dict, out: Path) -> tuple[Path, Path]:
    out.mkdir(parents=True, exist_ok=True)
    timeline = out / "timeline.json"
    text = out / "digest.txt"
    tmp = timeline.with_name(".timeline.json.tmp")
    tmp.write_text(json.dumps(result, sort_keys=True, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    os.replace(tmp, timeline)
    text.write_text("".join(d["text"] + "\n" for d in result["digests"]), encoding="utf-8")
    return timeline, text


# Live.


def identity(record: dict) -> str:
    """What makes an event the same event across monitor restarts (inferred times left out)."""
    data = record.get("data") or {}
    t = None if data.get("t_inferred") else round(float(record["t"]), 3)
    raw = json.dumps([record.get("source"), record.get("kind"), record.get("summary"), t], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class Live:
    """Polls the sources on a clock and keeps the output directory current.

    Output directory: ``timeline.jsonl`` (events and alerts as they come),
    ``alerts.jsonl``, ``digest.txt`` (one block per closed period),
    ``status.json`` (rewritten every poll), ``node-samples.jsonl`` (with
    sampling) and ``mirror/`` (node scratch files as consumed). A restart
    continues in the same directory: events and alerts already in
    ``timeline.jsonl`` are not written again (by source, kind, summary and
    exact time; events with an inferred time, and alerts raised by the live
    clock rather than by an event, can repeat).
    """

    def __init__(self, settings: Settings, *, poll: float = 30.0, sample: bool = False,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 sampler: Sampler | None = None, grace: float | None = None) -> None:
        if settings.out is None:
            raise ValueError("live needs an output directory")
        self.settings, self.poll_sec, self.clock, self.sleep = settings, poll, clock, sleep
        self.out = settings.out
        self.out.mkdir(parents=True, exist_ok=True)
        self.monitor = Monitor(settings, live=True, clock=clock)
        self.grace = grace if grace is not None else max(2 * poll, 60.0)
        self.sample = sample
        self.sampler = sampler
        if sample and self.sampler is None:
            run = settings.run
            reader = (lambda: lease_summary(run.lease())) if run is not None else None
            self.sampler = Sampler(settings.sampler["disks"], nvidia_smi=settings.sampler["nvidia_smi"],
                                   lease_reader=reader, clock=clock)
        self.next_sample = 0.0
        self.seen: set[str] = set()
        earlier = []
        for record in Cursor(self.out / "timeline.jsonl").read_all():
            if isinstance(record.get("t"), (int, float)):
                self.seen.add(identity(record))
                earlier.append(record)
        # Rounds and subscription states of an earlier live run in this
        # directory, for the digests' plots.
        self.rounds: list[dict] = round_points(earlier)
        self.usage: list[dict] = usage_points(earlier)
        self.pending: dict[float, list[dict]] = {}
        self.pending_alerts: dict[float, list[dict]] = {}
        self.closed_until: float | None = None
        self.last_status: dict = {}
        self.stopping = False

    def _append(self, name: str, records: list[dict]) -> None:
        if not records:
            return
        with open(self.out / name, "a", encoding="utf-8") as stream:
            for record in records:
                stream.write(json.dumps(record, sort_keys=True, ensure_ascii=False, default=str) + "\n")

    def _bucket(self, t: float) -> float:
        start = period_start(t, self.settings.period, self.settings.utc_offset)
        if self.closed_until is not None and start < self.closed_until:
            start = self.closed_until  # late: goes with the oldest open period
        return start

    def step(self) -> dict:
        now = self.clock()
        if self.sample and self.sampler is not None and now >= self.next_sample:
            self._append(NODE_SAMPLES, [self.sampler.sample()])
            self.next_sample = now + float(self.settings.sampler["interval_sec"])
        events, raised = self.monitor.poll(tick=True)
        fresh, alerts = [], []
        for record in events + raised:
            key = identity(record)
            if key in self.seen:
                continue
            self.seen.add(key)
            (alerts if record.get("source") == "alert" else fresh).append(record)
        self._append("timeline.jsonl", fresh + alerts)
        self._append("alerts.jsonl", alerts)
        for event in fresh:
            self.pending.setdefault(self._bucket(event["t"]), []).append(event)
        if any(e.get("source") == "judge" and e.get("kind") == "submission" for e in fresh):
            self.rounds = sorted(self.rounds + round_points(fresh), key=lambda p: p["t"])
        if any(e.get("source") == "subscription" and e.get("kind") == "usage" for e in fresh):
            self.usage = sorted(self.usage + usage_points(fresh), key=lambda p: p["t"])
        for alert in alerts:
            self.pending_alerts.setdefault(self._bucket(alert["t"]), []).append(alert)
        closed = self.close(now - self.grace)
        self.last_status = {"format": FORMAT, "utc": iso(now), "events": len(fresh), "alerts": len(alerts),
                            "closed_periods": closed, "sources": self.monitor.describe(),
                            "alert_counts": self.monitor.alerts.counts(),
                            "recent_alerts": [a["summary"] for a in self.monitor.alerts.alerts[-10:]],
                            "subscription": self.usage[-1] if self.usage else None}
        tmp = self.out / ".status.json.tmp"
        tmp.write_text(json.dumps(self.monitor.redact(self.last_status), sort_keys=True, default=str) + "\n",
                       encoding="utf-8")
        os.replace(tmp, self.out / "status.json")
        return self.last_status

    def close(self, upto: float, partial: bool = False) -> int:
        """Write the digest of every period that ended before ``upto`` (all, when ``partial``)."""
        period = self.settings.period
        starts = sorted(set(self.pending) | set(self.pending_alerts))
        closed = 0
        gpu_idle = float(self.monitor.alerts.cfg["gpu_idle_util_pct"])
        for start in starts:
            if not partial and start + period > upto:
                break
            text = digest(self.pending.pop(start, []), self.pending_alerts.pop(start, []), start, start + period,
                          offset=self.settings.utc_offset, run=self.settings.run,
                          partial=partial and start + period > upto, gpu_idle_pct=gpu_idle, rounds=self.rounds,
                          usage=self.usage)
            with open(self.out / "digest.txt", "a", encoding="utf-8") as stream:
                stream.write(text + "\n")
            self.closed_until = max(self.closed_until or start + period, start + period)
            closed += 1
        return closed

    def run(self, duration: float | None = None, polls: int | None = None) -> int:
        started = self.clock()
        count = 0
        previous = {}
        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                previous[signum] = signal.signal(signum, self._stop)
            except ValueError:  # not the main thread
                pass
        try:
            while not self.stopping:
                self.step()
                count += 1
                if polls is not None and count >= polls:
                    break
                if duration is not None and self.clock() - started >= duration:
                    break
                self.sleep(self.poll_sec)
        finally:
            self.close(self.clock(), partial=True)
            for signum, handler in previous.items():
                signal.signal(signum, handler)
        return 0

    def _stop(self, _signum, _frame) -> None:
        self.stopping = True


def parse_when(value: str | None) -> float | None:
    if not value:
        return None
    t = parse_time(value)
    if t is None:
        raise ValueError(f"not a time: {value!r} (ISO 8601 or epoch seconds)")
    return t
