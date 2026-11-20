"""Operator only full transcript of the agent route (pilot monitoring, decision 17 a).

The hashed shingle log (logs/agent.jsonl, logs/agent-fps.bin) stays as it
is; this is a second, verbatim record for the operator: every request the
Work agent sends through /agent and every response, event stream chunk and
WebSocket message, in the order the gateway sees them, each with a
timestamp. It feeds the pilot monitor and the verbatim trajectory upload.

Where it lives: agent.transcript.dir of the configuration, a directory on
operator storage. No route serves it (the gateway serves files only from
the state directory's receipts/, teacher/ and caches, and the configuration
refuses a transcript directory inside them), and Work never mounts it. The
directory is mode 700 and every file mode 600. No credential is written:
the client's Authorization, x-api-key, api-key, cookie and
chatgpt-account-id headers and the forwarding headers of
agent.strip_headers are left out, and the provider credential never
appears in a client request.

Files: transcript-s<session>-p<part>.jsonl, one JSON object per line.
session counts the gateway starts that captured into this directory
(capture.json keeps the counter); part counts the segments of one session.
A segment is closed at agent.transcript.segment_mb and then compressed to
.jsonl.gz in the background (the last segment of a session when the next
session starts); the newest segment is plain JSONL, so it can be tailed. The closed segments plus one full live segment stay within
max_total_gb (segments of earlier sessions count too); when a new segment
would not fit, when_full decides: drop_oldest (default) deletes the oldest
closed segments and notes each deletion, stop writes one capture_stopped
note (the only line beyond the bound) and then nothing more. A backlog of records not yet written above
max_backlog_mb keeps the record but drops its body (dropped: backlog), so a
slow disk never stalls the agent route.

Every record has type, n (record number in the session, gap free; null for
the writer's own notes), session and ts (seconds since the epoch). Records
of one exchange share seq, the exchange counter of the session:

    capture_start   gateway, pid, segment_bytes, max_total_bytes
    request         seq, method, path, transport (http or websocket), token
                    (the token name), headers, body (text) or body_b64,
                    bytes, sha256, content_encoding, agent_session (the
                    agent's own session id when the request names one),
                    forwarded (sha256, bytes and removals when the gateway
                    stripped provider side tools)
    response_head   seq, status, headers, origin (upstream or gateway)
    response_chunk  seq, i, data (text) or data_b64: the bytes as the client got them
    response_end    seq, bytes, sha256, chunks, client_gone, error
    ws_message      seq, direction (client or upstream), opcode, data or data_b64;
                    removed and refused when the gateway stripped or refused
                    provider side tools of a client message
    ws_close        seq
    upstream_retry  seq, status (401), bytes, retried: the provider refused the
                    ChatGPT login's token (agent.auth chatgpt); retried says
                    whether the gateway refreshed it and sent the request once more.
                    With reason capacity (capacity.py): seq, status, where (head,
                    stream or retry), code, action (retry, advise or give_up),
                    attempt, delay_sec, retried, bytes and, for retry and advise,
                    data: the failure as the provider sent it (held back, or
                    relayed with retry advice added)
    segment_deleted, capture_stopped, capture_end

Readers: iter_records (in order, across segments and sessions, optionally
following the live segment like tail -F), assemble (one object per
finished exchange) and the transcript command of the gateway's command line.
"""
from __future__ import annotations

import base64
import collections
import gzip
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

SEGMENT = re.compile(r"^transcript-s(\d{6,})-p(\d{5,})\.jsonl(\.gz)?$")
COUNTER = "capture.json"
PAYLOAD_KEYS = ("body", "data")
SECRET_HEADERS = frozenset({"authorization", "x-api-key", "api-key", "cookie", "set-cookie", "proxy-authorization",
                            "chatgpt-account-id"})
# Headers that may name the agent's own session (INFERRED for Claude Code: a
# session header, else the session part of metadata.user_id in the body).
SESSION_HEADERS = ("x-claude-code-session-id", "x-session-id", "session_id")
SESSION_IN_USER_ID = re.compile(r"session_([0-9A-Za-z][0-9A-Za-z-]{7,63})")


