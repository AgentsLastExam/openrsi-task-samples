"""The egress gateway's operator transcript of the agent route, read incrementally.

Format (``setup/egress_gateway/transcript.py``): a directory of segments
``transcript-s<session>-p<part>.jsonl``, closed segments compressed to
``.jsonl.gz`` in the background, the newest one plain and growing. Records
carry ``type``, ``n`` (gap free per session; null for the writer's notes),
``session``, ``ts`` and, per exchange, ``seq``: ``request`` (``path``,
``body`` or ``body_b64``, ``agent_session``), ``response_head`` (``status``,
``headers``), ``response_chunk`` (``data`` or ``data_b64``),
``response_end``, ``ws_message``, ``ws_close``, and the notes
``capture_start``, ``segment_deleted``, ``capture_stopped``,
``capture_end``.

The gateway's own reader follows the live segment by blocking; the monitor
polls instead, so this reader keeps its position across calls: one open
handle on the segment being read (a segment compressed while it is read is
finished from that handle) and the last ``(session, n)`` consumed, so a
record is never read twice. Request bodies are processed when they arrive
(tool results and the prompt) and dropped; response bytes are kept per open
exchange (bounded) until its ``response_end``.

Subscription use (source ``subscription``): with a Claude subscription
(OAuth) credential the provider answers every request with the unified rate
limit headers ``anthropic-ratelimit-unified-*``, which the transcript keeps
in ``response_head``: per window (``5h``, ``7d``) a ``-utilization`` (a
fraction of the window used, for example ``0.48``), a ``-status``
(``allowed``; other values such as ``allowed_warning`` and ``rejected`` were
not seen yet, INFERRED) and a ``-reset`` (unix seconds), plus the overall
``status``, ``reset`` and ``representative-claim`` (the window that binds).
The ``overage-*`` headers describe paid use beyond the windows (``rejected``
on the account seen) and never count as a status.
An event ``usage`` is written when this state changes (the values move in
steps of 0.01), and an event ``agent_429`` for every 429 answer of the agent
route, with the state when the answer carried it. A 429 without these
headers came from somewhere else: in the recorded runs every such answer
was to a client that is not Claude Code (no Claude Code headers, a plain
HTTP library as user agent).
"""
from __future__ import annotations

import base64
import gzip
import json
import math
import re
from pathlib import Path

from . import transcript as tx
from .common import iso, local, one_line

SEGMENT_RE = re.compile(r"^transcript-s(\d{6,})-p(\d{5,})\.jsonl(\.gz)?$")
MAX_RESPONSE = 64 * 1024 ** 2
STALE_SEC = 4 * 3600
UNIFIED_PREFIX = "anthropic-ratelimit-unified-"
WINDOW_KEY_RE = re.compile(r"^([0-9a-z_]+)-(utilization|status|reset)$")
NOT_WINDOWS = ("overage",)  # paid use beyond the windows, not a window of the subscription
MODEL_PARSE_LIMIT = 256 * 1024  # request bodies parsed whole for their model name (a plain client's small call)
MODEL_FIRST_RE = re.compile(rb'^\s*\{\s*"model"\s*:\s*"([^"\\]{1,100})"')
CLAUDE_CODE_AGENT = "claude-cli/"
CLAUDE_CODE_HEADERS = ("x-claude-code-session-id",)


