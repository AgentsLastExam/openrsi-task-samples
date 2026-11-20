#!/usr/bin/env python3
"""relayd: the in sandbox half of the model only relay, protocol d153r/2.

DESIGN_v3 5.5 and 4.6. A SWE-V agent sandbox has network ``none``; the
scaffold (OpenHands SDK 1.17.0 through LiteLLM) calls its model at
``http://127.0.0.1:<P>/s/<sid>``, the same URL form as the reference's
reverse tunnel, where ``P`` is the shard proxy's port. relayd listens
there and carries the scaffold's HTTP bytes, unchanged, to the Judge over
the broker's exec API; the Judge posts them to the real NeMo Evaluator
proxy and sends the proxy's answer back.

Runs as ``/opt/miniconda3/bin/python3.11 -I -S /opt/d153/relayd.py ...``
with the standard library only; ``frames.py`` (the codec) sits next to it.

Subcommands:

``run --port P --sid S``
    The daemon (one long lived exec). Answers inside the own session what
    the NeMo Evaluator proxy answers without the model (``adapters/
    proxy.py:167-172``): ``GET /health`` 200 ``{"status":"ok"}``, any other
    GET and any method other than POST 405 ``{"error":"Method not
    allowed"}``, with uvicorn's header layout. ``POST /s/<S>/...`` is sent
    up as a REQ frame and answered with the Judge's downlink message; a
    POST naming another session or no session is refused with 404
    (disclosed delta D19). A client that closes its connection before the
    answer makes a CANCEL frame. Frames go to stdout; before ``ROTATE_AT``
    bytes relayd switches to the spill file (read by ``tail`` execs) and
    keeps reminding the Judge with SPILL frames on stdout. A RESEND
    message re-emits frames from the ring.
``put --id N``
    Hands one downlink message (base64 in ``$D153_MSG``, option A) to the
    daemon over its Unix socket; exit 0 when the daemon accepted it.
``tail --offset O --limit L --pid PID``
    Copies whole frame lines of the spill file from byte ``O`` to stdout,
    at most ``L`` bytes, then exits 0 (the Judge starts the next one); exits
    after a BYE line, or with 3 once the daemon is gone and the file is
    read to its end.
``selftest``
    Prints the interpreter and the modules loaded, to prove the standard
    library only rule in the target image.

Option B messages arrive as ``<name>.z`` plus ``<name>.ok`` (the sha256 of
the ``.z`` file) in ``<run dir>/drop``; relayd polls every 20 ms and
answers with an ACK frame.
"""

from __future__ import annotations

import argparse
import base64
import collections
import hashlib
import http
import json
import os
import select
import signal
import socket
import struct
import sys
import threading
import time
from email.utils import formatdate
from urllib.parse import unquote, urlsplit


