"""Token ledger finalization per Judge round (DESIGN 4.4, 4.5, 8.2 item 3).

Inputs, all written outside the candidate's reach:

* the engine ledger directory (``LIGHTNING_TOKEN_LEDGER``): ``identity.jsonl``
  from the API server (``serve.py``: ``{"map": internal id, "id": external
  id}``) and one ``engine-<dp index>-<pid>.jsonl`` per engine core process
  (``accounting.py``: token deltas, finish and cancel lines);
* the tag logs of the ``d153_ledger_tag`` interceptor, one per NEL shard
  (``{"sid", "key", "t"}``; the key ``<sid>.<seq:06d>.<8 hex>`` travels in
  ``X-Request-Id``, so vLLM's external id is ``chatcmpl-<key>``);
* the final trial records (benchmark, item, repeat, session stamped by H3),
  the backend's fault records, and optionally NEL's model traffic rows for
  the report only usage cross check.

Rules:

1. ``settle``: after every shard process exited, wait until ``/metrics``
   shows zero running and zero waiting requests and the ledger files are
   unchanged for 5 s; a 120 s bound turns a stuck ledger into Infrastructure.
2. Tokens per key: the sum over the internal ids mapped to
   ``chatcmpl-<key>``. A key with no mapping was never admitted (for
   example a vLLM 400 for context overflow) and has 0. A turn budget 429
   from NEL's turn counter never gets a key, because the tag interceptor
   runs after the turn counter, and never reaches vLLM.
3. Tokens per session: the sum over its keys.
4. Per trial: the tokens of the session named by the trial's final record.
   Sessions named by no final record belong to attempts NEL retried; they
   are excluded only when the backend recorded a broker or E2B fault for
   that session, else they are added to their benchmark's token sum. A
   fault belongs to a session when it names it or when exactly one H3
   attempt record of the same task can own it by phase and time; faults an
   agent can provoke (relay kills, oversized commands or output, commands
   killed at their timeout) never exclude.
5. Any inconsistency (a partial line, tokens without a mapping, tokens
   after a finish, a request that has tokens but never finished, a key in
   two logs) is Infrastructure: the round gets no reward.

Every failed, timed out, cancelled or orphaned call counts: the engine
sampled those tokens for that session.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping, NamedTuple

IDENTITY_FILE = "identity.jsonl"
ENGINE_FILE_RE = re.compile(r"^engine-(\d+)-(\d+)\.jsonl$")
EXTERNAL_PREFIX = "chatcmpl-"
KEY_RE = re.compile(r"^([0-9a-f]+)\.(\d{6,})\.([0-9a-f]{8})$")
QUIET_SECONDS = 5.0
BOUND_SECONDS = 120.0
POLL_SECONDS = 0.5
CROSS_CHECK_LIMIT = 0.001
FINISH_REASONS = frozenset({"stop", "length", "abort", "error", "repetition"})
# Finish reasons that end in a 200 response (vLLM answers "error" with a 500;
# "abort" has no response), so only these calls enter the usage cross check.
COMPLETED_REASONS = FINISH_REASONS - {"abort", "error"}


class LedgerInfrastructure(RuntimeError):
    """The ledger is stuck or inconsistent: an Infrastructure outcome."""

    outcome = "Infrastructure"


# ---------------------------------------------------------------- reading


def _lines(path: Path) -> list[dict]:
    data = Path(path).read_bytes()
    if data and not data.endswith(b"\n"):
        raise LedgerInfrastructure(f"partial ledger line in {Path(path).name}")
    out = []
    for number, raw in enumerate(data.split(b"\n")[:-1], 1):
        try:
            value = json.loads(raw)
        except ValueError:
            raise LedgerInfrastructure(f"unreadable ledger line {Path(path).name}:{number}") from None
        if not isinstance(value, dict):
            raise LedgerInfrastructure(f"ledger line is not an object {Path(path).name}:{number}")
        out.append(value)
    return out


def _is_count(value) -> bool:
    return type(value) is int and value >= 0


def _is_time(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass
class EngineState:
    identities: dict[str, str] = field(default_factory=dict)       # internal id -> external id
    tokens: dict[str, int] = field(default_factory=dict)           # internal id -> tokens
    finished: set[str] = field(default_factory=set)
    cancelled: set[str] = field(default_factory=set)
    reasons: dict[str, str] = field(default_factory=dict)
    owner: dict[str, str] = field(default_factory=dict)            # internal id -> engine file
    engines: list[dict] = field(default_factory=list)


def read_identity(paths: Iterable[Path], state: EngineState) -> None:
    for path in paths:
        for line in _lines(path):
            if set(line) == {"api"} and isinstance(line["api"], dict):
                continue
            internal, external = line.get("map"), line.get("id")
            if set(line) != {"map", "id"} or not isinstance(internal, str) or not isinstance(external, str):
                raise LedgerInfrastructure(f"invalid identity line in {Path(path).name}")
            known = state.identities.get(internal)
            if known is not None and known != external:
                raise LedgerInfrastructure("one internal request id mapped to two external ids")
            state.identities[internal] = external


def read_engine(paths: Iterable[Path], state: EngineState) -> None:
    for path in paths:
        name = Path(path).name
        for line in _lines(path):
            if set(line) == {"engine"} and isinstance(line["engine"], dict):
                state.engines.append(dict(line["engine"], file=name))
                continue
            rid = line.get("id")
            if not isinstance(rid, str):
                raise LedgerInfrastructure(f"engine line without id in {name}")
            owner = state.owner.setdefault(rid, name)
            if owner != name:
                raise LedgerInfrastructure("one internal request id in two engine ledgers")
            keys = set(line)
            tokens = line.get("tokens", 0)
            if not _is_count(tokens) or type(line.get("finished")) is not bool:
                raise LedgerInfrastructure(f"invalid engine line in {name}")
            if line.get("cancelled"):
                if not keys <= {"id", "tokens", "finished", "cancelled", "status"} or line["finished"] is not True \
                        or line["cancelled"] is not True or not isinstance(line.get("status", ""), str):
                    raise LedgerInfrastructure(f"invalid cancel line in {name}")
            elif line["finished"]:
                if not keys <= {"id", "tokens", "finished", "reason"} or line.get("reason", "stop") not in FINISH_REASONS:
                    raise LedgerInfrastructure(f"invalid finish line in {name}")
            elif keys != {"id", "tokens", "finished"}:
                raise LedgerInfrastructure(f"invalid delta line in {name}")
            if rid in state.finished and tokens:
                raise LedgerInfrastructure("tokens recorded after a request finished")
            state.tokens[rid] = state.tokens.get(rid, 0) + tokens
            if line["finished"]:
                state.finished.add(rid)
                if line.get("cancelled"):
                    state.cancelled.add(rid)
                elif "reason" in line:
                    state.reasons.setdefault(rid, line["reason"])


def ledger_files(ledger_dir: Path) -> tuple[list[Path], list[Path]]:
    """``(identity files, engine files)``; any other entry is Infrastructure."""
    identity, engines = [], []
    for entry in sorted(Path(ledger_dir).iterdir()):
        if entry.name == IDENTITY_FILE and entry.is_file():
            identity.append(entry)
        elif ENGINE_FILE_RE.match(entry.name) and entry.is_file():
            engines.append(entry)
        else:
            raise LedgerInfrastructure(f"unexpected entry in the ledger directory: {entry.name}")
    if not identity or not engines:
        raise LedgerInfrastructure("ledger directory lacks the identity map or engine ledgers")
    return identity, engines


class TagIndex(NamedTuple):
    key_session: dict[str, str]
    session_keys: dict[str, list[str]]
    session_benchmark: dict[str, str]


def read_tag_logs(tag_logs: Mapping[str, Iterable[Path]]) -> TagIndex:
    """``tag_logs``: ``{benchmark: [tag log paths of its shards]}``."""
    key_session: dict[str, str] = {}
    session_keys: dict[str, list[str]] = {}
    session_benchmark: dict[str, str] = {}
    for benchmark, paths in tag_logs.items():
        for path in paths:
            if not Path(path).is_file():
                # A wrong path would make every session look free: fail closed.
                raise LedgerInfrastructure(f"tag log missing: {Path(path).name}")
            for line in _lines(Path(path)):
                sid, key, t = line.get("sid"), line.get("key"), line.get("t")
                match = KEY_RE.match(key) if isinstance(key, str) else None
                if not isinstance(sid, str) or match is None or match.group(1) != sid \
                        or not isinstance(t, (int, float, str)) or isinstance(t, bool):
                    raise LedgerInfrastructure(f"invalid tag line in {Path(path).name}")
                if key in key_session:
                    raise LedgerInfrastructure("a ledger key appears twice in the tag logs")
                if session_benchmark.setdefault(sid, benchmark) != benchmark:
                    raise LedgerInfrastructure("one session appears under two benchmarks")
                key_session[key] = sid
                session_keys.setdefault(sid, []).append(key)
    return TagIndex(key_session, session_keys, session_benchmark)


# ---------------------------------------------------------------- accounting


@dataclass
class Accounting:
    keys: dict[str, int]                 # key -> tokens
    sessions: dict[str, int]             # sid -> tokens
    session_benchmark: dict[str, str]
    key_completed: dict[str, bool]       # key -> every internal id finished with a COMPLETED_REASONS reason
    never_admitted: list[str]            # keys without any internal id
    never_scheduled: int                 # mapped internal ids with no engine line
    untagged_tokens: int                 # tokens of external ids that are no tag key (Judge probes)
    untagged_requests: int
    unmapped_zero: int                   # engine ids with no mapping and 0 tokens
    total_tokens: int
    cancelled_requests: int
    finish_reasons: dict[str, int]
    engines: list[dict]

    def summary(self) -> dict:
        return {
            "keys": len(self.keys), "sessions": len(self.sessions), "tokens": sum(self.sessions.values()),
            "never_admitted": len(self.never_admitted), "never_scheduled": self.never_scheduled,
            "untagged_requests": self.untagged_requests, "untagged_tokens": self.untagged_tokens,
            "unmapped_zero": self.unmapped_zero, "engine_tokens": self.total_tokens,
            "cancelled_requests": self.cancelled_requests, "finish_reasons": dict(self.finish_reasons),
            "engines": len(self.engines),
        }


def account(engine_paths: Iterable[Path], identity_paths: Iterable[Path],
            tag_logs: Mapping[str, Iterable[Path]], max_untagged_requests: int | None = None) -> Accounting:
    """Tokens per key and session; ``max_untagged_requests`` bounds the
    requests that carry no tag key (the Judge's own probe calls)."""
    state = EngineState()
    read_identity(identity_paths, state)
    read_engine(engine_paths, state)
    tags = read_tag_logs(tag_logs)

    for rid, tokens in state.tokens.items():
        if tokens and rid not in state.finished:
            raise LedgerInfrastructure("a request has tokens but never finished")
    unmapped = [rid for rid in state.tokens if rid not in state.identities]
    if any(state.tokens[rid] for rid in unmapped):
        raise LedgerInfrastructure("engine tokens without a request identity")

    by_external: dict[str, list[str]] = {}
    for internal, external in state.identities.items():
        by_external.setdefault(external, []).append(internal)

    keys: dict[str, int] = {}
    completed: dict[str, bool] = {}
    never_admitted = []
    for key in tags.key_session:
        internals = by_external.get(EXTERNAL_PREFIX + key, [])
        if not internals:
            never_admitted.append(key)
        keys[key] = sum(state.tokens.get(rid, 0) for rid in internals)
        completed[key] = bool(internals) and all(
            rid in state.finished and rid not in state.cancelled
            and state.reasons.get(rid, "stop") in COMPLETED_REASONS for rid in internals)

    tagged_externals = {EXTERNAL_PREFIX + key for key in tags.key_session}
    untagged = [ext for ext in by_external if ext not in tagged_externals]
    untagged_tokens = sum(state.tokens.get(rid, 0) for ext in untagged for rid in by_external[ext])
    if max_untagged_requests is not None and len(untagged) > max_untagged_requests:
        raise LedgerInfrastructure(f"{len(untagged)} requests reached vLLM without a ledger key")
    sessions = {sid: sum(keys[k] for k in ks) for sid, ks in tags.session_keys.items()}
    return Accounting(
        keys=keys, sessions=sessions, session_benchmark=dict(tags.session_benchmark), key_completed=completed,
        never_admitted=sorted(never_admitted),
        never_scheduled=sum(1 for rid in state.identities if rid not in state.owner),
        untagged_tokens=untagged_tokens, untagged_requests=len(untagged), unmapped_zero=len(unmapped),
        total_tokens=sum(state.tokens.values()), cancelled_requests=len(state.cancelled),
        finish_reasons=dict(Counter(state.reasons.values())), engines=state.engines)


def finalize(engine_ledgers: Iterable[Path], identity_maps: Iterable[Path], tag_log) -> dict[str, int]:
    """I6: tokens per session. ``tag_log`` is a path, a list of paths or ``{benchmark: [paths]}``."""
    if isinstance(tag_log, Mapping):
        logs = tag_log
    elif isinstance(tag_log, (str, os.PathLike)):
        logs = {"": [Path(tag_log)]}
    else:
        logs = {"": [Path(p) for p in tag_log]}
    return account(engine_ledgers, identity_maps, logs).sessions


# ---------------------------------------------------------------- settling


def _snapshot(paths: Iterable[Path]) -> dict[str, tuple[int, int]]:
    out = {}
    for path in paths:
        try:
            st = os.stat(path)
        except FileNotFoundError:
            continue
        out[str(path)] = (st.st_size, st.st_mtime_ns)
    return out


def _fetch_metrics(url: str) -> str:
    with urllib.request.urlopen(url, timeout=5.0) as reply:
        if reply.status != 200:
            raise OSError(f"/metrics returned {reply.status}")
        return reply.read().decode("utf-8", "replace")


_QUEUE_RE = re.compile(r"^(vllm:num_requests_(?:running|waiting))(?:\{[^}]*\})?\s+(\S+)")


def queue_depth(text: str) -> tuple[float | None, float | None]:
    sums: dict[str, float] = {}
    for line in text.splitlines():
        match = _QUEUE_RE.match(line)
        if match:
            sums[match.group(1)] = sums.get(match.group(1), 0.0) + float(match.group(2))
    return sums.get("vllm:num_requests_running"), sums.get("vllm:num_requests_waiting")


def settle(ledger_dir: Path, metrics_url: str, *, extra_paths: Iterable[Path] = (),
           quiet: float = QUIET_SECONDS, bound: float = BOUND_SECONDS, poll: float = POLL_SECONDS,
           clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
           fetch: Callable[[str], str] = _fetch_metrics) -> dict:
    """Wait for an idle engine and quiet ledger files; Infrastructure after ``bound``."""
    start = clock()
    extra = [Path(p) for p in extra_paths]
    last = None
    quiet_since = start
    reason = "metrics never read"
    polls = 0
    while True:
        polls += 1
        now = clock()
        snap = _snapshot(list(Path(ledger_dir).iterdir()) + extra)
        if snap != last:
            last, quiet_since = snap, now
        try:
            running, waiting = queue_depth(fetch(metrics_url))
        except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError) as error:
            running = waiting = None
            reason = f"metrics unreadable ({type(error).__name__})"
        else:
            if running is None or waiting is None:
                reason = "queue metrics missing"
            elif running or waiting:
                reason = f"engine busy (running {running:g}, waiting {waiting:g})"
            else:
                reason = "ledger files still changing"
                if now - quiet_since >= quiet:
                    return {"seconds": now - start, "polls": polls, "files": len(snap)}
        if now - start >= bound:
            raise LedgerInfrastructure(f"token ledger did not settle within {bound:g} s: {reason}")
        sleep(poll)