def _fraction(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _stamp(value) -> int | None:
    number = _fraction(value)
    return int(number) if number is not None and number > 0 else None


def unified_headers(headers) -> dict[str, str]:
    """The unified rate limit headers of a header list (``[[name, value], ...]``), keyed without their prefix."""
    out: dict[str, str] = {}
    for item in headers or []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            name = str(item[0]).strip().lower()
            if name.startswith(UNIFIED_PREFIX):
                out[name[len(UNIFIED_PREFIX):]] = str(item[1]).strip()
    return out


def subscription_state(raw: dict[str, str], offset: float = 0.0) -> dict:
    """The subscription's state of one answer: the overall status and, per
    window, utilization, status and reset (unix seconds, UTC and on the
    digest clock ``offset``)."""
    def reset_fields(value) -> dict:
        stamp = _stamp(value)
        return {"reset": stamp, "reset_utc": iso(stamp) if stamp else None,
                "reset_local": local(stamp, offset) if stamp else None}

    names = sorted({m.group(1) for m in map(WINDOW_KEY_RE.match, raw) if m and m.group(1) not in NOT_WINDOWS})
    windows = {name: {"utilization": _fraction(raw.get(name + "-utilization")),
                      "status": raw.get(name + "-status") or None, **reset_fields(raw.get(name + "-reset"))}
               for name in names}
    return {"status": raw.get("status") or None, **reset_fields(raw.get("reset")),
            "claim": raw.get("representative-claim") or None, "overage_status": raw.get("overage-status") or None,
            "fallback_percentage": _fraction(raw.get("fallback-percentage")), "windows": windows}


def subscription_text(state: dict) -> str:
    """One line of a subscription state: each window's use, status and reset, then the overall status."""
    parts = []
    for name, window in (state.get("windows") or {}).items():
        used = window.get("utilization")
        text = f"{name} {used:.2f}" if isinstance(used, (int, float)) else f"{name} ?"
        text += f" {window.get('status') or '?'}"
        if window.get("reset_local"):
            text += f", resets {window['reset_local']}"
        parts.append(text)
    overall = f"overall {state.get('status') or '?'}" + (f" (claim {state['claim']})" if state.get("claim") else "")
    return "; ".join(parts + [overall])


def client_shape(headers) -> dict:
    """Whether a request came from Claude Code (its user agent or session header), and its user agent."""
    names = {}
    for item in headers or []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            names.setdefault(str(item[0]).strip().lower(), str(item[1]))
    agent = names.get("user-agent", "")
    return {"user_agent": one_line(agent, 80) or None,
            "claude_code": agent.startswith(CLAUDE_CODE_AGENT) or any(h in names for h in CLAUDE_CODE_HEADERS)}


def request_model(body: bytes | None) -> str | None:
    """The model a request names: from a small body read whole, or the first key of a large one."""
    if not body:
        return None
    if len(body) <= MODEL_PARSE_LIMIT:
        try:
            value = json.loads(body)
        except (ValueError, UnicodeDecodeError, RecursionError):
            value = None
        model = value.get("model") if isinstance(value, dict) else None
        return one_line(model, 100) if isinstance(model, str) else None
    match = MODEL_FIRST_RE.match(body[:512])
    return match.group(1).decode("utf-8", errors="replace") if match else None


def segment_key(path: Path) -> tuple[int, int] | None:
    match = SEGMENT_RE.match(Path(path).name)
    return (int(match.group(1)), int(match.group(2))) if match else None


def segments(directory: Path | str) -> list[Path]:
    """Segments in (session, part) order; a plain file wins over its compressed copy."""
    found: dict[tuple[int, int], Path] = {}
    try:
        entries = list(Path(directory).iterdir())
    except OSError:
        return []
    for path in entries:
        match = SEGMENT_RE.match(path.name)
        if not match:
            continue
        key = (int(match.group(1)), int(match.group(2)))
        if key not in found or not match.group(3):
            found[key] = path
    return [found[k] for k in sorted(found)]


def payload_bytes(record: dict) -> bytes | None:
    for key in ("body", "data"):
        if isinstance(record.get(key), str):
            return record[key].encode("utf-8")
        if isinstance(record.get(key + "_b64"), str):
            try:
                return base64.b64decode(record[key + "_b64"])
            except (ValueError, TypeError):
                return None
    return None


def header(headers, name: str) -> str | None:
    for item in headers or []:
        if isinstance(item, (list, tuple)) and len(item) == 2 and str(item[0]).lower() == name:
            return str(item[1])
    return None


class SegmentReader:
    """Non blocking incremental reader of one transcript directory."""

    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory)
        self.done: set[tuple[int, int]] = set()
        self.current: tuple[tuple[int, int], object] | None = None
        self.buffer = bytearray()
        self.last: tuple[int, int] | None = None  # (session, n) of the last record returned
        self.invalid = 0
        self.missed = 0  # opens that found the segment gone (compressed or deleted meanwhile)

    def close(self) -> None:
        if self.current is not None:
            try:
                self.current[1].close()
            except OSError:
                pass
            self.current = None
            self.buffer = bytearray()

    def _drain(self, stream) -> list[bytes]:
        lines = []
        while True:
            try:
                data = stream.read(1 << 20)
            except (OSError, EOFError):
                data = b""
            if not data:
                return lines
            self.buffer.extend(data)
            while True:
                cut = self.buffer.find(b"\n")
                if cut < 0:
                    break
                lines.append(bytes(self.buffer[:cut]))
                del self.buffer[:cut + 1]

    def _records(self, lines: list[bytes]) -> list[dict]:
        out = []
        for raw in lines:
            if not raw.strip():
                continue
            try:
                record = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                self.invalid += 1
                continue
            if not isinstance(record, dict):
                continue
            n, session = record.get("n"), record.get("session")
            if isinstance(n, int) and isinstance(session, int):
                if self.last is not None and (session, n) <= self.last:
                    continue
                self.last = (session, n)
            out.append(record)
        return out

    def read(self) -> list[dict]:
        """Every record added since the last call, in (session, part, line) order."""
        out: list[dict] = []
        while True:
            keys = [segment_key(p) for p in segments(self.directory)]
            if self.current is not None:
                key, stream = self.current
                out.extend(self._records(self._drain(stream)))
                if not any(k > key for k in keys):
                    return out  # the live segment: keep the handle and the position
                # The writer closes a segment before it opens the next one, so
                # the open handle (even of a file compressed meanwhile) holds it all.
                out.extend(self._records(self._drain(stream)))
                self.done.add(key)
                self.close()
                continue
            pending = [p for p in segments(self.directory) if segment_key(p) not in self.done]
            if not pending:
                return out
            path = pending[0]
            try:
                stream = gzip.open(path, "rb") if path.name.endswith(".gz") else open(path, "rb")
            except FileNotFoundError:
                # Compressed (the .gz copy replaced it) or deleted between the
                # listing and the open: list again, never skip the segment.
                self.missed += 1
                if self.missed > 100:
                    self.done.add(segment_key(path))
                    self.missed = 0
                continue
            except OSError:
                self.done.add(segment_key(path))
                self.invalid += 1
                continue
            self.missed = 0
            self.current = (segment_key(path), stream)


