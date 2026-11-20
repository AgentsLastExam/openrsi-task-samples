#!/usr/bin/env python3
"""A local ledger of the Daytona sandboxes the d153 operator tools created
(decision 2 of V3_PLAN.md: Daytona replaces E2B), for keys that cannot list
them.

Why. The organization's key of 2026-10-30 had the permission
``write:sandboxes`` only (VERIFIED, measured by the operator on 2026-10-30):
a listing returned no items while its sandboxes ran, a get by id worked, a
delete was refused (403), and a stop worked (an ephemeral sandbox, auto
delete interval 0, is gone right after its stop). Its replacement of
2026-11-04 deletes and lists (MEASURED 2026-11-04, V3_PLAN.md, "Sandboxes
on Daytona"), and ``daytona_egress.py`` asserts that at every launch. The
ledger stays: a later rotation could drop delete or list again, and then
the operator tools (``setup/daytona_prewarm.py``, ``setup/daytona_reap.py``)
find their sandboxes again only through this ledger, the run's harness
lease and its run sandbox ledger. The design is the one of the operator's
AutoEnvScaling fork (lineage ``lightning-main``, ``daytona_ledger.py`` at
``b525da5``), cut down to what d153 needs.

What. One JSON object per line, appended, never rewritten except by
``compact``:

    {"v": 1, "event": "create", "time": ISO, "sandbox_id": ID or null, "name": NAME,
     "labels": {...}, "run": rsi_run_id label, "phase": rsi_phase label, "ttl_minutes": N,
     "expires_at": ISO or null, "host": HOST, "pid": PID, "source": TOOL}
    {"v": 1, "event": "end", "time": ISO, "sandbox_id": ID, "name": NAME,
     "outcome": deleted | gone | stopped_and_gone | leftover | running_leftover, "detail": TEXT}

A ``create`` without a sandbox id is written just before the create request
goes out (the name is unique, so a sandbox whose create response was lost is
still found by name); a second ``create`` carries the id once Daytona
returned it. An entry (keyed by name, else by id) is open until an ``end``
with ``deleted``, ``gone`` or ``stopped_and_gone``; ``leftover`` and
``running_leftover`` keep it open (the sandbox still exists).

Where. ``D153_DAYTONA_LEDGER`` (``off`` disables it), else
``$XDG_CACHE_HOME/d153/daytona-ledger.jsonl`` (``~/.cache/d153/...``).

Concurrency. Every write appends whole lines under an exclusive ``flock``
of ``<ledger>.lock`` (reads take a shared lock), so the tools of one host
can write at once. ``flock`` is per host: tools on another host keep their
own ledger. A failed write is reported and never fails the sandbox
operation it records.

Limits (INFERRED, the reason the plan keeps the organization exclusive to
one d153 run): the ledger knows only what this host's tools created. The
harness broker's own sandboxes are found through the run's lease
(``daytona_reap.py --lease``), and sandboxes of other hosts or other users of
the organization are invisible to a key that cannot list.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

LEDGER_ENV = "D153_DAYTONA_LEDGER"
DISABLED = frozenset({"off", "none", "0", "-", "false", "no"})
VERSION = 1
CREATE = "create"
END = "end"
DELETED, GONE, STOPPED_AND_GONE = "deleted", "gone", "stopped_and_gone"
LEFTOVER, RUNNING_LEFTOVER = "leftover", "running_leftover"
# Outcomes after which the sandbox no longer exists (the entry is closed).
CLOSED_OUTCOMES = frozenset({DELETED, GONE, STOPPED_AND_GONE})
OUTCOMES = CLOSED_OUTCOMES | {LEFTOVER, RUNNING_LEFTOVER}
# An entry this long past its TTL is gone whatever a reader's key can see.
EXPIRED_GRACE_S = 3600
# A create without a sandbox id that Daytona does not know by name is closed
# as gone only after this long (its request may still be in flight).
PENDING_GRACE_S = 7200
RUN_LABEL, PHASE_LABEL = "rsi_run_id", "rsi_phase"
_CREATE_FIELDS = ("sandbox_id", "name", "labels", "run", "phase", "ttl_minutes", "expires_at", "host",
                  "pid", "source")


def now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def parse_iso(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def ledger_path(env: Mapping[str, str] | None = None) -> Path | None:
    """The ledger file, or None when it is disabled."""
    env = os.environ if env is None else env
    raw = str(env.get(LEDGER_ENV) or "").strip()
    if raw.lower() in DISABLED and raw:
        return None
    if raw:
        return Path(os.path.expanduser(raw))
    cache = env.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(cache) / "d153" / "daytona-ledger.jsonl"


def fold(records: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """The entries (key -> entry) from the records, in order. An entry has the
    create fields, ``open`` (True until a closing outcome), ``outcome`` and
    ``ended_at``. A closed entry opens again on a later create with a sandbox
    id that never ended under it, or on a create without an id written after
    the end (the name was used again)."""
    entries: dict[str, dict[str, Any]] = {}
    by_id: dict[str, str] = {}
    for rec in records:
        event = rec.get("event")
        if event not in (CREATE, END):
            continue
        sid = rec.get("sandbox_id") or None
        name = rec.get("name") or None
        key = by_id.get(str(sid)) if sid else None
        if key is None and name and f"n:{name}" in entries:
            key = f"n:{name}"
        if key is None:
            key = f"n:{name}" if name else (f"i:{sid}" if sid else None)
        if key is None:
            continue
        entry = entries.get(key)
        if entry is None:
            entry = entries[key] = {"key": key, "sandbox_id": None, "name": name, "labels": {}, "run": None,
                                    "phase": None, "open": True, "outcome": None, "ended_at": None,
                                    "first_time": rec.get("time"), "closed_ids": []}
        if event == CREATE:
            if entry["outcome"] in CLOSED_OUTCOMES and _reopens(rec, entry):
                entry["open"], entry["outcome"], entry["ended_at"] = True, None, None
                entry["first_time"] = rec.get("time")
                if not sid:
                    entry["sandbox_id"] = None
            for field in _CREATE_FIELDS:
                value = rec.get(field)
                if value not in (None, "", {}):
                    entry[field] = value
        else:
            outcome = rec.get("outcome")
            entry["outcome"], entry["ended_at"] = outcome, rec.get("time")
            entry["detail"] = rec.get("detail") or ""
            entry["open"] = outcome not in CLOSED_OUTCOMES
            if not entry["open"]:
                ended = sid or entry.get("sandbox_id")
                if ended:
                    entry["closed_ids"].append(str(ended))
        if sid:
            entry["sandbox_id"] = sid
            by_id[str(sid)] = key
    return entries


def _reopens(rec: Mapping[str, Any], entry: Mapping[str, Any]) -> bool:
    sid = rec.get("sandbox_id") or None
    if sid:
        return str(sid) not in entry.get("closed_ids", ())
    created, ended = parse_iso(rec.get("time")), parse_iso(entry.get("ended_at"))
    return created is not None and ended is not None and created > ended


def past_ttl(entry: Mapping[str, Any], *, now: datetime | None = None, grace_s: float = EXPIRED_GRACE_S) -> bool:
    """Whether an entry is more than ``grace_s`` past its TTL (False when no TTL is known)."""
    end = parse_iso(entry.get("expires_at"))
    if end is None:
        start, ttl = parse_iso(entry.get("first_time")), entry.get("ttl_minutes")
        if start is None or not isinstance(ttl, (int, float)) or ttl <= 0:
            return False
        end = start + timedelta(minutes=float(ttl))
    return ((now or datetime.now(UTC)) - end).total_seconds() > grace_s


def pending_expired(entry: Mapping[str, Any], *, now: datetime | None = None,
                    grace_s: float = PENDING_GRACE_S) -> bool:
    """Whether a create without a sandbox id is old enough to close when its name is unknown."""
    started = parse_iso(entry.get("first_time"))
    return started is None or ((now or datetime.now(UTC)) - started).total_seconds() > grace_s


class Ledger:
    """The ledger file at ``path`` (see the module docstring)."""

    def __init__(self, path: str | Path):
        self.path = Path(os.path.expanduser(str(path)))
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.write_failed = False

    def __repr__(self) -> str:
        return f"Ledger({str(self.path)!r})"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Ledger | None:
        path = ledger_path(env)
        return None if path is None else cls(path)

    @contextlib.contextmanager
    def _locked(self, exclusive: bool) -> Iterator[None]:
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def append(self, *records: Mapping[str, Any]) -> bool:
        """Append whole lines in one write under the exclusive lock; False
        (reported once) when the file cannot be written."""
        if not records:
            return True
        text = "".join(json.dumps({"v": VERSION, **r}, sort_keys=True, default=str, separators=(",", ":")) + "\n"
                       for r in records)
        try:
            with self._locked(True):
                fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    os.write(fd, text.encode())
                    os.fsync(fd)
                finally:
                    os.close(fd)
            return True
        except OSError as error:
            if not self.write_failed:
                print(f"daytona_ledger: cannot write {self.path} ({type(error).__name__}); sandboxes created "
                      "now are found only by their TTL or a listing", file=sys.stderr)
            self.write_failed = True
            return False

    def records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self._locked(False):
            try:
                text = self.path.read_text(errors="replace")
            except FileNotFoundError:
                return []
        out = []
        for line in text.splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out

    def entries(self) -> dict[str, dict[str, Any]]:
        return fold(self.records())

    def open_entries(self, *, run: str | None = None) -> list[dict[str, Any]]:
        return [e for e in self.entries().values() if e["open"] and (run is None or e.get("run") == run)]

    def record_create(self, *, name: str | None, labels: Mapping[str, str] | None = None,
                      sandbox_id: str | None = None, ttl_minutes: int | None = None, source: str = "d153") -> bool:
        labels = {str(k): str(v) for k, v in (labels or {}).items()}
        expires = None
        if ttl_minutes:
            expires = (datetime.now(UTC) + timedelta(minutes=int(ttl_minutes))).isoformat().replace("+00:00", "Z")
        return self.append({"event": CREATE, "time": now_iso(), "sandbox_id": sandbox_id, "name": name,
                            "labels": labels, "run": labels.get(RUN_LABEL), "phase": labels.get(PHASE_LABEL),
                            "ttl_minutes": ttl_minutes, "expires_at": expires, "host": socket.gethostname(),
                            "pid": os.getpid(), "source": source})

    def record_end(self, sandbox_id: str | None, outcome: str, *, name: str | None = None, detail: str = "") -> bool:
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {outcome!r}")
        if not sandbox_id and not name:
            return True
        return self.append({"event": END, "time": now_iso(), "sandbox_id": sandbox_id, "name": name,
                            "outcome": outcome, "detail": str(detail)[:300]})

    def compact(self) -> int:
        """Rewrite the ledger with only the records of open entries; returns how many were dropped."""
        if not self.path.exists():
            return 0
        with self._locked(True):
            records = []
            for line in self.path.read_text(errors="replace").splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    records.append(rec)
            entries = fold(records)
            open_ids = {e["sandbox_id"] for e in entries.values() if e["open"] and e["sandbox_id"]}
            open_names = {e["name"] for e in entries.values() if e["open"] and e["name"]}
            kept = [r for r in records if (r.get("sandbox_id") and r.get("sandbox_id") in open_ids)
                    or (r.get("name") and r.get("name") in open_names)]
            tmp = self.path.with_name(self.path.name + f".tmp{os.getpid()}")
            tmp.write_text("".join(json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n" for r in kept))
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        return len(records) - len(kept)


__all__ = ["CLOSED_OUTCOMES", "DELETED", "GONE", "LEDGER_ENV", "LEFTOVER", "OUTCOMES", "RUNNING_LEFTOVER",
           "STOPPED_AND_GONE", "Ledger", "fold", "ledger_path", "past_ttl", "pending_expired"]