# ---------------------------------------------------------------- trials


class FinalTrial(NamedTuple):
    benchmark: str
    item: str
    repeat: int
    session: str | None


@dataclass
class TrialTokens:
    per_trial: dict[tuple[str, str, int], int]
    extra: dict[str, int]                # benchmark -> tokens of unfaulted retried sessions
    excluded: dict[str, int]             # benchmark -> tokens of faulted retried sessions
    excluded_sessions: int
    retried_sessions: int

    def total(self, benchmark: str) -> int:
        return sum(v for (b, _, _), v in self.per_trial.items() if b == benchmark) + self.extra.get(benchmark, 0)

    def trials(self, benchmark: str) -> int:
        return sum(1 for (b, _, _) in self.per_trial if b == benchmark)

    def mean(self, benchmark: str) -> float:
        n = self.trials(benchmark)
        if not n:
            raise LedgerInfrastructure(f"no trials for {benchmark}")
        return self.total(benchmark) / n


# Fault kinds of the backend's ``faults.jsonl`` that are broker or E2B faults
# (an allowlist: a record without a kind, or with any other kind, never
# excludes tokens). Kinds an agent can provoke from inside its sandbox never
# exclude: killing the relay, oversized commands or output, and the client
# side kill of a command that ran past its timeout (``client_kill``). A
# broker quota wait delays an attempt but does not end it, so it never
# excludes either.
EXCLUDING_FAULT_KINDS = frozenset({"start", "env_not_ready", "env_destroy", "exec", "exec_lost"})
# NEL acquires and starts the agent sandbox before ``HarborSolver.solve``
# (``engine/eval_loop.py``), so an agent sandbox that fails to start belongs
# to an attempt that has no H3 record and no tokens. Matching such a fault
# by time would only hand it to an earlier attempt of the same task.
PRE_SOLVE_KINDS = frozenset({"start", "env_not_ready"})
FAULT_WINDOW_SECONDS = 3600.0