class TranscriptAssembler:
    """Transcript events from gateway transcript records, exchange by exchange,
    and the subscription's use from the answers' headers (``offset``: the
    digest clock of the reset times)."""

    def __init__(self, state: tx.TranscriptState, offset: float = 0.0) -> None:
        self.state = state
        self.offset = offset
        self.open: dict[tuple, dict] = {}
        self.exchanges = 0
        self.ws = 0
        self.usage_last: dict | None = None  # the subscription state of the last usage event
        self.usage_answers = 0  # answers that carried the unified rate limit headers
        self.refusals = 0  # 429 answers of the agent route

    def feed(self, record: dict, path=None) -> list[dict]:
        kind = record.get("type")
        t = record.get("ts")
        key = (record.get("session"), record.get("seq"))
        if kind == "request":
            extra = {"exchange": record.get("seq"), "gateway_session": record.get("session")}
            if record.get("agent_session"):
                extra["session"] = str(record["agent_session"])[:64]
            item = {"t": t, "path": str(record.get("path") or ""), "status": None, "ctype": None, "chunks": [],
                    "size": 0, "extra": extra, "transport": record.get("transport"),
                    "client": client_shape(record.get("headers")), "model": None}
            self.open[key] = item
            self.exchanges += 1
            out = []
            if record.get("dropped"):
                out.append(tx.event(t, "session", f"gateway transcript dropped a request body ({record['dropped']})",
                                    subtype="capture_dropped", **extra))
            if record.get("transport") == "websocket":
                self.ws += 1
                return out
            body = payload_bytes(record)
            if body is not None and record.get("content_encoding"):
                body = tx.decode_body(body, str(record["content_encoding"]))
            item["model"] = request_model(body)
            out.extend(tx.wire_events(self.state, t_request=t, request=body, path=item["path"], extra=extra))
            return out
        if kind == "response_head" and key in self.open:
            item = self.open[key]
            item["status"] = record.get("status")
            item["ctype"] = header(record.get("headers"), "content-type")
            item["origin"] = record.get("origin")
            return self.limits(t, record, item)
        if kind == "response_chunk" and key in self.open:
            item = self.open[key]
            data = payload_bytes(record) or b""
            if item["size"] + len(data) <= MAX_RESPONSE:
                item["chunks"].append(data)
                item["size"] += len(data)
            return []
        if kind in ("response_end", "ws_close") and key in self.open:
            item = self.open.pop(key)
            if item.get("transport") == "websocket":
                return []
            out = tx.wire_events(self.state, t_response=t, status=item["status"], response=b"".join(item["chunks"]),
                                 content_type=item["ctype"], path=item["path"], extra=item["extra"])
            if record.get("error") or record.get("client_gone"):
                out.append(tx.event(t, "session", f"agent route exchange ended early "
                                    f"(error {record.get('error')}, client gone {record.get('client_gone')})",
                                    subtype="exchange_aborted", **item["extra"]))
            return out
        if kind in ("segment_deleted", "capture_stopped"):
            return [tx.event(t, "session", f"gateway transcript {kind}: {record.get('segment') or record.get('reason')}",
                             subtype=kind)]
        if kind in ("capture_start", "capture_end"):
            return [tx.event(t, "session", f"gateway transcript {kind}", subtype=kind, gateway_session=record.get("session"))]
        return []

    def limits(self, t, record: dict, item: dict) -> list[dict]:
        """The subscription's use from one answer's headers (an event when it
        changed) and an event for a 429 answer, with or without those headers."""
        out = []
        raw = unified_headers(record.get("headers"))
        state = subscription_state(raw, self.offset) if raw else None
        status = record.get("status")
        where = {**item["extra"], "path": item["path"], "http_status": status}
        if state is not None:
            self.usage_answers += 1
            if state != self.usage_last:
                self.usage_last = state
                out.append({"t": t, "source": "subscription", "kind": "usage",
                            "summary": "subscription " + subscription_text(state), "data": {**state, **where}})
        if status == 429:
            self.refusals += 1
            client, origin = item.get("client") or {}, record.get("origin") or "upstream"
            data = {**(state or {}), **where, "unified": state is not None, "origin": origin, "model": item.get("model"),
                    "user_agent": client.get("user_agent"), "claude_code": bool(client.get("claude_code"))}
            if state is not None:
                summary = "agent route 429 under the subscription limit: " + subscription_text(state)
            elif origin == "gateway":
                summary = "agent route 429 answered by the gateway itself (no subscription headers)"
            else:
                summary = (f"agent route 429 without subscription headers: user agent {data['user_agent'] or '?'}, "
                           + ("Claude Code headers present" if data["claude_code"] else
                              "no Claude Code headers (likely a request not shaped like Claude Code)")
                           + (f", model {data['model']}" if data["model"] else ""))
            out.append({"t": t, "source": "subscription", "kind": "agent_429", "summary": summary, "data": data})
        return out

    def flush_stale(self, now: float | None) -> list[dict]:
        """Forget exchanges that never ended (a gateway restart); nothing is emitted for them."""
        if now is None:
            return []
        for key in [k for k, v in self.open.items() if isinstance(v.get("t"), (int, float)) and now - v["t"] > STALE_SEC]:
            del self.open[key]
        return []
