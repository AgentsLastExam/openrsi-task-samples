"""Durable gateway state under one state directory.

Layout (all operator side; Work sees receipts only through /receipts):

    receipts/<id>.json          signed receipts, exact bytes served to Work
    receipts/<id>.rows          row index of a file receipt (sorted unique 32 byte digests)
    receipts/<id>.shingles      fingerprints of an agent route snapshot
    teacher/<id>.json           exact upstream response body of a teacher call
    teacher/<id>.request.json   the request body Work sent
    files.jsonl                 file receipts by (repo_type, repo, revision, path)
    cache/hf/...                fetched dataset files
    cache/pypi-asof/...         the gate's as of T index cache
    logs/access.jsonl           every request: route, status, bytes, token name (never a token)
    logs/agent.jsonl            one record per agent route completion
    logs/agent-fps.bin          the complete agent route log: each completion's
                                fingerprints, 8 byte little endian, appended
    logs/agent-tools.jsonl      provider side tools stripped or refused
    logs/teacher.jsonl          teacher calls with usage and the charged tokens and USD
    logs/hf.jsonl               downloads, receipts, discovery and preview requests
    logs/pypi.jsonl, logs/arxiv.jsonl   Work's index pages, package files and paper requests
    logs/pypi-asof.jsonl, logs/connect.jsonl, logs/events.jsonl
    logs/envroute.jsonl         requests forwarded to the environment route (never a body)
"""
from __future__ import annotations

import array
import hashlib
import heapq
import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path

from .signing import canonical_json


def atomic_write(path, data):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


class JsonlLog:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.stream = open(self.path, "a", encoding="utf-8")

    def write(self, **record):
        record = {"ts": round(time.time(), 3), **record}
        line = json.dumps(record, sort_keys=True, ensure_ascii=False, default=str)
        with self.lock:
            self.stream.write(line + "\n")
            self.stream.flush()

    def close(self):
        self.stream.close()


def read_jsonl(path):
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def sorted_unique(values):
    out = array.array("Q")
    last = None
    for value in values:
        if value != last:
            out.append(value)
            last = value
    return out


def pack_le(values):
    arr = array.array("Q", values)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def unpack_le(raw):
    arr = array.array("Q")
    arr.frombytes(raw[:len(raw) - len(raw) % 8])
    if sys.byteorder != "little":
        arr.byteswap()
    return arr


class State:
    def __init__(self, root, signer, policy):
        self.root = Path(root)
        self.signer = signer
        self.policy = policy
        for sub in ("receipts", "teacher", "logs", "cache/hf", "cache/pypi-asof"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self.receipts_dir = self.root / "receipts"
        self.teacher_dir = self.root / "teacher"
        self.logs = {name: JsonlLog(self.root / "logs" / f"{name}.jsonl")
                     for name in ("access", "agent-tools", "teacher", "hf", "pypi", "arxiv", "pypi-asof", "connect", "events",
                                 "envroute")}
        self.files_log = JsonlLog(self.root / "files.jsonl")
        self.files = {}
        for row in read_jsonl(self.root / "files.jsonl"):
            self.files[tuple(row["identity"])] = row
        self.agent = AgentShingleLog(self.root / "logs")
        self.spent = {}
        self.spent_usd = {}
        for row in read_jsonl(self.root / "logs" / "teacher.jsonl"):
            if isinstance(row.get("charged"), int):
                self.spent[row.get("teacher")] = self.spent.get(row.get("teacher"), 0) + row["charged"]
            if type(row.get("charged_usd")) in (int, float):
                self.spent_usd[row.get("teacher")] = self.spent_usd.get(row.get("teacher"), 0.0) + row["charged_usd"]

    def log(self, name, **record):
        self.logs[name].write(**record)

    def new_id(self, prefix):
        return f"{prefix}-{int(time.time())}-{secrets.token_hex(6)}"

    def issue(self, fields, extra=None):
        """Sign and store a receipt; extra maps a suffix (".rows", ".shingles") to bytes stored next to it."""
        receipt = self.signer.receipt(fields)
        if not self.policy.id_pattern.fullmatch(receipt["id"]):
            raise ValueError("receipt id does not match the policy's id pattern")
        for suffix, data in (extra or {}).items():
            atomic_write(self.receipts_dir / (receipt["id"] + suffix), data)
        atomic_write(self.receipts_dir / (receipt["id"] + ".json"), canonical_json(receipt).encode("utf-8"))
        return receipt

    def receipt_path(self, receipt_id, suffix=".json"):
        if not self.policy.id_pattern.fullmatch(receipt_id or ""):
            return None
        directory = self.teacher_dir if suffix in (".response", ".request") else self.receipts_dir
        name = receipt_id + {".response": ".json", ".request": ".request.json"}.get(suffix, suffix)
        path = directory / name
        return path if path.is_file() else None

    def close(self):
        for log in self.logs.values():
            log.close()
        self.files_log.close()
        self.agent.close()


class AgentShingleLog:
    """Every agent route completion's fingerprints, appended; cumulative sorted set for snapshots."""

    def __init__(self, logs_dir):
        self.path = Path(logs_dir) / "agent-fps.bin"
        self.records = Path(logs_dir) / "agent.jsonl"
        self.lock = threading.Lock()
        raw = self.path.read_bytes() if self.path.exists() else b""
        self.completions = len(read_jsonl(self.records))
        self.sorted = sorted_unique(sorted(unpack_le(raw)))
        self.pending = array.array("Q")
        self.offset = len(raw) - len(raw) % 8
        if len(raw) % 8:
            with open(self.path, "r+b") as stream:
                stream.truncate(self.offset)
        self.stream = open(self.path, "ab")
        self.record_log = JsonlLog(self.records)

    def add(self, fps, **record):
        values = sorted(fps)
        data = pack_le(values)
        with self.lock:
            offset = self.offset
            self.stream.write(data)
            self.stream.flush()
            os.fsync(self.stream.fileno())
            self.offset += len(data)
            self.pending.extend(values)
            self.completions += 1
            seq = self.completions
        self.record_log.write(seq=seq, offset=offset, count=len(values), **record)
        return seq

    def merged(self):
        """Sorted unique array of every fingerprint so far."""
        with self.lock:
            pending = sorted(self.pending)
            self.pending = array.array("Q")
            if pending:
                self.sorted = sorted_unique(heapq.merge(self.sorted, pending))
            return self.sorted, self.completions

    def close(self):
        self.stream.close()
        self.record_log.close()


def export_complete_log(state_dir, out):
    """The complete agent route log as one sorted unique fingerprint file (for integrity.py recheck-agent)."""
    raw = (Path(state_dir) / "logs" / "agent-fps.bin").read_bytes() if (Path(state_dir) / "logs" / "agent-fps.bin").exists() else b""
    values = sorted_unique(sorted(unpack_le(raw)))
    data = pack_le(values)
    atomic_write(out, data)
    return {"count": len(values), "sha256": hashlib.sha256(data).hexdigest(),
            "completions": len(read_jsonl(Path(state_dir) / "logs" / "agent.jsonl"))}
