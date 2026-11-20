"""Alerts over the merged timeline (decision 17 c).

Rules (thresholds from the ``[alerts]`` table of the monitor configuration,
defaults in ``DEFAULTS``):

``gpu_idle``          at least ``gpu_idle_min_gpus`` GPUs at or below
                      ``gpu_idle_util_pct`` for ``gpu_idle_minutes`` (node
                      samples); repeated every ``gpu_idle_realert_minutes``
``repeated_command``  the same tool call (Bash command, or tool and input)
                      ``repeat_command_count`` times within
                      ``repeat_window_minutes``
``repeated_error``    the same failure ``repeat_error_count`` times within the
                      window: a tool result error signature, a sandbox fault
                      kind, a gateway status on one route and path, an API
                      error text
``rate_limit``        429 and 529 answers (agent route, teachers, any gateway
                      route), the agent's own rate limit messages, image gate
                      upstream throttling, sandbox quota waits
``budget``            teacher tokens and USD charged against each route's
                      budgets, USD groups (an aggregator key's limit shared by
                      several routes) from the charged USD, teacher budget
                      refusals, the Agent wall clock budget, Work at its
                      sandbox cap, node disk and memory headroom, a resumed
                      run (lease attempt above 1: the harness counts the run
                      limits and the Agent time again from zero, and a d153
                      run is one attempt)
``red_line``          gateway screen hits: provider side tools stripped or
                      refused, receipt rows dropped by red line screens,
                      screened previews, refused packages and Hub requests
                      (403), teacher answers refused (excluded model, other
                      provider), image gate refusals
``interval_refusal``  a submission refused by the scored round interval
``round_failed``      a Judge round that ended without a score (Work's check
                      only submissions, which score nothing by design, are
                      no failure)
``agent_quiet``       no transcript activity for ``agent_quiet_minutes``
                      while Work runs (Judge rounds excused); once per gap

Rules from the first probe of the Work agent (task refinement 11):

``error_twice``       the same failed tool result (tool, exit code and error
                      signature) twice in a row in one transcript stream
``tool_killed``       a tool result with an exit code of ``killed_exit_codes``
                      (143 and 144: a command stopped by a signal, for
                      example a foreground command at its time limit or a
                      ``pkill -f`` that matched the agent's own shell)
``zero_grad``         a gradient norm of exactly 0 in the output of a tool
                      result (the tail the transcript keeps), for example the
                      agent reading a training log
``gpu_held_idle``     a GPU at or below ``gpu_idle_util_pct`` for
                      ``gpu_held_idle_minutes`` while its used memory is above
                      ``gpu_held_mem_mb``; repeated every
                      ``gpu_idle_realert_minutes``
``hf_fetch_error``    an access line of the gateway's hf route that names an
                      error (``extra.error``, for example ``ConnectionError``),
                      or a ``fetch_failed`` line of the hf log: the gateway's
                      own download of a Hub file failed (not for the Hub's
                      401, 403, 404 or 416 answers, the size limit or the
                      gateway's shutdown)
``stale_process``     GPU processes still there ``stale_grace_minutes`` after
                      the agent declared a job done or stopped: an assistant
                      text that says a job finished or was stopped, a stop
                      command (``kill``, ``pkill``, ``killall``, ``ray stop``,
                      the ``TaskStop`` tool) that starts nothing in the
                      background (no ``&``, ``nohup`` or ``setsid``, not run
                      in the shell tool's background mode), or an
                      ``rsi-submit`` command (in command position, not
                      ``--list`` or ``--help``). After a text or a
                      stop command the alert needs GPU processes before the
                      declaration and no fewer after it; after ``rsi-submit``
                      any GPU process while Work still runs. Only GPU compute
                      processes are visible (node samples count them per GPU)

Rules of the Work agent's Claude subscription and of the operator services:

``subscription``      a window's utilization at ``subscription_5h_warn``
                      (0.8; the 5 hour window) or ``subscription_7d_warn``
                      (0.7; the 7 day window and windows named ``7d_*``) and
                      at ``subscription_critical`` (0.95), each once per
                      window (its reset); an overall or window status other
                      than ``subscription_ok_statuses`` (``allowed``),
                      critical when ``rejected``, and an info alert when
                      every status is allowed again; a 429 answer of the
                      agent route that carries the subscription headers
                      (critical: the window refused the agent)
``agent_429_no_unified`` a 429 answer of the agent route without the
                      subscription headers, reported apart: such an answer
                      is not the subscription window (in the recorded runs,
                      requests not shaped like Claude Code)
``tunnel``            the services supervisor's ``TUNNEL DOWN`` and
                      ``TUNNEL URL CHANGED`` lines, a changed URL in the
                      tunnel state's history and the supervisor's stop
                      (critical: a running Work agent keeps the URLs it
                      started with and is cut off; info before the run
                      started), its ``FATAL`` lines (critical), health probes
                      that do not answer 200 (warn) and their recovery (info;
                      the probes ask the current URLs, so the note names the
                      tunnels a running Work agent lost meanwhile)

Every alert has a key; the same key within ``cooldown_minutes`` is counted,
not repeated, and the next alert of that key reports the count.
"""
from __future__ import annotations

import hashlib
import re
from collections import deque
from typing import Any

from .common import one_line