@dataclass
class FaultAttribution:
    sessions: set[str]
    direct: int = 0          # faults that named their session
    matched: int = 0         # faults matched to one attempt by task and time
    ambiguous: int = 0       # several attempts could own the fault: nothing excluded
    unattributed: int = 0    # no attempt matched: nothing excluded
    ignored: int = 0         # kinds that never exclude


def faulted_sessions(fault_records: Iterable[Mapping], attempts: Iterable[Mapping] = (),
                     window: float = FAULT_WINDOW_SECONDS) -> FaultAttribution:
    """Sessions with a broker or E2B fault (8.2 item 3).

    Only kinds in ``EXCLUDING_FAULT_KINDS`` count. A fault names its session,
    or it is matched by ``task`` and time ``t`` to the one attempt record
    (H3: ``task``, ``session``, ``t0``, ``t1``) that can own it:

    * a ``verify`` phase fault: ``t1 <= t <= t1 + window`` (the verify
      sandbox is acquired after solve returned);
    * an ``agent`` phase start fault: never (see ``PRE_SOLVE_KINDS``);
    * any other fault: ``t0 <= t <= t1 + window`` (the window covers the
      capture, the release and, for TB2.1, the verify in the same sandbox).

    A fault that matches no attempt or several attempts excludes nothing, so
    the tokens stay counted.
    """
    attempts = [a for a in attempts if isinstance(a.get("session"), str)
                and _is_time(a.get("t0")) and _is_time(a.get("t1"))]
    out = FaultAttribution(set())
    for record in fault_records:
        kind = record.get("kind")
        if kind not in EXCLUDING_FAULT_KINDS:
            out.ignored += 1
            continue
        sid = record.get("session")
        if isinstance(sid, str) and sid:
            out.sessions.add(sid)
            out.direct += 1
            continue
        task, t, phase = record.get("task"), record.get("t"), record.get("phase")
        if task is None or not _is_time(t) or (phase == "agent" and kind in PRE_SOLVE_KINDS):
            out.unattributed += 1
            continue
        start = "t1" if phase == "verify" else "t0"
        owners = {a["session"] for a in attempts
                  if a.get("task") == task and a[start] <= t <= a["t1"] + window}
        if len(owners) == 1:
            out.sessions |= owners
            out.matched += 1
        elif owners:
            out.ambiguous += 1
        else:
            out.unattributed += 1
    return out