def _load_frames():
    if __package__:
        from . import frames

        return frames
    import importlib.util

    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location("d153r_frames", os.path.join(here, "frames.py"))
    if spec is None or spec.loader is None:
        raise SystemExit("relayd: frames.py not found next to relayd.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["d153r_frames"] = module
    spec.loader.exec_module(module)
    return module


F = _load_frames()

DEFAULT_RUN_DIR = "/opt/d153/run"
HEAD_MAX = 64 * 1024
HEALTH_BODY = b'{"status":"ok"}'
NOT_ALLOWED_BODY = b'{"error":"Method not allowed"}'
REFUSED_BODY = (b'{"error":{"message":"Not found","type":"invalid_request_error",'
                b'"code":"relay_not_forwarded"}}')
EXIT_BIND = 4
MAX_CONNECTIONS = 1024


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _status_line(code: int) -> str:
    try:
        phrase = http.HTTPStatus(code).phrase
    except ValueError:
        phrase = ""
    return f"HTTP/1.1 {code} {phrase}"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat", "rb") as stream:
            return stream.read().split(b") ", 1)[1][:1] != b"Z"
    except (OSError, IndexError):
        return True


# Uplink.


class Uplink:
    """Numbered frames to stdout, then to the spill file; a resend ring."""

    def __init__(self, run_dir: str, rotate_at: int, ring_bytes: int, out_fd: int = 1) -> None:
        self.lock = threading.RLock()
        self.seq = 0
        self.out_fd = out_fd
        self.out_bytes = 0
        self.rotate_at = rotate_at
        self.stdout_cap = rotate_at + F.STDOUT_RESERVE
        self.spill_path = os.path.join(run_dir, F.SPILL_NAME)
        self.spill_fd = -1
        self.spill_line = b""
        self.ring: collections.deque = collections.deque()
        self.ring_size = 0
        self.ring_max = ring_bytes
        self.history: collections.deque = collections.deque(maxlen=F.HISTORY)
        self.resent = 0
        self.broken = False

    def _remember(self, seq: int, line: bytes) -> None:
        self.ring.append((seq, line))
        self.ring_size += len(line)
        while self.ring_size > self.ring_max and len(self.ring) > F.RING_MIN_FRAMES:
            _, old = self.ring.popleft()
            self.ring_size -= len(old)

    def _stdout(self, line: bytes) -> None:
        _write_all(self.out_fd, line)
        self.out_bytes += len(line)

    def _sink(self, line: bytes) -> None:
        if self.spill_fd < 0 and self.out_bytes + len(line) > self.rotate_at:
            self._open_spill()
        if self.spill_fd < 0:
            self._stdout(line)
        else:
            _write_all(self.spill_fd, line)

    def _open_spill(self) -> None:
        self.seq += 1
        payload = F.dumps({"file": F.SPILL_NAME, "first": self.seq + 1})
        line = F.encode_line(self.seq, "SPILL", "-", payload)
        self._remember(self.seq, line)
        self.spill_fd = os.open(self.spill_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        self.spill_line = line
        self._stdout(line)

    def emit(self, ftype: str, fid: str, payload: bytes) -> int:
        with self.lock:
            line = F.encode_line(self.seq + 1, ftype, fid, payload)
            if self.spill_fd < 0 and self.out_bytes + len(line) > self.rotate_at:
                # The SPILL frame takes the next number, so every frame after
                # it (in the spill file) has a higher one.
                self._open_spill()
                line = F.encode_line(self.seq + 1, ftype, fid, payload)
            self.seq += 1
            self._remember(self.seq, line)
            self._sink(line)
            return self.seq

    def emit_json(self, ftype: str, fid: str, value: dict) -> int:
        return self.emit(ftype, fid, F.dumps(value))

    def emit_req(self, rid: int, method: str, target: str, version: str, headers: list, body: bytes) -> None:
        """REQ frames of one request; the delta base choice, the frames and
        the history update happen under one lock, so the Judge's history
        (rebuilt in sequence order) is always the same as ours."""
        with self.lock:
            payload = F.req_payload(method, target, version, headers, body, self.history)
            for fid, part in F.split_parts(rid, payload):
                self.emit("REQ", fid, part)
            self.history.append((rid, body))

    def remind(self) -> None:
        """The SPILL frame again on stdout (same seq), while room is left, so
        a Judge that lost it still finds the spill file."""
        with self.lock:
            if self.spill_line and self.out_bytes + len(self.spill_line) <= self.stdout_cap:
                self._stdout(self.spill_line)

    def resend(self, from_seq: int) -> bool:
        with self.lock:
            if not self.ring or self.ring[0][0] > from_seq:
                oldest = self.ring[0][0] if self.ring else None
                self.emit_json("STAT", "-", {"ev": "resend_miss", "from": from_seq, "oldest": oldest})
                return False
            lines = [line for seq, line in self.ring if seq >= from_seq]
            for line in lines:
                self._sink(line)
            self.resent += len(lines)
            return True


# HTTP side.


class BadRequest(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class ClientRequest:
    __slots__ = ("method", "target", "version", "headers", "body", "keep_alive", "close_header", "t_read")

    def __init__(self) -> None:
        self.method = self.target = self.version = ""
        self.headers: list = []
        self.body = b""
        self.keep_alive = True
        self.close_header = False
        self.t_read = 0.0


class Connection:
    """One client connection: HTTP/1.1 requests read off a socket."""

    def __init__(self, sock: socket.socket, timeout: float = 600.0) -> None:
        self.sock = sock
        self.buf = bytearray()
        self.timeout = timeout

    def _fill(self, timeout: float | None) -> bool:
        self.sock.settimeout(timeout)
        try:
            data = self.sock.recv(65536)
        except socket.timeout:
            raise
        except OSError:
            return False
        if not data:
            return False
        self.buf += data
        return True

    def read_head(self, idle: float) -> bytes | None:
        first = True
        while True:
            end = self.buf.find(b"\r\n\r\n")
            if end >= 0:
                head = bytes(self.buf[:end])
                del self.buf[:end + 4]
                return head
            if len(self.buf) > HEAD_MAX:
                raise BadRequest(431, "request head too large")
            try:
                ok = self._fill(idle if (first and not self.buf) else self.timeout)
            except socket.timeout:
                if not self.buf:
                    return None
                raise BadRequest(408, "request head timed out")
            first = False
            if not ok:
                if self.buf:
                    raise BadRequest(400, "connection closed inside a request head")
                return None

    def read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            if not self._fill(self.timeout):
                raise BadRequest(400, "connection closed inside a body")
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def read_line(self) -> bytes:
        while True:
            end = self.buf.find(b"\r\n")
            if end >= 0:
                line = bytes(self.buf[:end])
                del self.buf[:end + 2]
                return line
            if len(self.buf) > HEAD_MAX or not self._fill(self.timeout):
                raise BadRequest(400, "bad chunked body")

    def read_request(self, idle: float, on_continue) -> ClientRequest | None:
        head = self.read_head(idle)
        if head is None:
            return None
        req = ClientRequest()
        lines = head.split(b"\r\n")
        try:
            parts = lines[0].decode("latin-1").split(" ")
        except UnicodeDecodeError:  # pragma: no cover (latin-1 decodes every byte)
            raise BadRequest(400, "bad request line")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            raise BadRequest(400, "bad request line")
        req.method, req.target, req.version = parts
        for raw in lines[1:]:
            if raw[:1] in (b" ", b"\t"):
                raise BadRequest(400, "obsolete header folding")
            line = raw.decode("latin-1")
            name, sep, value = line.partition(":")
            if not sep or not F._TOKEN_RE.match(name):
                raise BadRequest(400, "bad header line")
            req.headers.append(line)
        lengths = [h.split(":", 1)[1].strip() for h in req.headers if F.header_name(h) == "content-length"]
        codings = [h.split(":", 1)[1].strip().lower() for h in req.headers
                   if F.header_name(h) == "transfer-encoding"]
        connection = [token.strip().lower() for h in req.headers if F.header_name(h) == "connection"
                      for token in h.split(":", 1)[1].split(",")]
        req.close_header = any(F.header_name(h) == "connection" and h.split(":", 1)[1].strip() == "close"
                               for h in req.headers)
        if req.version == "HTTP/1.0":
            req.keep_alive = "keep-alive" in connection
        else:
            req.keep_alive = "close" not in connection
        expect = any(F.header_name(h) == "expect" and h.split(":", 1)[1].strip().lower() == "100-continue"
                     for h in req.headers)
        if codings:
            if lengths or codings[-1] != "chunked":
                raise BadRequest(400, "unsupported transfer encoding")
            if expect:
                on_continue(req)
            req.body = self._read_chunked()
        elif lengths:
            if len(set(lengths)) != 1 or not lengths[0].isdigit():
                raise BadRequest(400, "bad content length")
            size = int(lengths[0])
            if size > F.MAX_BODY:
                raise BadRequest(413, "body too large")
            if expect and size:
                on_continue(req)
            req.body = self.read_exact(size)
        req.t_read = time.monotonic()
        return req

    def _read_chunked(self) -> bytes:
        body = bytearray()
        while True:
            size_line = self.read_line().split(b";", 1)[0].strip()
            try:
                size = int(size_line, 16)
            except ValueError:
                raise BadRequest(400, "bad chunk size")
            if size == 0:
                while self.read_line():
                    pass
                return bytes(body)
            if len(body) + size > F.MAX_BODY:
                raise BadRequest(413, "body too large")
            body += self.read_exact(size)
            if self.read_exact(2) != b"\r\n":
                raise BadRequest(400, "bad chunk end")


class Pending:
    __slots__ = ("rid", "event", "msg", "t_read")

    def __init__(self, rid: int, t_read: float) -> None:
        self.rid = rid
        self.event = threading.Event()
        self.msg = None
        self.t_read = t_read


def local_route(method: str, target: str, sid: str):
    """What relayd does with a request: ``("forward",)`` or ``(status, body)``."""
    if method == "POST":
        if F.forward_session(method, target) == sid:
            return ("forward",)
        return (404, REFUSED_BODY)
    path = target
    if target.startswith(("http://", "https://")):
        path = urlsplit(target).path or "/"
    path = path.split("?", 1)[0]
    if "%" in path:
        path = unquote(path)
    if method == "GET" and path == "/health":
        return (200, HEALTH_BODY)
    return (405, NOT_ALLOWED_BODY)


def local_response(method: str, status: int, body: bytes, close: bool) -> bytes:
    """What uvicorn writes for a Starlette ``JSONResponse`` from the proxy."""
    lines = [_status_line(status), f"date: {formatdate(usegmt=True)}", "server: uvicorn",
             f"content-length: {len(body)}", "content-type: application/json"]
    if close:
        lines.append("connection: close")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    return head if method == "HEAD" else head + body


class Relayd:
    def __init__(self, args) -> None:
        self.args = args
        self.sid = args.sid
        self.port = args.port
        self.run_dir = os.path.abspath(args.run_dir)
        self.drop_dir = os.path.join(self.run_dir, F.DROP_DIR)
        self.uplink = Uplink(self.run_dir, args.rotate_at, args.ring)
        self.lock = threading.Lock()
        self.pending: dict = {}
        self.next_rid = 0
        self.stop = threading.Event()
        self.exit_code = 0
        self.conns = 0
        self.counts = collections.Counter()
        self.inst = os.urandom(6).hex()

    # Startup.
    def _bind_tcp(self) -> socket.socket:
        deadline = time.monotonic() + self.args.bind_wait
        while True:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", self.port))
                sock.listen(128)
                return sock
            except OSError as error:
                sock.close()
                if time.monotonic() > deadline:
                    raise error
                time.sleep(0.2)

    def _bind_ctl(self) -> socket.socket:
        """After the TCP port is ours: a start that fails to bind never
        touches a live instance's socket, spill file or drop directory."""
        for name in (F.CTL_NAME, F.SPILL_NAME):
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass
        for entry in os.listdir(self.drop_dir):
            try:
                os.unlink(os.path.join(self.drop_dir, entry))
            except OSError:
                pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(F.CTL_NAME)
        os.chmod(F.CTL_NAME, 0o600)
        sock.listen(64)
        return sock

    def serve(self) -> int:
        try:
            os.makedirs(self.drop_dir, exist_ok=True)
            os.chdir(self.run_dir)
            tcp = self._bind_tcp()
            ctl = self._bind_ctl()
            with open(F.PID_NAME + ".tmp", "w") as stream:
                stream.write(str(os.getpid()))
            os.replace(F.PID_NAME + ".tmp", F.PID_NAME)
        except OSError as error:
            self.uplink.emit_json("BYE", "-", {"why": "bind", "errno": error.errno, "error": str(error)[:200]})
            return EXIT_BIND
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        self.uplink.emit_json("HELLO", "-", {
            "proto": F.PROTOCOL, "pid": os.getpid(), "port": self.port, "sid": self.sid, "inst": self.inst,
            "python": sys.version.split()[0], "rotate_at": self.args.rotate_at, "ring": self.args.ring,
            "history": F.HISTORY, "a_max": F.A_MAX})
        for target, name in ((self._accept_tcp, "tcp"), (self._accept_ctl, "ctl"),
                             (self._poll_drop, "drop"), (self._heartbeat, "hb")):
            threading.Thread(target=target, args=((tcp,) if name == "tcp" else (ctl,) if name == "ctl" else ()),
                             name=f"relayd-{name}", daemon=True).start()
        while not self.stop.wait(1.0):
            pass
        try:
            self.uplink.emit_json("BYE", "-", {"why": "stop", "rc": self.exit_code})
        except OSError:
            pass
        return self.exit_code

    def fatal(self, why: str) -> None:
        self.exit_code = 1
        try:
            self.uplink.emit_json("BYE", "-", {"why": why[:300]})
        except OSError:
            pass
        os._exit(1)

    def emit(self, ftype: str, fid: str, value: dict) -> None:
        try:
            self.uplink.emit_json(ftype, fid, value)
        except OSError as error:  # stdout gone: nobody reads us any more
            self.fatal(f"uplink: {error}")

    # Threads.
    def _accept_tcp(self, tcp: socket.socket) -> None:
        while not self.stop.is_set():
            try:
                sock, _ = tcp.accept()
            except OSError:
                time.sleep(0.05)
                continue
            with self.lock:
                if self.conns >= MAX_CONNECTIONS:
                    sock.close()
                    continue
                self.conns += 1
                self.counts["accepted"] += 1
            threading.Thread(target=self._client, args=(sock,), daemon=True).start()

    def _accept_ctl(self, ctl: socket.socket) -> None:
        while not self.stop.is_set():
            try:
                sock, _ = ctl.accept()
            except OSError:
                time.sleep(0.05)
                continue
            threading.Thread(target=self._ctl_client, args=(sock,), daemon=True).start()

    def _heartbeat(self) -> None:
        while not self.stop.wait(self.args.heartbeat):
            with self.lock:
                pending, conns = len(self.pending), self.conns
            self.emit("STAT", "-", {"ev": "hb", "pending": pending, "conns": conns, "reqs": self.counts["req"],
                                    "accepted": self.counts["accepted"], "local": self.counts["local"],
                                    "cancels": self.counts["cancel"]})
            try:
                self.uplink.remind()
            except OSError as error:
                self.fatal(f"uplink: {error}")

    def _poll_drop(self) -> None:
        """Option B: ``<name>.z`` plus its ``<name>.ok`` marker (extracted
        after the data file, so the data is complete once the marker is
        there), sha256 checked."""
        seen_partial: dict = {}
        while not self.stop.wait(0.02):
            try:
                names = os.listdir(self.drop_dir)
            except OSError:
                continue
            for name in names:
                if not name.endswith(".ok"):
                    if name.endswith(".z") and name[:-2] + ".ok" not in names:
                        first = seen_partial.setdefault(name, time.monotonic())
                        if time.monotonic() - first > 300:
                            self._unlink(name)
                            seen_partial.pop(name, None)
                    elif not name.endswith(".z"):
                        self._unlink(name)
                    continue
                stem = name[:-3]
                seen_partial.pop(stem + ".z", None)
                try:
                    with open(os.path.join(self.drop_dir, name), "rb") as stream:
                        want = stream.read(200).strip().decode("ascii", "replace")
                    with open(os.path.join(self.drop_dir, stem + ".z"), "rb") as stream:
                        blob = stream.read(F.MAX_BODY + F.MAX_HEAD_JSON + 1)
                except OSError:
                    blob, want = None, ""
                self._unlink(name)
                self._unlink(stem + ".z")
                if blob is None or hashlib.sha256(blob).hexdigest() != want:
                    self.counts["drop_bad"] += 1
                    self.emit("STAT", "-", {"ev": "drop_bad", "file": stem[:80]})
                    continue
                ok, why, rid = self.deliver_blob(blob, None, "B")
                if not ok:
                    self.emit("STAT", "-", {"ev": "drop_rejected", "file": stem[:80], "why": why})

    def _unlink(self, name: str) -> None:
        try:
            os.unlink(os.path.join(self.drop_dir, name))
        except OSError:
            pass

    def _ctl_client(self, sock: socket.socket) -> None:
        """Option A: ``put`` sends ``<len 4 bytes><json {id}>`` then the
        message; the reply is ``OK`` or ``ER <why>``."""
        try:
            reader = Connection(sock, timeout=10.0)
            size = struct.unpack(">I", reader.read_exact(4))[0]
            if size > 4096:
                raise BadRequest(400, "bad put header")
            meta = json.loads(reader.read_exact(size))
            length = meta.get("len")
            if type(length) is not int or not 0 < length <= F.MAX_BODY + F.MAX_HEAD_JSON:
                raise BadRequest(400, "bad put length")
            blob = reader.read_exact(length)
            ok, why, _ = self.deliver_blob(blob, meta.get("id"), "A")
            sock.sendall(b"OK\n" if ok else b"ER " + why.encode()[:200] + b"\n")
        except (OSError, ValueError, BadRequest) as error:
            try:
                sock.sendall(b"ER " + str(error).encode()[:200] + b"\n")
            except OSError:
                pass
        finally:
            sock.close()

    # Delivery.
    def deliver_blob(self, blob: bytes, expect_id, via: str):
        try:
            header, body = F.decode_msg(blob)
        except F.FrameError as error:
            self.counts["msg_bad"] += 1
            return False, f"bad message: {error}", None
        rid = header["id"]
        if expect_id is not None and expect_id != rid:
            return False, "id mismatch", rid
        if header["kind"] == "resend":
            self.counts["resend"] += 1
            try:
                return self.uplink.resend(header["from"]), "resent", 0
            except OSError as error:
                self.fatal(f"uplink: {error}")
        with self.lock:
            pending = self.pending.pop(rid, None)
        if pending is None:
            self.emit("ACK", str(rid), {"via": via, "ok": False, "why": "unknown id"})
            return False, "unknown id", rid
        pending.msg = (header, body)
        pending.event.set()
        self.emit("ACK", str(rid), {"via": via, "ok": True})
        return True, "ok", rid

    # Client connections.
    def _client(self, sock: socket.socket) -> None:
        conn = Connection(sock)

        def on_continue(req) -> None:
            if local_route(req.method, req.target, self.sid) == ("forward",):
                sock.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")

        # uvicorn starts its keep alive timer only after a response, so the
        # first request of a connection gets the long read timeout instead.
        idle = conn.timeout
        try:
            while not self.stop.is_set():
                try:
                    req = conn.read_request(idle, on_continue)
                    idle = self.args.keepalive
                except BadRequest as error:
                    self._send_bad(sock, error)
                    return
                except (OSError, socket.timeout):
                    return
                if req is None:
                    return
                route = local_route(req.method, req.target, self.sid)
                if route != ("forward",):
                    status, body = route
                    key = "refused" if status == 404 else "local"
                    self.counts[key] += 1
                    self.emit("STAT", "-", {"ev": key, "method": req.method[:16], "target": req.target[:256],
                                            "status": status})
                    sock.sendall(local_response(req.method, status, body, req.close_header))
                    if req.close_header or not req.keep_alive:
                        return
                    continue
                answer = self._forward(sock, req)
                if answer is None:
                    return
                header, body = answer
                if header["kind"] == "abort":
                    self.counts["abort"] += 1
                    return
                lines = F.framed_headers(header["headers"], header["status_line"], len(body))
                data = (header["status_line"] + "\r\n" + "".join(line + "\r\n" for line in lines)
                        + "\r\n").encode("latin-1") + body
                sent = True
                try:
                    sock.sendall(data)
                except OSError:
                    sent = False
                self.emit("STAT", str(header["id"]), {
                    "ev": "done", "ms": round((time.monotonic() - req.t_read) * 1000, 1),
                    "bytes": len(data), "sent": sent})
                closing = any(F.header_name(h) == "connection" and "close" in h.split(":", 1)[1].lower()
                              for h in lines)
                if not sent or closing or not req.keep_alive:
                    return
        finally:
            with self.lock:
                self.conns -= 1
            try:
                sock.close()
            except OSError:
                pass

    def _send_bad(self, sock: socket.socket, error: BadRequest) -> None:
        msg = str(error).encode("ascii", "replace")
        head = (f"{_status_line(error.status)}\r\ndate: {formatdate(usegmt=True)}\r\nserver: uvicorn\r\n"
                f"content-type: text/plain; charset=utf-8\r\ncontent-length: {len(msg)}\r\n"
                "connection: close\r\n\r\n").encode("latin-1")
        try:
            sock.sendall(head + msg)
        except OSError:
            pass
        self.counts["bad"] += 1

    def _forward(self, sock: socket.socket, req: ClientRequest):
        with self.lock:
            self.next_rid += 1
            rid = self.next_rid
            pending = Pending(rid, req.t_read)
            self.pending[rid] = pending
        self.counts["req"] += 1
        try:
            self.uplink.emit_req(rid, req.method, req.target, req.version, req.headers, req.body)
        except OSError as error:
            self.fatal(f"uplink: {error}")
        except F.FrameError as error:
            with self.lock:
                self.pending.pop(rid, None)
            self._send_bad(sock, BadRequest(413, str(error)))
            return None
        while not pending.event.wait(0.25):
            if self.stop.is_set():
                return None
            if self._client_gone(sock):
                with self.lock:
                    still = self.pending.pop(rid, None)
                if still is None:  # answered meanwhile
                    break
                self.counts["cancel"] += 1
                self.emit("CANCEL", str(rid), {"why": "client closed"})
                return None
        return pending.msg

    @staticmethod
    def _client_gone(sock: socket.socket) -> bool:
        try:
            readable, _, _ = select.select([sock], [], [], 0)
            if not readable:
                return False
            return sock.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True


# Subcommands.


def cmd_run(args) -> int:
    return Relayd(args).serve()


def cmd_put(args) -> int:
    raw = os.environ.get(F.MSG_ENV, "")
    try:
        blob = base64.b64decode(raw, validate=True)
    except ValueError:
        print("put: bad message encoding", file=sys.stderr)
        return 4
    if not blob:
        print("put: empty message", file=sys.stderr)
        return 4
    meta = json.dumps({"id": args.id, "len": len(blob)}).encode()
    try:
        os.chdir(args.run_dir)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(30.0)
        sock.connect(F.CTL_NAME)
    except OSError as error:
        print(f"put: relayd unreachable: {error}", file=sys.stderr)
        return 3
    try:
        sock.sendall(struct.pack(">I", len(meta)) + meta + blob)
        reply = b""
        while not reply.endswith(b"\n"):
            chunk = sock.recv(512)
            if not chunk:
                break
            reply += chunk
    except OSError as error:
        print(f"put: {error}", file=sys.stderr)
        return 3
    finally:
        sock.close()
    if reply.startswith(b"OK"):
        return 0
    sys.stderr.write("put: " + reply.decode("ascii", "replace"))
    return 2


def cmd_tail(args) -> int:
    path = os.path.join(args.run_dir, F.SPILL_NAME)
    deadline = time.monotonic() + 30
    while not os.path.exists(path):
        if time.monotonic() > deadline:
            return 3
        time.sleep(0.02)
    pid = args.pid
    if not pid:
        try:
            with open(os.path.join(args.run_dir, F.PID_NAME)) as stream:
                pid = int(stream.read().strip() or 0)
        except (OSError, ValueError):
            pid = 0
    written = 0
    with open(path, "rb") as stream:
        offset = args.offset
        if offset > 0:
            stream.seek(offset - 1)
            if stream.read(1) != b"\n":
                stream.readline()  # resynchronize at the next line start
        buf = b""
        idle_since = None
        while True:
            chunk = stream.read(1024 * 1024)
            if chunk:
                idle_since = None
                buf += chunk
                while True:
                    end = buf.find(b"\n")
                    if end < 0:
                        break
                    line, buf = buf[:end + 1], buf[end + 1:]
                    if written and written + len(line) > args.limit:
                        return 0
                    _write_all(1, line)
                    written += len(line)
                    if F.frame_type_of(line) == "BYE":
                        return 0
                continue
            if not _pid_alive(pid):
                if idle_since is None:
                    idle_since = time.monotonic()
                elif time.monotonic() - idle_since > 0.5:
                    return 3
            time.sleep(0.02)


def cmd_selftest(args) -> int:
    stdlib = getattr(sys, "stdlib_module_names", frozenset())
    loaded = sorted(name.split(".")[0] for name in sys.modules)
    foreign = sorted({name for name in loaded if name not in stdlib and name not in (
        "__main__", "d153r_frames", "frames", "builtins", "sys")})
    print(json.dumps({"python": sys.version.split()[0], "executable": sys.executable,
                      "flags": {"isolated": sys.flags.isolated, "no_site": sys.flags.no_site},
                      "frames": F.PROTOCOL, "non_stdlib_modules": foreign, "site_loaded": "site" in sys.modules}))
    return 0 if not foreign else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="relayd.py", description="d153r/2 model only relay (in sandbox half)")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--port", type=int, required=True)
    run.add_argument("--sid", required=True)
    run.add_argument("--run-dir", default=DEFAULT_RUN_DIR)
    run.add_argument("--rotate-at", type=int, default=F.ROTATE_AT)
    run.add_argument("--ring", type=int, default=F.RING_BYTES)
    run.add_argument("--heartbeat", type=float, default=5.0)
    run.add_argument("--keepalive", type=float, default=5.0, help="idle keep alive seconds (uvicorn's default)")
    run.add_argument("--bind-wait", type=float, default=10.0)
    put = sub.add_parser("put")
    put.add_argument("--id", type=int, required=True)
    put.add_argument("--run-dir", default=DEFAULT_RUN_DIR)
    tail = sub.add_parser("tail")
    tail.add_argument("--offset", type=int, default=0)
    tail.add_argument("--limit", type=int, default=F.TAIL_LIMIT)
    tail.add_argument("--pid", type=int, default=0)
    tail.add_argument("--run-dir", default=DEFAULT_RUN_DIR)
    sub.add_parser("selftest")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        if not F.SESSION_RE.match(f"/s/{args.sid}") or not 0 < args.port < 65536:
            print("relayd: bad --sid or --port", file=sys.stderr)
            return 2
        return cmd_run(args)
    if args.command == "put":
        return cmd_put(args)
    if args.command == "tail":
        return cmd_tail(args)
    return cmd_selftest(args)


if __name__ == "__main__":
    sys.exit(main())