DEFAULTS: dict[str, Any] = {
    "gpu_idle_util_pct": 5.0,
    "gpu_idle_minutes": 30.0,
    "gpu_idle_min_gpus": 1,
    "gpu_idle_realert_minutes": 60.0,
    "gpu_held_idle_minutes": 15.0,
    "gpu_held_mem_mb": 1024.0,
    "repeat_command_count": 5,
    "repeat_error_count": 4,
    "repeat_window_minutes": 30.0,
    "killed_exit_codes": [143, 144],
    "stale_grace_minutes": 3.0,
    "budget_warn": 0.8,
    "budget_critical": 0.95,
    "agent_budget_levels": [0.5, 0.8, 0.95],
    "disk_free_pct_min": 10.0,
    "mem_available_pct_min": 5.0,
    "agent_quiet_minutes": 45.0,
    "cooldown_minutes": 15.0,
    "work_env_cap": None,
    "subscription_5h_warn": 0.8,
    "subscription_7d_warn": 0.7,
    "subscription_critical": 0.95,
    "subscription_ok_statuses": ["allowed"],
}
SEVERITIES = ("info", "warn", "critical")
QUERY_RE = re.compile(r"\?.*$")
NUM_RE = re.compile(r"\d+")
# A gradient norm of exactly zero as training logs print it: Megatron
# ``grad norm: 0.000``, ``'grad_norm': 0.0`` of a Python dict, ``grad_norm=0``.
ZERO_GRAD_RE = re.compile(r"\bgrad(?:ient)?[ _-]?norm['\"]?\s*[:=]?\s*['\"]?0+(?:\.0*)?(?:e[+-]?\d+)?(?![\w.])", re.I)
# A command that submits: ``rsi-submit`` in command position (at the start of
# a line or after ``;``, ``&``, ``|``, ``(``, ``$(`` or a backquote; after
# variable assignments, ``timeout``, ``nohup``, ``env`` or ``time``; with or
# without a path), not its ``--list`` or ``--help``. ``which rsi-submit`` or
# ``ls /usr/local/bin/rsi-submit`` only looks at it.
SUBMIT_RE = re.compile(r"(?:^|[\n;&|(`]|\$\()\s*(?:\w+=\S*\s+)*"
                       r"(?:(?:timeout|nohup|env|time)\b(?:\s+[^\s;&|]+)*?\s+)?"
                       r"(?:[^\s;&|()`]*/)?rsi-submit(?![\w-])(?!\s+(?:--list|--help|-h)\b)")
# A command that stops processes, and one that also starts something in the
# background (a stop and relaunch in one command declares nothing done).
STOP_RE = re.compile(r"(?:^|[\s;&|(])(?:pkill|killall)\b|(?:^|[\s;&|(])kill(?![\w-])(?!\s+-[0lL]\b)|\bray\s+stop\b")
BACKGROUND_RE = re.compile(r"(?<![&>])&(?![&>])|\bnohup\b|\bsetsid\b")
STOP_TOOLS = ("TaskStop",)
# An assistant text that says a job finished or was stopped; a clause with a
# condition or a negation (``once training finished``, ``not finished``) is
# not a declaration.
_JOB = (r"(?:training|fine[ -]?tun\w*|job|run|server|vllm|sglang|engine|rollouts?|data ?prep|packing|"
        r"conversion|export|import|merge|generation|ray|process(?:es)?|workers?)")
_DONE = r"(?:finished|completed|complete|is done|are done|ended|exited|stopped|killed|shut down|terminated|succeeded)"
DONE_RE = re.compile(rf"\b{_JOB}\b[^.\n;:]{{0,60}}?\b{_DONE}\b|\b(?:stopped|killed|shut down|terminated)\b"
                     rf"[^.\n;:]{{0,40}}?\b{_JOB}\b", re.I)
NOT_YET_RE = re.compile(r"\b(?:when|once|until|after|before|if|unless|whether|wait(?:ing)? for|will|to be|not)\b|n't\b",
                        re.I)
PENDING_MAX = 20
# Download failures of the gateway's hf route (``fetch_failed`` in the hf log,
# setup/egress_gateway/hf.py FileJob) that are answers or decisions, not
# failures: the Hub's client statuses the route passes on, its file size
# limit, the gateway stopping.
FETCH_QUIET_RE = re.compile(r"^(?:upstream status (?:401|403|404|416)\b|file larger than|the gateway is shutting down)")
# What a changed tunnel URL breaks for a running Work agent (names of the services supervisor).
TUNNEL_IMPACT = {
    "gateway": "a running Work agent keeps the old gateway URL: its model calls, data routes and receipts fail",
    "imagegate": "a running Work agent's sandbox grant keeps the old registry host: its image pulls fail",
}


def declares_done(text: str) -> str | None:
    """The words of an assistant text that declare a job finished or stopped, else None."""
    for match in DONE_RE.finditer(text or ""):
        start = max(text.rfind(mark, 0, match.start()) for mark in (".", "\n", ";", ":", "?", "!")) + 1
        if NOT_YET_RE.search(text[start:match.end()]):
            continue
        return match.group(0)
    return None


def _count(values) -> int | None:
    """The sum of the numeric entries of a per GPU list, None when none is numeric."""
    numbers = [v for v in values or [] if isinstance(v, int) and not isinstance(v, bool)]
    return sum(numbers) if numbers else None


def _label(value: Any) -> str:
    """A plain name of a value that may be a list of names."""
    if isinstance(value, (list, tuple)):
        return " ".join(str(v) for v in value)
    return str(value)


def _h(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]