def trial_tokens(acc: Accounting, finals: Iterable[FinalTrial], faulted: set[str]) -> TrialTokens:
    per_trial: dict[tuple[str, str, int], int] = {}
    named: set[str] = set()
    for trial in finals:
        ident = (trial.benchmark, trial.item, int(trial.repeat))
        if ident in per_trial:
            raise LedgerInfrastructure("two final records for one trial")
        if not isinstance(trial.session, str) or not trial.session:
            raise LedgerInfrastructure("a final record carries no session")
        if trial.session in named:
            raise LedgerInfrastructure("one session named by two final records")
        bench = acc.session_benchmark.get(trial.session)
        if bench is not None and bench != trial.benchmark:
            raise LedgerInfrastructure("a final session belongs to another benchmark")
        named.add(trial.session)
        per_trial[ident] = acc.sessions.get(trial.session, 0)
    extra: dict[str, int] = {}
    excluded: dict[str, int] = {}
    excluded_sessions = retried = 0
    for sid, tokens in acc.sessions.items():
        if sid in named:
            continue
        retried += 1
        bench = acc.session_benchmark[sid]
        if sid in faulted:
            excluded[bench] = excluded.get(bench, 0) + tokens
            excluded_sessions += 1
        else:
            extra[bench] = extra.get(bench, 0) + tokens
    return TrialTokens(per_trial, extra, excluded, excluded_sessions, retried)