def capture_headers(headers, strip=()):
    """[[name, value], ...] of a header list without credentials and without the names (or prefixes) in strip."""
    out = []
    for key, value in getattr(headers, "items", headers):
        low = key.lower()
        if low in SECRET_HEADERS or any(low == h or (h.endswith("-") and low.startswith(h)) for h in strip):
            continue
        out.append([key, value])
    return out


def agent_session(headers, obj):
    """The agent's own session id when the request names one, else None."""
    for name in SESSION_HEADERS:
        value = headers.get(name) if hasattr(headers, "get") else None
        if isinstance(value, str) and value.strip():
            return value.strip()[:128]
    meta = obj.get("metadata") if isinstance(obj, dict) else None
    user = meta.get("user_id") if isinstance(meta, dict) else None
    if isinstance(user, str):
        match = SESSION_IN_USER_ID.search(user)
        if match:
            return match.group(1)
    return None


def segment_key(path):
    match = SEGMENT.match(Path(path).name)
    return (int(match.group(1)), int(match.group(2))) if match else None


def segment_name(session, part):
    return f"transcript-s{session:06d}-p{part:05d}.jsonl"


def segments(directory):
    """The segment files in order of (session, part); a plain file wins over its compressed copy."""
    found = {}
    try:
        entries = list(Path(directory).iterdir())
    except FileNotFoundError:
        return []
    for path in entries:
        match = SEGMENT.match(path.name)
        if not match:
            continue
        key = (int(match.group(1)), int(match.group(2)))
        if key not in found or not match.group(3):
            found[key] = path
    return [found[k] for k in sorted(found)]


def _encode_payload(record):
    for key in PAYLOAD_KEYS:
        value = record.get(key)
        if isinstance(value, (bytes, bytearray, memoryview)):
            raw = bytes(value)
            try:
                record[key] = raw.decode("utf-8")
            except UnicodeDecodeError:
                del record[key]
                record[key + "_b64"] = base64.b64encode(raw).decode("ascii")
    return record


def payload_bytes(record):
    """The bytes of a record's body or data field (text or base64), or None."""
    for key in PAYLOAD_KEYS:
        if isinstance(record.get(key), str):
            return record[key].encode("utf-8")
        if isinstance(record.get(key + "_b64"), str):
            return base64.b64decode(record[key + "_b64"])
    return None