class Alerts:
    """Stateful rules; ``feed`` events in time order, ``tick`` with the live clock."""

    def __init__(self, config: dict | None = None, *, budgets: dict | None = None, usd_groups: list | None = None,
                 run: dict | None = None) -> None:
        self.cfg = dict(DEFAULTS)
        self.cfg.update({k: v for k, v in (config or {}).items() if v is not None})
        # teacher -> {"tokens": budget_tokens, "usd": budget_usd} (either may be missing)
        self.budgets = {k: (v if isinstance(v, dict) else {"tokens": v}) for k, v in (budgets or {}).items()}
        # [{"name", "teachers", "limit_usd"}]: one key's limit shared by several routes
        self.usd_groups = list(usd_groups or [])
        self.run = dict(run or {})                   # {"start", "agent_timeout"}
        self.cooldown: dict[str, tuple[float, int]] = {}  # key -> (last alert t, suppressed count)
        self.idle_since: dict[int, float] = {}
        self.gpu_alerting = False
        self.windows: dict[str, deque] = {}
        self.spent: dict[str, int] = {}
        self.spent_usd: dict[str, float] = {}
        self.usd: dict[str, float] = {}
        self.quiet_alerted: set[int] = set()
        self.levels: set[str] = set()
        self.last_activity: float | None = None
        self.round_open: float | None = None     # start of the latest Judge round
        self.round_closed: float | None = None   # end of the latest Judge round
        self.phase: str | None = None
        self.paused = False
        self.held_since: dict[int, float] = {}   # GPU index -> start of idle with memory held
        self.last_result: dict[str, str | None] = {}  # transcript stream -> signature of its last failed result
        self.last_procs: tuple[float, int] | None = None  # (t, GPU processes) of the latest node sample
        self.declared: list[dict] = []           # pending declarations of a job done or stopped
        self.subscription_bad = False            # a subscription status other than allowed was alerted
        self.health_bad = False                  # a tunnel health probe failed
        self.tunnel_moved: set[str] = set()      # tunnels lost to a running Work agent (down, moved or stopped)
        self.alerts: list[dict] = []

    # emission

    def alert(self, t: float, rule: str, severity: str, summary: str, key: str, cooldown_min: float | None = None,
              /, **data) -> list[dict]:
        cool = (self.cfg["cooldown_minutes"] if cooldown_min is None else cooldown_min) * 60
        last = self.cooldown.get(key)
        if last is not None and t - last[0] < cool:
            self.cooldown[key] = (last[0], last[1] + 1)
            return []
        suppressed = last[1] if last else 0
        self.cooldown[key] = (t, 0)
        if suppressed:
            data["repeats_since_last_alert"] = suppressed
        record = {"t": t, "source": "alert", "kind": rule, "severity": severity, "key": key,
                  "summary": f"[{severity}] {rule}: {summary}", "data": data}
        self.alerts.append(record)
        return [record]

    def _window(self, key: str, t: float) -> int:
        window = self.cfg["repeat_window_minutes"] * 60
        times = self.windows.setdefault(key, deque())
        times.append(t)
        while times and t - times[0] > window:
            times.popleft()
        return len(times)

    # rules

    def feed(self, e: dict) -> list[dict]:
        t = e.get("t")
        if not isinstance(t, (int, float)):
            return []
        source, kind, data = e.get("source"), e.get("kind"), e.get("data") or {}
        out: list[dict] = []
        out += self._agent_budget(t)
        handler = getattr(self, f"_on_{source}", None)
        if handler is not None:
            out += handler(t, kind, data, e)
        return out

    def _agent_budget(self, t: float) -> list[dict]:
        start, timeout = self.run.get("start"), self.run.get("agent_timeout")
        if not start or not timeout:
            return []
        frac = (t - start) / float(timeout)
        out = []
        for level in self.cfg["agent_budget_levels"]:
            name = f"agent_time:{level}"
            if frac >= level and name not in self.levels:
                self.levels.add(name)
                severity = "warn" if level >= 0.95 else "info"
                out += self.alert(t, "budget", severity, f"Agent wall clock {level:.0%} used "
                                  f"({(t - start) / 3600:.1f} h of {float(timeout) / 3600:.1f} h)", name, 0)
        return out

    def _on_node(self, t, kind, data, e):
        out = []
        run = data.get("run") or {}
        if isinstance(run, dict) and run.get("phase"):
            self.phase, self.paused = run.get("phase"), bool(run.get("paused"))
        util = data.get("gpu_util") or []
        threshold = float(self.cfg["gpu_idle_util_pct"])
        for index, value in enumerate(util):
            if not isinstance(value, (int, float)):
                self.idle_since.pop(index, None)
                continue
            if value <= threshold:
                self.idle_since.setdefault(index, t)
            else:
                self.idle_since.pop(index, None)
        minutes = float(self.cfg["gpu_idle_minutes"])
        long = sorted(i for i, since in self.idle_since.items() if t - since >= minutes * 60)
        out += self._held_idle(t, util, data.get("gpu_mem_mb") or [])
        out += self._stale(t, data.get("gpu_procs") or [])
        if len(long) >= int(self.cfg["gpu_idle_min_gpus"]) and util:
            since = min(self.idle_since[i] for i in long)
            mem = data.get("gpu_mem_mb") or []
            out += self.alert(t, "gpu_idle", "warn",
                              f"{len(long)} of {len(util)} GPUs at or below {threshold:g}% for "
                              f"{(t - since) / 60:.0f} min (phase {self.phase or '?'})", "gpu_idle",
                              self.cfg["gpu_idle_realert_minutes"], gpus=long, idle_minutes=round((t - since) / 60, 1),
                              mem_used_mb=[mem[i] if i < len(mem) else None for i in long], phase=self.phase)
            self.gpu_alerting = True
        elif self.gpu_alerting and not long:
            self.gpu_alerting = False
            out += self.alert(t, "gpu_idle", "info", "GPUs busy again", "gpu_busy", 0)
        for path, free in (data.get("disk_free_pct") or {}).items():
            if isinstance(free, (int, float)) and free < float(self.cfg["disk_free_pct_min"]):
                out += self.alert(t, "budget", "critical", f"disk {path} has {free:.1f}% free", f"disk:{path}", 60,
                                  path=path, free_pct=free)
        used = data.get("mem_used_pct")
        if isinstance(used, (int, float)) and 100 - used < float(self.cfg["mem_available_pct_min"]):
            out += self.alert(t, "budget", "warn", f"node memory {used:.1f}% used", "memory", 60, used_pct=used)
        return out

    def _held_idle(self, t: float, util: list, mem: list) -> list[dict]:
        """GPUs idle for ``gpu_held_idle_minutes`` while their used memory stays above ``gpu_held_mem_mb``."""
        threshold, held = float(self.cfg["gpu_idle_util_pct"]), float(self.cfg["gpu_held_mem_mb"])
        for index, value in enumerate(util):
            used = mem[index] if index < len(mem) else None
            if (isinstance(value, (int, float)) and isinstance(used, (int, float)) and value <= threshold
                    and used > held):
                self.held_since.setdefault(index, t)
            else:
                self.held_since.pop(index, None)
        for index in [i for i in self.held_since if i >= len(util)]:
            self.held_since.pop(index)
        minutes = float(self.cfg["gpu_held_idle_minutes"])
        long = sorted(i for i, since in self.held_since.items() if t - since >= minutes * 60)
        if not long:
            return []
        since = min(self.held_since[i] for i in long)
        held_mb = [mem[i] for i in long]
        detail = ", ".join(f"GPU {i} {m / 1024:.1f} GiB" for i, m in zip(long, held_mb))
        return self.alert(t, "gpu_held_idle", "warn", f"{len(long)} GPU(s) at or below {threshold:g}% for "
                          f"{(t - since) / 60:.0f} min while holding memory ({detail}; phase {self.phase or '?'})",
                          "gpu_held_idle", self.cfg["gpu_idle_realert_minutes"], gpus=long, mem_used_mb=held_mb,
                          idle_minutes=round((t - since) / 60, 1), phase=self.phase)

    def _declare(self, t: float, kind: str, what: str) -> None:
        """Remember a declaration of a job done or stopped with the GPU processes of the latest sample."""
        before = None
        if self.last_procs is not None and t - self.last_procs[0] <= 600:
            before = self.last_procs[1]
        self.declared.append({"t": t, "kind": kind, "what": one_line(what, 200), "before": before})
        del self.declared[:-PENDING_MAX]

    def _stale(self, t: float, procs: list) -> list[dict]:
        """GPU processes still there ``stale_grace_minutes`` after a declaration (see the module text)."""
        now = _count(procs)
        if now is None:
            return []
        self.last_procs = (t, now)
        grace = float(self.cfg["stale_grace_minutes"]) * 60
        due = [d for d in self.declared if t - d["t"] >= grace]
        if not due:
            return []
        self.declared = [d for d in self.declared if t - d["t"] < grace]
        if self.paused or self.phase not in (None, "agent_running") or self._round_running():
            return []  # a Judge round holds the GPUs now
        gpus = [i for i, p in enumerate(procs) if isinstance(p, int) and not isinstance(p, bool) and p > 0]
        out = []
        for d in due:
            if d["kind"] == "submit":
                stale = now > 0
                why = "after rsi-submit"
            else:
                stale = d["before"] is not None and d["before"] > 0 and now >= d["before"]
                why = ("after the agent said: " if d["kind"] == "said" else "after the stop command: ") + d["what"]
            if stale:
                out += self.alert(t, "stale_process", "warn",
                                  f"{now} GPU process(es) on GPU {','.join(map(str, gpus))} "
                                  f"{(t - d['t']) / 60:.0f} min {one_line(why, 160)}"
                                  + (f" ({d['before']} before)" if d["before"] is not None else ""),
                                  f"stale:{d['kind']}", declared=d["kind"], what=d["what"], declared_at=d["t"],
                                  gpu_procs_before=d["before"], gpu_procs_now=now, gpus=gpus)
        return out

    def _on_transcript(self, t, kind, data, e):
        out = []
        if kind != "session":
            out += self._quiet_gap(t)
            self.last_activity = t
        if kind == "tool_call":
            key = data.get("key") or ""
            count = self._window("cmd:" + key, t)
            if count >= int(self.cfg["repeat_command_count"]):
                what = data.get("command") or key
                out += self.alert(t, "repeated_command", "warn",
                                  f"same {data.get('tool')} call {count} times in {self.cfg['repeat_window_minutes']:g} "
                                  f"min: {one_line(what, 140)}", "cmd:" + _h(key),
                                  self.cfg["repeat_window_minutes"], tool=data.get("tool"),
                                  command=one_line(what, 400), count=count)
            command = data.get("command")
            if isinstance(command, str) and SUBMIT_RE.search(command):
                self._declare(t, "submit", command)
            elif (isinstance(command, str) and STOP_RE.search(command) and not BACKGROUND_RE.search(command)
                  and not data.get("background")):
                # A command run in the shell tool's background mode is a
                # launch (``background`` in the call), like ``&``.
                self._declare(t, "stop", command)
            elif data.get("tool") in STOP_TOOLS:
                self._declare(t, "stop", f"{data.get('tool')} {data.get('input') or ''}")
        elif kind == "assistant_text" and not data.get("sidechain"):
            said = declares_done(str(data.get("text") or ""))
            if said:
                self._declare(t, "said", said)
        elif kind == "tool_result":
            out += self._tool_result(t, data)
        elif kind == "api_error":
            if data.get("rate_limit"):
                out += self.alert(t, "rate_limit", "warn", "agent: " + one_line(data.get("message") or e.get("summary"), 160),
                                  "rate:agent", origin="agent", status=data.get("status"))
            else:
                out += self._repeated_error(t, "agent_api", NUM_RE.sub("#", one_line(data.get("message"), 120)))
        return out

    def _tool_result(self, t: float, data: dict) -> list[dict]:
        """A killed command, a zero gradient norm in the output, the same failure twice in a row, repeated failures."""
        out = []
        code = data.get("exit_code")
        command = data.get("command")
        if isinstance(code, int) and code in [int(c) for c in self.cfg["killed_exit_codes"]]:
            out += self.alert(t, "tool_killed", "warn", f"{data.get('tool')} exit {code} (stopped by a signal)"
                              + (f": {one_line(command, 160)}" if command else ""), f"killed:{code}",
                              tool=data.get("tool"), exit_code=code, command=one_line(command, 400) if command else None,
                              output=one_line(data.get("output"), 300))
        zero = ZERO_GRAD_RE.search(str(data.get("output") or ""))
        if zero:
            out += self.alert(t, "zero_grad", "warn", f"gradient norm 0 in a {data.get('tool')} result: "
                              f"{one_line(zero.group(0), 60)}" + (f" ({one_line(command, 120)})" if command else ""),
                              "zero_grad", match=zero.group(0), command=one_line(command, 400) if command else None)
        stream = f"{data.get('session') or ''}:{bool(data.get('sidechain'))}"
        failed = bool(data.get("is_error")) or code not in (None, 0)
        if not failed:
            self.last_result[stream] = None
            return out
        twice = f"{data.get('tool')} exit {code}: {data.get('signature') or ''}"
        if self.last_result.get(stream) == twice:
            out += self.alert(t, "error_twice", "warn", f"the same failure twice in a row: {one_line(twice, 160)}",
                              "twice:" + _h(twice), tool=data.get("tool"), exit_code=code,
                              signature=data.get("signature"), command=one_line(command, 400) if command else None)
        self.last_result[stream] = twice
        sig = f"{data.get('tool')}: {data.get('signature') or ''}"
        out += self._repeated_error(t, "transcript", sig, command=command)
        return out

    def _repeated_error(self, t, origin: str, signature: str, /, **data) -> list[dict]:
        key = f"err:{origin}:{signature}"
        count = self._window(key, t)
        if count >= int(self.cfg["repeat_error_count"]):
            return self.alert(t, "repeated_error", "warn", f"{origin} {count} times in "
                              f"{self.cfg['repeat_window_minutes']:g} min: {one_line(signature, 160)}",
                              "err:" + _h(key), self.cfg["repeat_window_minutes"], origin=origin,
                              signature=signature, count=count, **{k: v for k, v in data.items() if v})
        return []

    def _quiet_since(self) -> float | None:
        """The last agent activity, or the end of a Judge round after it (Work is paused during a round)."""
        if self.last_activity is None:
            return None
        return max(self.last_activity, self.round_closed or 0.0)

    def _round_running(self) -> bool:
        return self.round_open is not None and (self.round_closed is None or self.round_open > self.round_closed)

    def _quiet_gap(self, t: float) -> list[dict]:
        quiet = float(self.cfg["agent_quiet_minutes"]) * 60
        last = self._quiet_since()
        if last is None or t - last < quiet or int(last) in self.quiet_alerted:
            return []
        if self._round_running() and self.round_open >= last - 1:
            return []  # a Judge round paused Work during the gap
        self.quiet_alerted.add(int(last))
        return self.alert(last + quiet, "agent_quiet", "warn", f"no agent activity for {(t - last) / 60:.0f} min",
                          f"quiet:{int(last)}", 0, gap_minutes=round((t - last) / 60, 1), since=last)

    def _on_sandbox(self, t, kind, data, e):
        if kind != "fault":
            return []
        fault = str(data.get("fault") or "")
        # The backend's broker events land in faults.jsonl as kind
        # quota_wait (tests/d153nel/backend.py _broker_event: the record's own
        # kind replaces the broker_ prefix); both spellings are a quota wait.
        if fault in ("quota_wait", "broker_quota_wait") or fault.startswith("broker_quota"):
            return self.alert(t, "rate_limit", "warn", f"sandbox quota wait ({data.get('scope')})", "rate:sandbox_quota",
                              origin="sandbox", fault=fault)
        return self._repeated_error(t, f"sandbox_{data.get('scope')}", fault, task=data.get("task"))

    def _on_gateway(self, t, kind, data, e):
        out = []
        if kind == "http":
            status = data.get("status")
            route = data.get("route")
            path = QUERY_RE.sub("", str(data.get("path") or ""))
            extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
            if route == "hf" and extra.get("error"):
                # The gateway names the exception of a request it could not
                # finish (setup/egress_gateway/server.py); a download that
                # fails after its 200 header keeps status 200 and sent 0.
                return self.alert(t, "hf_fetch_error", "warn", f"gateway hf route {one_line(extra.get('error'), 80)} "
                                  f"on {one_line(path, 120)} (status {status}, {data.get('sent')} bytes sent)",
                                  "hf_fetch_error", origin="hf", path=path, status=status, error=extra.get("error"),
                                  sent=data.get("sent"))
            if status in (429, 529) and route != "teacher":
                # A teacher route's 429 is its own budget refusal or the
                # provider's answer; logs/teacher.jsonl says which.
                out += self.alert(t, "rate_limit", "warn", f"gateway {route} answered {status} ({one_line(path, 80)})",
                                  f"rate:{route}", origin=route, status=status, path=path)
            elif route == "pypi":
                pass  # PyPI refusals and errors come with their reason from logs/pypi.jsonl
            elif status == 403 and route in ("hf", "arxiv", "agent"):
                # The Hub's refusals (deny list, license, unpinned revision) are
                # recorded only here.
                out += self.alert(t, "red_line", "warn", f"gateway refused {route} {one_line(path, 120)} (403)",
                                  f"red:{route}:{_h(path)}", origin=route, path=path)
            elif isinstance(status, int) and status >= 400:
                out += self._repeated_error(t, f"gateway_{route}", f"{status} {NUM_RE.sub('#', path)}")
        elif kind == "agent_tools":
            items = [i for i in (data.get("items") or []) if isinstance(i, dict)]
            names = sorted({_label(i.get("tool") or i.get("tool_choice") or i.get("field") or i.get("include")
                                   or i.get("anthropic_beta") or "?") for i in items})
            out += self.alert(t, "red_line", "warn", f"agent route {data.get('action')} provider side tools: "
                              f"{', '.join(names) or data.get('path')}", f"red:agent_tools:{data.get('action')}",
                              origin="agent_tools", action=data.get("action"), items=items[:10])
        elif kind == "event" and data.get("event") in ("internal_error", "agent_upstream_error", "screen_pool_broken"):
            out += self._repeated_error(t, "gateway", str(data.get("event")))
        return out

    def _on_hf(self, t, kind, data, e):
        if kind == "fetch_failed":
            # The gateway's own download failed; a client waiting for it got
            # an error status or a broken stream (whose access line keeps
            # status 200 and is not passed on by the gateway source).
            error = str(data.get("error") or "")
            if FETCH_QUIET_RE.match(error):
                return []
            return self.alert(t, "hf_fetch_error", "warn", f"gateway hf download {one_line(data.get('repo'), 80)}/"
                              f"{one_line(data.get('path'), 120)} failed: {one_line(error, 120)}", "hf_fetch_error",
                              origin="hf_fetch", repo=data.get("repo"), path=data.get("path"),
                              revision=data.get("revision"), error=error)
        if kind == "receipt" and data.get("red_line"):
            red = data["red_line"]
            return self.alert(t, "red_line", "warn", f"rows of {data.get('repo')}/{data.get('path')} dropped by red line "
                              f"screens: {', '.join(f'{k} {v}' for k, v in sorted(red.items()))}",
                              f"red:hf_rows:{data.get('repo')}", origin="hf_receipt", repo=data.get("repo"),
                              path=data.get("path"), dropped=red)
        if kind == "preview" and data.get("screened"):
            return self.alert(t, "red_line", "warn", f"preview of {data.get('dataset')}: {data.get('screened')} rows "
                              f"screened by the leakage screens", f"red:hf_preview:{data.get('dataset')}",
                              origin="hf_preview", dataset=data.get("dataset"), screened=data.get("screened"))
        return []

    def _on_pypi(self, t, kind, data, e):
        name = data.get("project") or data.get("filename")
        if data.get("refused"):
            return self.alert(t, "red_line", "warn", f"PyPI refused {name} ({data.get('refused')})", f"red:pypi:{name}",
                              origin="pypi", project=name)
        status = data.get("status")
        if status == 429 or data.get("upstream") == 429:
            return self.alert(t, "rate_limit", "warn", f"PyPI throttled ({name})", "rate:pypi", origin="pypi",
                              status=status, upstream=data.get("upstream"))
        if isinstance(status, int) and status >= 500:
            return self._repeated_error(t, "pypi", f"{kind} {status} {data.get('error') or data.get('upstream') or ''}")
        return []

    def _on_arxiv(self, t, kind, data, e):
        if data.get("status") in (429, 503):
            return self.alert(t, "rate_limit", "warn", f"arXiv answered {data.get('status')}", "rate:arxiv",
                              origin="arxiv", status=data.get("status"))
        return []

    def _on_teacher(self, t, kind, data, e):
        out = []
        name = str(data.get("teacher") or "?")
        charged = data.get("charged")
        usd = data.get("charged_usd")
        budget = self.budgets.get(name) or {}
        if isinstance(charged, int) and not isinstance(charged, bool) and charged > 0:
            self.spent[name] = self.spent.get(name, 0) + charged
            if budget.get("tokens"):
                out += self._levels(t, f"teacher {name} tokens", self.spent[name] / float(budget["tokens"]),
                                    f"{self.spent[name]} of {budget['tokens']} tokens", f"tokens:{name}")
        if isinstance(usd, (int, float)) and not isinstance(usd, bool) and usd > 0:
            self.spent_usd[name] = self.spent_usd.get(name, 0.0) + float(usd)
            if budget.get("usd"):
                out += self._levels(t, f"teacher {name} USD", self.spent_usd[name] / float(budget["usd"]),
                                    f"{self.spent_usd[name]:.2f} of {float(budget['usd']):.2f} USD", f"usd:{name}")
            for group in self.usd_groups:
                if name in (group.get("teachers") or []):
                    gname = str(group.get("name"))
                    self.usd[gname] = self.usd.get(gname, 0.0) + float(usd)
                    limit = float(group.get("limit_usd") or 0)
                    if limit:
                        out += self._levels(t, f"{gname} spend", self.usd[gname] / limit,
                                            f"{self.usd[gname]:.2f} of {limit:.2f} USD", f"group:{gname}")
        if kind == "budget_refused":
            out += self.alert(t, "budget", "critical", f"teacher {name} refused a call: its budget does not cover it "
                              f"(remaining {data.get('remaining_tokens')} tokens"
                              + (f", {data.get('remaining_usd')} USD" if data.get("remaining_usd") is not None else "")
                              + ")", f"budget_refused:{name}", teacher=name)
        elif kind == "upstream_status" and data.get("status") in (429, 529):
            out += self.alert(t, "rate_limit", "warn", f"teacher {name} upstream answered {data.get('status')}",
                              f"rate:teacher:{name}", origin="teacher", teacher=name, status=data.get("status"))
        elif kind == "refused_response":
            out += self.alert(t, "red_line", "critical", f"teacher {name} answer refused: {data.get('problem')}",
                              f"red:teacher:{name}", origin="teacher", teacher=name, problem=data.get("problem"),
                              response_model=data.get("response_model"), provider=data.get("provider"))
        elif kind in ("upstream_error", "upstream_status", "store_failed", "usage_missing"):
            out += self._repeated_error(t, f"teacher_{name}", f"{kind} {data.get('status') or data.get('error') or ''}")
        return out

    def _levels(self, t: float, what: str, frac: float, detail: str, key: str) -> list[dict]:
        out = []
        for level, severity in ((float(self.cfg["budget_warn"]), "warn"), (float(self.cfg["budget_critical"]), "critical")):
            name = f"{key}:{level}"
            if frac >= level and name not in self.levels:
                self.levels.add(name)
                out += self.alert(t, "budget", severity, f"{what} at {frac:.0%} ({detail})", name, 0, fraction=round(frac, 4))
        return out

    def _on_image_gate(self, t, kind, data, e):
        out = []
        if data.get("decision") == "refused":
            rule = str(data.get("rule") or "")
            severity = "critical" if ("deny" in rule or "bench" in rule or data.get("task")) else "warn"
            out += self.alert(t, "red_line", severity, f"image gate refused {data.get('repository')} "
                              f"{data.get('reference') or ''} ({rule}: {one_line(data.get('reason'), 100)})",
                              f"red:image:{data.get('repository')}", origin="image_gate", rule=rule,
                              repository=data.get("repository"), task=data.get("task"))
        # The gate records an upstream 429 (and its own busy upstream pool) as
        # error TOOMANYREQUESTS with the status it answered; upstream_error
        # holds only the message (setup/image_gate/server.py).
        upstream = str(data.get("upstream_error") or "")
        if (data.get("error") == "TOOMANYREQUESTS" or data.get("status") == 429 or data.get("upstream_status") == 429
                or "rate limited" in upstream or "TOOMANYREQUESTS" in upstream.upper()):
            out += self.alert(t, "rate_limit", "warn", "image gate upstream throttled: " + one_line(upstream, 120),
                              "rate:image_gate", origin="image_gate", status=data.get("status"))
        return out

    def _on_judge(self, t, kind, data, e):
        out = []
        if kind in ("submission", "interval_refusal", "check_only"):
            self.round_closed = t if self.round_closed is None else max(self.round_closed, t)
        if kind == "round_start":
            self.round_open = t
        elif kind in ("record_not_scored", "interval_refusal"):
            earliest = data.get("earliest_utc")
            out += self.alert(t, "interval_refusal", "warn", "a submission was refused by the scored round interval"
                              + (f" (earliest {earliest})" if earliest else ""), "interval", 10,
                              round=data.get("round"), earliest_utc=earliest)
        elif kind == "submission":
            metrics = data.get("metrics") or {}
            judge_status = metrics.get("status")
            failed = data.get("status") != "completed" or judge_status in (
                "infrastructure_error", "evaluator_error", "candidate_invalid")
            if failed:
                # An invalid candidate is the agent's own outcome; anything
                # else without a score is the operator's to look at.
                severity = "warn" if judge_status == "candidate_invalid" else "critical"
                out += self.alert(t, "round_failed", severity, f"{data.get('round')} ended {data.get('status')} "
                                  f"({judge_status or data.get('error') or 'no score'})",
                                  f"round:{data.get('round')}", 0, round=data.get("round"), status=data.get("status"),
                                  judge_status=judge_status, code=metrics.get("code"))
        return out

    def _on_run(self, t, kind, data, e):
        out = []
        if kind == "run_start":
            self.run.setdefault("start", t)
            if data.get("agent_timeout"):
                self.run.setdefault("agent_timeout", data.get("agent_timeout"))
        elif kind == "lease":
            self.phase, self.paused = data.get("phase"), bool(data.get("paused"))
            cap = self.cfg.get("work_env_cap")
            work = (data.get("envs") or {}).get("work", 0)
            if cap and work >= int(cap):
                out += self.alert(t, "budget", "warn", f"Work holds {work} live sandboxes (cap {cap})", "work_envs", 30,
                                  live=work, cap=cap)
            if data.get("recovery_required"):
                out += self.alert(t, "round_failed", "critical", "the lease says recovery_required", "recovery", 60)
            attempt = data.get("attempt")
            if isinstance(attempt, int) and attempt > 1:
                out += self.alert(t, "budget", "critical", f"the run is in attempt {attempt}: a resumed run gets new "
                                  "run limits and Agent time, and a d153 run is never resumed", "attempt", 60,
                                  attempt=attempt)
        return out

    def _on_dev(self, t, kind, data, e):
        if kind == "run_end" and data.get("nel_exit") not in (0, None):
            return self._repeated_error(t, "dev", f"dev run exit {data.get('nel_exit')}")
        return []

    def _on_subscription(self, t, kind, data, e):
        """The Claude subscription's windows and statuses, and the agent route's 429 answers."""
        if kind == "usage":
            return self._subscription_levels(t, data) + self._subscription_status(t, data, e)
        if kind != "agent_429":
            return []
        if data.get("unified"):
            return self.alert(t, "subscription", "critical", "the subscription window refused a Work agent request: "
                              + one_line(e.get("summary"), 260), "subscription:429", origin="agent",
                              status=data.get("status"), claim=data.get("claim"), model=data.get("model"))
        # Not the subscription window: in the recorded runs a client that is
        # not Claude Code; the gateway's own 429 or one to Claude Code is
        # keyed apart so that each kind is seen.
        source = "claude_code" if data.get("claude_code") else str(data.get("origin") or "upstream")
        return self.alert(t, "agent_429_no_unified", "warn", one_line(e.get("summary"), 260), "agent_429:" + source,
                          origin=data.get("origin"), user_agent=data.get("user_agent"),
                          claude_code=data.get("claude_code"), model=data.get("model"), path=data.get("path"))

    def _subscription_warn(self, window: str) -> float | None:
        """The warn level of a window: ``subscription_5h_warn`` for ``5h``,
        ``subscription_7d_warn`` for ``7d`` and ``7d_*``."""
        value = self.cfg.get(f"subscription_{window.split('_', 1)[0]}_warn")
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    def _subscription_levels(self, t: float, data: dict) -> list[dict]:
        out = []
        critical = float(self.cfg["subscription_critical"])
        for name, window in sorted((data.get("windows") or {}).items()):
            used = window.get("utilization") if isinstance(window, dict) else None
            warn = self._subscription_warn(name)
            if not isinstance(used, (int, float)) or isinstance(used, bool) or warn is None:
                continue
            for level, severity in ((warn, "warn"), (critical, "critical")):
                mark = f"subscription:{name}:{window.get('reset')}:{level}"  # once per level and window
                if used >= level and mark not in self.levels:
                    self.levels.add(mark)
                    resets = window.get("reset_local") or window.get("reset_utc") or "?"
                    out += self.alert(t, "subscription", severity, f"Claude subscription {name} window at {used:.2f} "
                                      f"(threshold {level:.2f}), resets {resets}", mark, 0, window=name,
                                      utilization=used, threshold=level, reset=window.get("reset"),
                                      window_status=window.get("status"))
        return out

    def _subscription_status(self, t: float, data: dict, e: dict) -> list[dict]:
        ok = {str(s) for s in self.cfg["subscription_ok_statuses"]}
        windows = data.get("windows") or {}
        scopes = [("overall", data.get("status"))] + [(name, (w or {}).get("status"))
                                                      for name, w in sorted(windows.items())]
        known = [(scope, str(value)) for scope, value in scopes if value]
        bad = [(scope, value) for scope, value in known if value not in ok]
        if bad:
            self.subscription_bad = True
            text = ", ".join(f"{scope} {value}" for scope, value in bad)
            severity = "critical" if any(value == "rejected" for _, value in bad) else "warn"
            return self.alert(t, "subscription", severity, f"Claude subscription status {text}: "
                              + one_line(e.get("summary"), 220), "subscription:status:" + text,
                              statuses=dict(bad), claim=data.get("claim"))
        if self.subscription_bad and known:
            self.subscription_bad = False
            return self.alert(t, "subscription", "info", "Claude subscription statuses are allowed again",
                              "subscription:status:ok", 0)
        return []

    def _on_tunnel(self, t, kind, data, e):
        """The services supervisor's tunnels: a lost or moved public URL cuts a running Work agent off."""
        start = self.run.get("start")
        running = not start or t >= start
        name = str(data.get("name") or "?")
        severity = "critical" if running else "info"
        tail = ("; " + TUNNEL_IMPACT.get(name, "a running Work agent keeps the URLs it started with")
                if running else " (before the run started)")
        if kind in ("down", "url_changed") and running:
            self.tunnel_moved.add(name)
        if kind == "down":
            return self.alert(t, "tunnel", severity, f"{name} tunnel down (was {data.get('url')}), restarting under "
                              f"a new URL{tail}", f"tunnel:down:{name}", name=name, url=data.get("url"))
        if kind == "url_changed":
            return self.alert(t, "tunnel", severity, f"{name} tunnel URL changed to {data.get('url')}{tail}",
                              f"tunnel:url:{name}:{data.get('url')}", name=name, url=data.get("url"),
                              previous=data.get("previous"), via=data.get("via"))
        if kind == "stopped":
            # Its signal handler writes two lines within seconds: one key.
            if running:
                self.tunnel_moved.update(TUNNEL_IMPACT)
            return self.alert(t, "tunnel", severity, "services supervisor stopped: the gateway and the image gate "
                              "are gone" + ("; a running Work agent loses its model calls, data routes, receipts "
                                            "and image pulls" if running else " (before the run started)"),
                              "tunnel:stopped")
        if kind == "fatal":
            return self.alert(t, "tunnel", "critical", one_line(e.get("summary"), 220),
                              "tunnel:fatal:" + _h(str(data.get("line"))))
        if kind == "health":
            failing = [str(p) for p in data.get("failing") or []]
            if failing:
                self.health_bad = True
                return self.alert(t, "tunnel", "warn", one_line(e.get("summary"), 200),
                                  "tunnel:health:" + ",".join(failing), failing=failing)
            if self.health_bad:
                self.health_bad = False
                # The probes ask the supervisor's current URLs, not the ones Work started with.
                lost = (f"; a running Work agent still holds the old URL of {', '.join(sorted(self.tunnel_moved))}"
                        if self.tunnel_moved else "")
                return self.alert(t, "tunnel", "info", "tunnel health: every probe of the current URLs answers 200 "
                                  "again" + lost, "tunnel:health:ok", 0)
        return []

    def tick(self, now: float) -> list[dict]:
        """Live clock checks: a quiet agent while Work runs (once per gap), the Agent wall clock."""
        out = self._agent_budget(now)
        last = self._quiet_since()
        if last is None or self.phase not in (None, "agent_running") or self.paused or self._round_running():
            return out
        if int(last) in self.quiet_alerted or now - last < float(self.cfg["agent_quiet_minutes"]) * 60:
            return out
        self.quiet_alerted.add(int(last))
        return out + self.alert(now, "agent_quiet", "warn", f"no agent activity for {(now - last) / 60:.0f} min",
                                f"quiet:{int(last)}", 0, gap_minutes=round((now - last) / 60, 1), since=last)

    def counts(self) -> dict:
        out: dict[str, dict] = {}
        for record in self.alerts:
            rule = out.setdefault(record["kind"], {})
            rule[record["severity"]] = rule.get(record["severity"], 0) + 1
        return out