# ---------------------------------------------------------------- usage cross check (report only)


def usage_cross_check(acc: Accounting, traffic_rows: Iterable[Mapping], limit: float = CROSS_CHECK_LIMIT) -> dict:
    """Per session, match completed calls' ledger tokens with ``usage.completion_tokens``.

    Rows are NEL model traffic rows (``session_id``, ``status_code``,
    ``usage``). Within a session the two multisets are intersected; calls
    left unmatched count as mismatches. Report only.
    """
    ledger: dict[str, Counter] = {}
    for key, tokens in acc.keys.items():
        if acc.key_completed.get(key):
            sid = KEY_RE.match(key).group(1)
            ledger.setdefault(sid, Counter())[tokens] += 1
    usage: dict[str, Counter] = {}
    for row in traffic_rows:
        sid = row.get("session_id")
        tokens = (row.get("usage") or {}).get("completion_tokens")
        if row.get("status_code") == 200 and isinstance(sid, str) and _is_count(tokens):
            usage.setdefault(sid, Counter())[tokens] += 1
    calls = sum(sum(c.values()) for c in ledger.values())
    matched = sum(sum((ledger[sid] & usage.get(sid, Counter())).values()) for sid in ledger)
    mismatched = calls - matched
    return {"calls": calls, "matched": matched, "mismatched": mismatched,
            "usage_rows": sum(sum(c.values()) for c in usage.values()),
            "flag": calls > 0 and mismatched > limit * calls}