class TranscriptWriter:
    """Appends records from the event loop; a writer thread serializes, rotates, bounds and compresses."""

    def __init__(self, directory, *, segment_bytes=256 << 20, max_total_bytes=100 << 30, max_backlog_bytes=512 << 20,
                 compress=True, when_full="drop_oldest", strip_headers=(), gateway="d153-egress/1"):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        self.segment_bytes = int(segment_bytes)
        self.max_total = int(max_total_bytes)
        self.max_backlog = int(max_backlog_bytes)
        self.compress = bool(compress)
        self.when_full = when_full
        self.strip_headers = tuple(strip_headers)
        self.session = self._next_session()
        self.cond = threading.Condition()
        self.queue = collections.deque()
        self.backlog = 0
        self.n = 0
        self.seq = 0
        self.closed = False
        self.stopped = False
        self.error = None  # the first write error; the capture stops there, the gateway goes on
        self.dropped = {"backlog": 0, "stopped": 0}
        self.part = 0
        self.stream = None
        self.size = 0
        self.compress_queue = collections.deque()
        self.compress_cond = threading.Condition()
        self.compressing = None
        if self.compress:  # the last, plain segment of an earlier session is closed now
            for earlier in segments(self.dir):
                if segment_key(earlier)[0] < self.session and not earlier.name.endswith(".gz"):
                    self.compress_queue.append(earlier)
        self.compressor = threading.Thread(target=self._compress_loop, name="d153-transcript-gzip", daemon=True)
        self.compressor.start()
        self.thread = threading.Thread(target=self._run, name="d153-transcript", daemon=True)
        self.thread.start()
        self.emit("capture_start", gateway=gateway, pid=os.getpid(), segment_bytes=self.segment_bytes,
                  max_total_bytes=self.max_total)

    def _next_session(self):
        path = self.dir / COUNTER
        session = 0
        try:
            session = int(json.loads(path.read_text()).get("session", 0))
        except (FileNotFoundError, ValueError, AttributeError, TypeError):
            pass
        for existing in segments(self.dir):  # never reuse a session number, even without the counter file
            session = max(session, segment_key(existing)[0])
        session += 1
        tmp = self.dir / f".{COUNTER}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(json.dumps({"session": session}) + "\n")
        os.replace(tmp, path)
        return session

    # Producers (event loop thread).

    def emit(self, kind, **fields):
        """Queue one record (bytes in body or data are encoded by the writer thread)."""
        size = sum(len(v) for k, v in fields.items() if k in PAYLOAD_KEYS and isinstance(v, (bytes, bytearray)))
        with self.cond:
            if self.closed:
                return
            self.n += 1
            record = {"type": kind, "n": self.n, "session": self.session, "ts": round(time.time(), 6), **fields}
            if size and self.backlog + size > self.max_backlog:
                for key in PAYLOAD_KEYS:
                    record.pop(key, None)
                record["dropped"] = "backlog"
                self.dropped["backlog"] += 1
                size = 0
            self.backlog += size
            self.queue.append((record, size))
            self.cond.notify()

    def next_seq(self):
        with self.cond:
            self.seq += 1
            return self.seq

    def request(self, *, method, path, transport, token, headers, body=None, content_encoding=None, forwarded=None,
                agent_session_id=None):
        seq = self.next_seq()
        fields = {"seq": seq, "method": method, "path": path, "transport": transport, "token": token,
                  "headers": capture_headers(headers, self.strip_headers)}
        if body is not None:
            fields.update(body=bytes(body), bytes=len(body), sha256=hashlib.sha256(body).hexdigest())
        if content_encoding:
            fields["content_encoding"] = content_encoding
        if forwarded:
            fields["forwarded"] = forwarded
        if agent_session_id:
            fields["agent_session"] = agent_session_id
        self.emit("request", **fields)
        return seq

    def response_head(self, seq, status, headers, origin="upstream"):
        self.emit("response_head", seq=seq, status=status, headers=capture_headers(headers, self.strip_headers), origin=origin)

    def response_chunk(self, seq, index, data):
        self.emit("response_chunk", seq=seq, i=index, data=bytes(data))

    def response_end(self, seq, **fields):
        self.emit("response_end", seq=seq, **fields)

    def gateway_answer(self, seq, status, body, content_type="application/json"):
        """A response the gateway made itself (a refusal or an upstream error)."""
        body = body or b""
        self.response_head(seq, status, [("Content-Type", content_type)], origin="gateway")
        if body:
            self.response_chunk(seq, 0, body)
        self.response_end(seq, bytes=len(body), sha256=hashlib.sha256(body).hexdigest(), chunks=1 if body else 0,
                          client_gone=False)

    def ws_message(self, seq, direction, opcode, data, **fields):
        self.emit("ws_message", seq=seq, direction=direction, opcode=opcode, data=bytes(data), **fields)

    def close(self, timeout=30):
        self.emit("capture_end", dropped=dict(self.dropped))
        with self.cond:
            self.closed = True
            self.cond.notify()
        self.thread.join(timeout)
        with self.compress_cond:
            self.compress_queue.append(None)
            self.compress_cond.notify()
        self.compressor.join(timeout)

    # Writer thread.

    def _run(self):
        while True:
            with self.cond:
                while not self.queue and not self.closed:
                    self.cond.wait()
                batch = list(self.queue)
                self.queue.clear()
                done = self.closed and not batch
            if done:
                break
            for record, size in batch:
                try:
                    self._write(record)
                except OSError as exc:  # a full or failing disk never stops the gateway
                    self.stopped = True
                    self.error = self.error or f"{type(exc).__name__}: {exc.strerror or exc}"
                    self.dropped["stopped"] += 1
                with self.cond:
                    self.backlog -= size
            if self.stream is not None:
                try:
                    self.stream.flush()
                except OSError:
                    pass
        if self.stream is not None:
            try:
                self.stream.close()
            except OSError:
                pass
            self.stream = None

    def _open(self):
        self.part += 1
        path = self.dir / segment_name(self.session, self.part)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        self.stream = os.fdopen(fd, "ab")
        self.path = path
        self.size = 0
        self._bound()

    def _write(self, record):
        if self.stopped:
            self.dropped["stopped"] += 1
            return
        line = (json.dumps(_encode_payload(record), ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if self.stream is None:
            self._open()
        elif self.size and self.size + len(line) > self.segment_bytes:
            self._rotate()
        if self.stopped:
            self.dropped["stopped"] += 1
            return
        self.stream.write(line)
        self.size += len(line)

    def _rotate(self):
        self.stream.flush()
        self.stream.close()
        closed = self.path
        if self.compress:
            with self.compress_cond:
                self.compress_queue.append(closed)
                self.compress_cond.notify()
        self._open()

    def _note(self, kind, **fields):
        """A note of the writer itself (n is null: it is not one of the queued records)."""
        data = (json.dumps({"type": kind, "n": None, "session": self.session, "ts": round(time.time(), 6), **fields}) + "\n").encode()
        self.stream.write(data)
        self.size += len(data)

    def _bound(self):
        """Closed segments plus one full live segment stay within max_total; the oldest closed segments go first."""
        while True:
            closed = [p for p in segments(self.dir) if p.name != self.path.name]
            sizes = []
            for path in closed:
                try:
                    sizes.append(path.stat().st_size)
                except FileNotFoundError:
                    sizes.append(0)
            if sum(sizes) + self.segment_bytes <= self.max_total or not closed:
                return
            if self.when_full == "stop":
                self._note("capture_stopped", reason="max_total_gb", when_full="stop")
                self.stopped = True
                return
            victim = closed[0]
            with self.compress_cond:  # never delete a segment the compressor is reading
                while self.compressing == victim:
                    self.compress_cond.wait()
                if victim in self.compress_queue:
                    self.compress_queue.remove(victim)
            base = victim.name.removesuffix(".gz")
            for name in (base, base + ".gz"):
                (self.dir / name).unlink(missing_ok=True)
            self._note("segment_deleted", segment=victim.name, bytes=sizes[0], reason="max_total_gb")

    def _compress_loop(self):
        while True:
            with self.compress_cond:
                while not self.compress_queue:
                    self.compress_cond.wait()
                path = self.compress_queue.popleft()
                self.compressing = path
            if path is None:
                return
            tmp = path.with_name("." + path.name + ".gz.tmp")
            try:
                with open(path, "rb") as src:
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=6, mtime=0) as out:
                        while True:
                            chunk = src.read(1 << 20)
                            if not chunk:
                                break
                            out.write(chunk)
                os.replace(tmp, path.with_name(path.name + ".gz"))
                path.unlink(missing_ok=True)
            except OSError:
                tmp.unlink(missing_ok=True)  # the plain segment stays; readers take it as it is
            finally:
                with self.compress_cond:
                    self.compressing = None
                    self.compress_cond.notify_all()


# Readers.

def _lines(stream, buffer):
    """Complete lines from a binary stream; an incomplete tail stays in buffer (a damaged copy ends there)."""
    try:
        data = stream.read(1 << 20)
    except (OSError, EOFError):
        data = b""
    if not data:
        return [], False
    buffer.extend(data)
    out = []
    while True:
        cut = buffer.find(b"\n")
        if cut < 0:
            break
        out.append(bytes(buffer[:cut]))
        del buffer[:cut + 1]
    return out, True


def _records(lines, after, position):
    """Records of complete lines; with after=(session, n), nothing up to and including that record.

    The writer's notes have no n: one is skipped while no record past the
    resume point has been seen (position["past"]).
    """
    for raw in lines:
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if after is not None and not position["past"]:
            session, n = record.get("session"), record.get("n")
            if isinstance(session, int) and session > after[0]:
                position["past"] = True
            elif isinstance(session, int) and isinstance(n, int) and (session, n) > tuple(after):
                position["past"] = True
            else:
                continue
        yield record


def iter_records(directory, *, follow=False, poll=0.5, after=None, stop=None):
    """Every record in order of (session, part, line); after=(session, n) skips up to and including that record
    (and the writer's notes before it).

    With follow, waits at the end of the newest segment for more records and
    for new segments and sessions (like tail -F) until stop() is true. A
    segment compressed while it is read keeps being read from the open file.
    """
    directory = Path(directory)
    done = set()
    position = {"past": after is None}
    while True:
        pending = [p for p in segments(directory) if segment_key(p) not in done]
        if not pending:
            if not follow or (stop and stop()):
                return
            time.sleep(poll)
            continue
        path = pending[0]
        key = segment_key(path)
        try:
            stream = gzip.open(path, "rb") if path.name.endswith(".gz") else open(path, "rb")
        except FileNotFoundError:
            continue  # compressed or deleted meanwhile: list again
        buffer = bytearray()
        with stream:
            while True:
                lines, more = _lines(stream, buffer)
                yield from _records(lines, after, position)
                if more:
                    continue
                if any(segment_key(p) > key for p in segments(directory)):
                    # The writer ends a segment before it opens the next: drain what is left, then move on.
                    while True:
                        lines, more = _lines(stream, buffer)
                        yield from _records(lines, after, position)
                        if not more:
                            break
                    break
                if not follow or (stop and stop()):
                    return
                time.sleep(poll)
        done.add(key)


def assemble(records):
    """One dict per finished exchange (response_end or ws_close), in the order they finish."""
    open_ = {}
    for record in records:
        kind = record.get("type")
        key = (record.get("session"), record.get("seq"))
        if kind == "request":
            body = payload_bytes(record)
            open_[key] = {"session": key[0], "seq": key[1], "started": record["ts"], "method": record.get("method"),
                          "path": record.get("path"), "transport": record.get("transport"), "token": record.get("token"),
                          "agent_session": record.get("agent_session"), "request_headers": record.get("headers"),
                          "request_body": body.decode("utf-8", "replace") if body is not None else None,
                          "forwarded": record.get("forwarded"), "status": None, "origin": None, "response_headers": None,
                          "chunks": [], "messages": []}
        elif key in open_:
            item = open_[key]
            if kind == "response_head":
                item.update(status=record.get("status"), origin=record.get("origin"), response_headers=record.get("headers"))
            elif kind == "response_chunk":
                item["chunks"].append((record["ts"], payload_bytes(record) or b""))
            elif kind == "ws_message":
                data = payload_bytes(record) or b""
                item["messages"].append({"ts": record["ts"], "direction": record.get("direction"),
                                         "data": data.decode("utf-8", "replace")})
            elif kind in ("response_end", "ws_close"):
                del open_[key]
                body = b"".join(c[1] for c in item["chunks"])
                item["first_byte"] = item["chunks"][0][0] if item["chunks"] else None
                item["chunks"] = len(item.pop("chunks"))
                item["response_body"] = body.decode("utf-8", "replace")
                item["ended"] = record["ts"]
                item["client_gone"] = record.get("client_gone")
                item["error"] = record.get("error")
                yield item


REQUEST_PREFIX = b'{"type":"request",'


def summary(directory):
    """Sessions, segments, bytes on disk and exchanges (request records) of a transcript directory.

    Request records are counted by their line prefix (every record starts
    with its type), so a large transcript is read once without parsing.
    """
    files = segments(directory)
    out = {"segments": len(files), "bytes": 0, "sessions": sorted({segment_key(p)[0] for p in files}), "exchanges": 0}
    for path in files:
        try:
            out["bytes"] += path.stat().st_size
            with (gzip.open(path, "rb") if path.name.endswith(".gz") else open(path, "rb")) as stream:
                out["exchanges"] += sum(1 for line in stream if line.startswith(REQUEST_PREFIX))
        except (OSError, EOFError):  # deleted or compressed meanwhile, or a damaged copy
            continue
    return out
