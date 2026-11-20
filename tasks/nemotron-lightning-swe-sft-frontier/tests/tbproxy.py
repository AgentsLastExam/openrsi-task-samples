"""The Terminal-Bench 2.1 phase's token proxy (V3_PLAN.md, Judge design
item 4; WP-v3-5).

Every model call of a Terminal-Bench 2.1 trial leaves its sandbox through the
d153 model relay (protocol d153r/2) in ``session`` mode: relayd in the
sandbox accepts only ``POST /s/<sid>/...`` for the trial's own session id,
and the relay channel in the runner process sends the request target
unchanged to this proxy. The proxy is the phase's counterpart of the NeMo
Evaluator adapter proxy of the SWE-bench Verified shards with its
``d153_ledger_tag`` interceptor (``d153nel/ledger_tag.py``):

* it serves ``POST /s/<sid>/v1/chat/completions`` only (the Pi agent's
  ``openai-completions`` API), for the session ids the phase planned; any
  other method, path or session is answered 404 and never reaches the
  server;
* it sets ``x-request-id`` to ``<sid>.<seq:06d>.<8 hex>`` (``seq`` counts
  the session's calls from 1), which the engine uses as the base of its
  request id, so the engine side ledger (``ledger.py``) attributes every
  sampled token to the session; no client header but ``Content-Type`` and
  ``Accept`` is passed on (so neither a client ``x-request-id`` nor an
  ``x-data-parallel-rank``, which would pin calls to one engine);
* it appends ``{"sid", "key", "t"}`` to its tag log (``O_APPEND``) before
  the call is sent;
* with an evidence directory (the Judge's phases), it keeps the evidence of
  the deny rule (``tb21.scan_evidence``) in ``<dir>/<sid>.jsonl``, outside
  every sandbox: before the call is sent, the request's messages that the
  session's previous request did not hold (all of them, marked ``reset``,
  when the earlier ones changed); after it, the answer's status and its
  assistant message (from a whole JSON answer or from server sent events).
  A body that is not a JSON object with a ``messages`` list is refused
  (400), and a call whose evidence cannot be written is answered 503 and
  never sent, so no model call reaches the server unrecorded;
* it forwards the body unchanged to ``<server>/v1/chat/completions``,
  reads the whole answer and returns it with its status and content type
  (the relay channel reads every answer whole anyway).

Standard library only, in the Judge's own interpreter; it binds 127.0.0.1
only, so it is reached from the runner process and from nowhere else.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

ENDPOINT = "/v1/chat/completions"
SID_RE = re.compile(r"^[0-9a-f]{1,64}$")
TARGET_RE = re.compile(r"^/s/([0-9a-f]{1,64})(/[^?#]*)$")
MAX_BODY = 64 << 20               # one request body (a 262144 token context is far below)
UPSTREAM_TIMEOUT_SEC = 3600.0     # one model call (32768 output tokens at tens of tokens per second)
NOT_FOUND = b'{"error":"not found: the Judge proxy serves POST /s/<sid>/v1/chat/completions only"}'
BAD_BODY = b'{"error":"a chat completions request is a JSON object with a messages list"}'
RAW_LIMIT = 4 << 20               # an answer the proxy cannot parse is kept whole up to this size


def _canonical(message: object) -> str:
    return json.dumps(message, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(canon: list[str]) -> str:
    return hashlib.sha256("\n".join(canon).encode("utf-8", "replace")).hexdigest()


def assistant_message(ctype: str, data: bytes) -> dict | None:
    """The assistant message of a chat completions answer: the first
    choice's ``message`` of a JSON answer, or the ``delta`` fields of server
    sent events joined (content, reasoning and each tool call's name and
    arguments by index). None when the answer is neither."""
    text = data.decode("utf-8", "replace")
    if "event-stream" in (ctype or "") or text.lstrip().startswith("data:"):
        content, reasoning = [], []
        calls: dict[int, dict] = {}
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                chunk = json.loads(payload)
            except ValueError:
                return None
            for choice in (chunk.get("choices") or []) if isinstance(chunk, dict) else []:
                delta = choice.get("delta") if isinstance(choice, dict) else None
                if not isinstance(delta, dict):
                    continue
                if isinstance(delta.get("content"), str):
                    content.append(delta["content"])
                for key in ("reasoning_content", "reasoning"):
                    if isinstance(delta.get(key), str):
                        reasoning.append(delta[key])
                for call in delta.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    entry = calls.setdefault(int(call.get("index") or 0), {"name": "", "arguments": ""})
                    function = call.get("function") or {}
                    entry["name"] += str(function.get("name") or "")
                    entry["arguments"] += str(function.get("arguments") or "")
        return {"role": "assistant", "content": "".join(content), "reasoning_content": "".join(reasoning),
                "tool_calls": [{"type": "function", "function": calls[k]} for k in sorted(calls)]}
    try:
        answer = json.loads(text)
    except ValueError:
        return None
    choices = answer.get("choices") if isinstance(answer, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    return message if isinstance(message, dict) else None


def make_key(sid: str, seq: int) -> str:
    """The ledger key of a call (the format of ``d153nel/ledger_tag.py``)."""
    return f"{sid}.{seq:06d}.{secrets.token_hex(4)}"


class TokenProxy:
    """See the module docstring. ``upstream`` is the model server's base URL
    (``http://127.0.0.1:<port>``), ``sessions`` the planned session ids."""

    def __init__(self, upstream: str, tag_log: Path, sessions: Iterable[str], *, host: str = "127.0.0.1",
                 port: int = 0, timeout: float = UPSTREAM_TIMEOUT_SEC, evidence_dir: Path | None = None) -> None:
        parts = urlsplit(upstream)
        if parts.scheme != "http" or not parts.hostname or parts.path.strip("/") or parts.query:
            raise ValueError("the upstream must be http://host:port without a path")
        self.upstream = (parts.hostname, parts.port or 80)
        self.sessions = frozenset(sessions)
        bad = [s for s in self.sessions if not SID_RE.fullmatch(s)]
        if bad or not self.sessions:
            raise ValueError("session ids must be 1 to 64 lowercase hex digits, at least one")
        self.tag_log = Path(tag_log)
        self.timeout = float(timeout)
        self._fd = os.open(self.tag_log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        self._lock = threading.Lock()
        self._seq: dict[str, int] = {}
        self._seen: dict[str, tuple[int, str]] = {}   # per session: messages already recorded and their digest
        self.evidence_dir = Path(evidence_dir) if evidence_dir is not None else None
        self.counts = {"calls": 0, "refused": 0, "upstream_errors": 0, "evidence_errors": 0}
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002 (no request log: item names stay private)
                return

            def _reply(self, status: int, body: bytes, ctype: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _refuse(self) -> None:
                with proxy._lock:
                    proxy.counts["refused"] += 1
                length = self.headers.get("Content-Length")
                if length and length.isdigit() and int(length) <= MAX_BODY:
                    self.rfile.read(int(length))
                self.close_connection = True
                self._reply(404, NOT_FOUND)

            def do_GET(self) -> None:  # noqa: N802
                self._refuse()

            do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_GET  # noqa: N815

            def do_POST(self) -> None:  # noqa: N802
                match = TARGET_RE.fullmatch(self.path)
                length = self.headers.get("Content-Length")
                if (match is None or match.group(1) not in proxy.sessions or match.group(2) != ENDPOINT
                        or not length or not length.isdigit() or int(length) > MAX_BODY
                        or self.headers.get("Transfer-Encoding")):
                    self._refuse()
                    return
                body = self.rfile.read(int(length))
                status, ctype, data = proxy.forward(match.group(1), body, self.headers)
                self._reply(status, data, ctype)

        self._server = ThreadingHTTPServer((host, port), Handler)
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> str:
        self._thread = threading.Thread(target=self._server.serve_forever, name="d153-tb-proxy", daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=10)
        with self._lock:
            if self._fd >= 0:
                os.close(self._fd)
                self._fd = -1

    @staticmethod
    def messages(body: bytes) -> list | None:
        try:
            request = json.loads(body)
        except ValueError:
            return None
        messages = request.get("messages") if isinstance(request, dict) else None
        return messages if isinstance(messages, list) else None

    def _evidence(self, sid: str, record: dict) -> None:
        """Append one evidence record of ``sid`` (the caller holds the lock)."""
        assert self.evidence_dir is not None
        data = (json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8", "replace")
        fd = os.open(self.evidence_dir / f"{sid}.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            written = 0
            while written < len(data):
                written += os.write(fd, data[written:])
        finally:
            os.close(fd)

    def key_for(self, sid: str, body: bytes | None = None) -> str:
        """Next key of ``sid``, written to the tag log before it is used;
        with an evidence directory, the request's new messages are recorded
        first (an error leaves the call unsent)."""
        canon = messages = None
        if self.evidence_dir is not None:
            messages = self.messages(body or b"")
            if messages is None:
                raise ValueError("not a chat completions request")
            canon = [_canonical(m) for m in messages]
        with self._lock:
            if self._fd < 0:
                raise RuntimeError("the proxy is stopped")
            seq = self._seq.get(sid, 0) + 1
            if canon is not None and messages is not None:
                count, digest = self._seen.get(sid, (0, _digest([])))
                keep = count <= len(canon) and _digest(canon[:count]) == digest
                start = count if keep else 0
                try:
                    self._evidence(sid, {"kind": "request", "seq": seq, "t": time.time(), "reset": not keep,
                                         "messages": messages[start:]})
                except OSError:
                    self.counts["evidence_errors"] += 1
                    raise
                self._seen[sid] = (len(canon), _digest(canon))
            self._seq[sid] = seq
            key = make_key(sid, seq)
            data = (json.dumps({"sid": sid, "key": key, "t": time.time()}, separators=(",", ":")) + "\n").encode()
            written = 0
            while written < len(data):
                written += os.write(self._fd, data[written:])
            self.counts["calls"] += 1
        return key

    def _answer(self, sid: str, seq: int, status: int, ctype: str, data: bytes | None) -> None:
        if self.evidence_dir is None:
            return
        record: dict = {"kind": "response", "seq": seq, "status": status}
        if status == 200 and data is not None:
            message = assistant_message(ctype, data)
            if message is not None:
                record["message"] = message
            else:
                record["raw"] = data[:RAW_LIMIT].decode("utf-8", "replace")
        with self._lock:
            try:
                self._evidence(sid, record)
            except OSError:
                self.counts["evidence_errors"] += 1

    def forward(self, sid: str, body: bytes, headers) -> tuple[int, str, bytes]:
        try:
            key = self.key_for(sid, body)
        except RuntimeError:  # the phase ended: nothing reaches the server untagged
            return 503, "application/json", b'{"error":"the Terminal-Bench 2.1 phase has ended"}'
        except ValueError:  # not a chat completions request: never sent
            with self._lock:
                self.counts["refused"] += 1
            return 400, "application/json", BAD_BODY
        except OSError:  # no evidence, no call
            return 503, "application/json", b'{"error":"the Judge could not record the call"}'
        seq = int(key.split(".")[1])
        out = {"Content-Type": headers.get("Content-Type") or "application/json", "x-request-id": key,
               "Content-Length": str(len(body))}
        if headers.get("Accept"):
            out["Accept"] = headers["Accept"]
        conn = http.client.HTTPConnection(*self.upstream, timeout=self.timeout)
        try:
            conn.request("POST", ENDPOINT, body, out)
            reply = conn.getresponse()
            data = reply.read()
            ctype = reply.getheader("Content-Type") or "application/json"
            self._answer(sid, seq, reply.status, ctype, data)
            return reply.status, ctype, data
        except (OSError, http.client.HTTPException) as error:
            with self._lock:
                self.counts["upstream_errors"] += 1
            self._answer(sid, seq, 502, "", None)
            detail = json.dumps({"error": f"the model server did not answer: {type(error).__name__}"}).encode()
            return 502, "application/json", detail
        finally:
            conn.close()