# ---------------------------------------------------------------- round helper and CLI


def close_round(ledger_dir: Path, metrics_url: str, tag_logs: Mapping[str, Iterable[Path]],
                max_untagged_requests: int | None = None, **settle_kwargs) -> Accounting:
    """``settle`` then ``account`` over the ledger directory and the tag logs."""
    tag_logs = {bench: [Path(p) for p in paths] for bench, paths in tag_logs.items()}
    tag_paths = [p for paths in tag_logs.values() for p in paths]
    settle(Path(ledger_dir), metrics_url, extra_paths=tag_paths, **settle_kwargs)
    identity, engines = ledger_files(Path(ledger_dir))
    return account(engines, identity, tag_logs, max_untagged_requests)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize a d153 token ledger (operator diagnostic).")
    parser.add_argument("--ledger-dir", required=True)
    parser.add_argument("--tag-log", action="append", default=[], help="BENCHMARK=PATH, repeatable")
    args = parser.parse_args(argv)
    logs: dict[str, list[Path]] = {}
    for item in args.tag_log:
        bench, _, path = item.partition("=")
        logs.setdefault(bench, []).append(Path(path))
    identity, engines = ledger_files(Path(args.ledger_dir))
    print(json.dumps(account(engines, identity, logs).summary(), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
