"""Recorded web replay for Work's dev verify (decision 13): the loopback
server of one offline verify sandbox, and the recorder that made its
recordings in an online one.

    python3.11 -I -S webreplayd.py serve  --root DIR --port P
    python3.11 -I -S webreplayd.py record --root DIR --port P [--upstream-ca FILE]

Both are HTTP proxies on loopback only, standard library only, and log one
JSON line per event on stderr (the census of what the verifier asked for).
The verify process reaches them through ``HTTP_PROXY`` and ``HTTPS_PROXY``
(``pymirror.web_replay_env``), so a plain HTTP request arrives in absolute
form (``GET http://host/path``) and an HTTPS request as ``CONNECT
host:port`` followed by TLS. Inside the tunnel the server presents a
certificate of a throwaway CA that the verify process trusts only through
its environment (``REQUESTS_CA_BUNDLE`` and ``SSL_CERT_FILE``).

``serve`` (in an offline verify sandbox of Work): ``DIR`` holds
``exchanges.json`` (the instance's replay archive, made by
``setup/build_mirror_lock.py web-assemble``) and ``tls/leaf.pem`` plus
``tls/leaf.key`` (a leaf for the recorded HTTPS hosts). A request is
matched by its method and absolute URL; the n-th request with the same key
gets the n-th recorded response (the last one once they run out): status,
reason, headers and body bytes exactly as recorded (body after transfer
decoding, content encoding kept), with ``Content-Length`` set for the body
and the hop by hop headers left out. A request that is not in the
recording, and a CONNECT to a host:port that is not, gets the fixed error:
status 502, header ``X-D153-Web-Replay: miss`` and a fixed one line body.
It never opens an outbound connection.

``record`` (in an online verify sandbox, operator tooling): every request
is forwarded to the real host (HTTPS verified against the system CA store,
or ``--upstream-ca``), the response is relayed to the client and the
exchange is appended to ``DIR/exchanges.jsonl``. The throwaway CA is made
in this process (``pymirror.Authority``, imported from the directory of
this file); its private key stays in memory, its certificate is written to
``DIR/tls/ca.pem`` before the server answers ``GET /__d153/ready``. A
CONNECT whose upstream cannot be reached gets status 502 and is recorded
as a failed connect.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import ipaddress
import json
import os
import socket
import socketserver
import ssl
import sys
import threading
import time
from urllib.parse import urlsplit

VERSION = "d153-webreplayd/1"
READY = "/__d153/ready"
MAX_LINE = 65536
MAX_HEADERS = 200
MAX_BODY = 256 << 20
IDLE_TIMEOUT = 120.0
UPSTREAM_TIMEOUT = 60.0
HOP_BY_HOP = frozenset({"connection", "keep-alive", "proxy-connection", "proxy-authenticate",
                        "proxy-authorization", "te", "trailer", "trailers", "transfer-encoding", "upgrade"})
REDACTED = frozenset({"authorization", "cookie", "proxy-authorization"})
MISS_STATUS = 502
MISS_REASON = "Bad Gateway"
MISS_BODY = b"d153 web replay: this request is not in the recording\n"
MISS_HEADERS = [["Content-Type", "text/plain; charset=utf-8"], ["X-D153-Web-Replay", "miss"]]
UPSTREAM_ERROR_HEADERS = [["Content-Type", "text/plain; charset=utf-8"], ["X-D153-Web-Record", "upstream-error"]]
NO_BODY_STATUS = frozenset({204, 304})


class BadRequest(Exception):
    """A request this server cannot parse; answered with 400 and closed."""


class Log:
    """One JSON object per line on a stream, thread safe."""

    def __init__(self, stream) -> None:
        self.stream = stream
        self.lock = threading.Lock()

    def write(self, **record) -> None:
        line = json.dumps({"t": round(time.time(), 3), **record}, sort_keys=True)
        with self.lock:
            try:
                self.stream.write(line + "\n")
                self.stream.flush()
            except (OSError, ValueError):
                pass


# == HTTP/1.1 framing ==


class Request:
    __slots__ = ("method", "target", "version", "headers", "body")

    def __init__(self, method: str, target: str, version: str, headers: list[tuple[str, str]], body: bytes) -> None:
        self.method, self.target, self.version, self.headers, self.body = method, target, version, headers, body

    def header(self, name: str) -> str | None:
        name = name.lower()
        for key, value in self.headers:
            if key.lower() == name:
                return value
        return None

    def wants_close(self) -> bool:
        tokens = {t.strip().lower() for t in (self.header("connection") or "").split(",")}
        if "close" in tokens:
            return True
        return self.version == "HTTP/1.0" and "keep-alive" not in tokens


def _line(stream) -> bytes:
    line = stream.readline(MAX_LINE + 1)
    if len(line) > MAX_LINE:
        raise BadRequest("line too long")
    return line


def _read_chunked(stream) -> bytes:
    out = bytearray()
    while True:
        size_line = _line(stream).split(b";", 1)[0].strip()
        try:
            size = int(size_line, 16)
        except ValueError:
            raise BadRequest("bad chunk size") from None
        if size == 0:
            while _line(stream) not in (b"\r\n", b"\n", b""):
                pass
            return bytes(out)
        if len(out) + size > MAX_BODY:
            raise BadRequest("body too large")
        out += stream.read(size)
        _line(stream)


def read_request(stream) -> Request | None:
    """The next request on a connection, or None at its end."""
    line = _line(stream)
    while line in (b"\r\n", b"\n"):
        line = _line(stream)
    if not line:
        return None
    parts = line.decode("latin-1").rstrip("\r\n").split(" ")
    if len(parts) != 3 or not parts[0] or not parts[2].startswith("HTTP/"):
        raise BadRequest("bad request line")
    headers: list[tuple[str, str]] = []
    for _ in range(MAX_HEADERS):
        raw = _line(stream)
        if raw in (b"\r\n", b"\n", b""):
            break
        key, sep, value = raw.decode("latin-1").partition(":")
        if not sep or not key.strip():
            raise BadRequest("bad header line")
        headers.append((key.strip(), value.strip()))
    else:
        raise BadRequest("too many headers")
    request = Request(parts[0], parts[1], parts[2], headers, b"")
    if "chunked" in (request.header("transfer-encoding") or "").lower():
        request.body = _read_chunked(stream)
    elif request.header("content-length"):
        try:
            length = int(request.header("content-length"))
        except ValueError:
            raise BadRequest("bad content length") from None
        if length < 0 or length > MAX_BODY:
            raise BadRequest("bad content length")
        request.body = stream.read(length)
    return request


def write_response(stream, status: int, reason: str, headers, body: bytes, *, head: bool, close: bool) -> None:
    lines = [f"HTTP/1.1 {status} {reason}"]
    for key, value in headers:
        lower = key.lower()
        if lower in HOP_BY_HOP or (lower == "content-length" and not head):
            continue
        lines.append(f"{key}: {value}")
    send_body = not head and status not in NO_BODY_STATUS and not 100 <= status < 200
    if send_body:
        lines.append(f"Content-Length: {len(body)}")
    lines.append("Connection: close" if close else "Connection: keep-alive")
    stream.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + (body if send_body else b""))
    stream.flush()


def split_authority(target: str) -> tuple[str, int]:
    host, sep, port = target.rpartition(":")
    if not sep or not port.isdigit() or not host:
        raise BadRequest("bad CONNECT target")
    return host.strip("[]").lower(), int(port)


def origin_form(target: str) -> str:
    """The path and query of a request target (absolute form inside a
    tunnel is reduced to them)."""
    if target.startswith(("http://", "https://")):
        parts = urlsplit(target)
        return (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return target


def make_url(scheme: str, host: str, port: int, target: str) -> str:
    shown = f"[{host}]" if ":" in host else host
    default = 443 if scheme == "https" else 80
    return f"{scheme}://{shown}{'' if port == default else f':{port}'}{origin_form(target)}"


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# == the two applications ==


class Replay:
    """Answers from ``DIR/exchanges.json``; never connects anywhere."""

    mode = "serve"

    def __init__(self, root: str, log: Log) -> None:
        self.log = log
        with open(os.path.join(root, "exchanges.json"), "rb") as stream:
            doc = json.loads(stream.read().decode("utf-8"))
        if doc.get("kind") != "d153-web-replay" or doc.get("format") != 1:
            raise SystemExit("webreplayd: exchanges.json is not a web replay archive of format 1")
        self.instance = doc.get("instance_id")
        self.tunnels = set(doc.get("tunnels") or [])
        self.table: dict[tuple[str, str], list[tuple[int, str, list, bytes]]] = {}
        for item in doc.get("exchanges") or []:
            responses = []
            for response in item["responses"]:
                body = base64.b64decode(response.get("body_b64") or "")
                if hashlib.sha256(body).hexdigest() != response.get("body_sha256"):
                    raise SystemExit(f"webreplayd: {item['method']} {item['url']}: body does not match its sha256")
                responses.append((int(response["status"]), str(response["reason"]), response["headers"], body))
            self.table[(item["method"], item["url"])] = responses
        self.counts: dict[tuple[str, str], int] = {}
        self.guard = threading.Lock()
        self.context = None
        if self.tunnels:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(os.path.join(root, "tls", "leaf.pem"), os.path.join(root, "tls", "leaf.key"))
            self.context = context

    def start_fields(self) -> dict:
        return {"instance": self.instance, "tunnels": sorted(self.tunnels), "exchanges": len(self.table)}

    def open_tunnel(self, host: str, port: int):
        if self.context is None or f"{host}:{port}" not in self.tunnels:
            return None
        return self.context, None

    def exchange(self, scheme: str, host: str, port: int, request: Request, upstream) -> tuple:
        url = make_url(scheme, host, port, request.target)
        key = (request.method, url)
        with self.guard:
            occurrence = self.counts.get(key, 0)
            self.counts[key] = occurrence + 1
        responses = self.table.get(key)
        if not responses:
            self.log.write(kind="miss", method=request.method, url=url, status=MISS_STATUS, occurrence=occurrence,
                           miss=True)
            return MISS_STATUS, MISS_REASON, MISS_HEADERS, MISS_BODY
        status, reason, headers, body = responses[min(occurrence, len(responses) - 1)]
        self.log.write(kind="replay", method=request.method, url=url, status=status, occurrence=occurrence,
                       bytes=len(body), recorded=len(responses))
        return status, reason, headers, body

    def close_tunnel(self, upstream) -> None:
        return None


class _ResolvedHTTPS(http.client.HTTPSConnection):
    """An HTTPS connection to ``address`` that verifies the certificate
    of ``host`` (the recorder's ``--resolve`` for offline tests)."""

    def __init__(self, host: str, port: int, address: str, **kwargs) -> None:
        super().__init__(host, port, **kwargs)
        self._address = address

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _ResolvedHTTP(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, address: str, **kwargs) -> None:
        super().__init__(host, port, **kwargs)
        self._address = address

    def connect(self) -> None:
        self.sock = socket.create_connection((self._address, self.port), self.timeout)


class Recorder:
    """Forwards to the real hosts and appends every exchange to
    ``DIR/exchanges.jsonl``."""

    mode = "record"

    def __init__(self, root: str, log: Log, upstream_ca: str | None, resolve: dict, timeout: float) -> None:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import pymirror  # the copy beside this file (standard library only)

        self.log = log
        self.root = root
        self.timeout = timeout
        self.resolve = resolve
        tls_dir = os.path.join(root, "tls")
        os.makedirs(os.path.join(tls_dir, "hosts"), exist_ok=True)
        self.authority = pymirror.Authority(label="web record")
        self.key_path = os.path.join(tls_dir, "leaf.key")
        fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(self.authority.leaf_key_pem)
        with open(os.path.join(tls_dir, "ca.pem"), "wb") as stream:
            stream.write(self.authority.ca_pem)
        self.upstream_context = ssl.create_default_context(cafile=upstream_ca) if upstream_ca \
            else ssl.create_default_context()
        self.contexts: dict[str, ssl.SSLContext] = {}
        self.guard = threading.Lock()
        self.seq = 0
        self.out = open(os.path.join(root, "exchanges.jsonl"), "a", encoding="utf-8")

    def start_fields(self) -> dict:
        return {"upstream_ca_store": self.upstream_context.cert_store_stats()}

    def _record(self, **entry) -> None:
        with self.guard:
            self.seq += 1
            entry = {"seq": self.seq, "t": round(time.time(), 3), **entry}
            self.out.write(json.dumps(entry, sort_keys=True) + "\n")
            self.out.flush()

    def _context_for(self, host: str) -> ssl.SSLContext:
        with self.guard:
            context = self.contexts.get(host)
            if context is None:
                safe = "".join(c if c.isalnum() or c in ".-" else "_" for c in host)
                chain = os.path.join(self.root, "tls", "hosts", f"{safe}.pem")
                with open(chain, "wb") as stream:
                    stream.write(self.authority.issue([host]))
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(chain, self.key_path)
                self.contexts[host] = context
            return context

    def _connection(self, scheme: str, host: str, port: int):
        address = self.resolve.get(f"{host}:{port}")
        if scheme == "https":
            if address:
                return _ResolvedHTTPS(host, port, address, timeout=self.timeout, context=self.upstream_context)
            return http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self.upstream_context)
        if address:
            return _ResolvedHTTP(host, port, address, timeout=self.timeout)
        return http.client.HTTPConnection(host, port, timeout=self.timeout)

    def open_tunnel(self, host: str, port: int):
        connection = self._connection("https", host, port)
        try:
            connection.connect()
        except (OSError, ssl.SSLError, http.client.HTTPException) as error:
            detail = f"{type(error).__name__}: {error}"
            self._record(kind="connect", host=host, port=port, error=detail)
            self.log.write(kind="connect_failed", target=f"{host}:{port}", error=detail, miss=True)
            connection.close()
            return None
        return self._context_for(host), connection

    def exchange(self, scheme: str, host: str, port: int, request: Request, upstream) -> tuple:
        url = make_url(scheme, host, port, request.target)
        target = origin_form(request.target)
        connection = upstream if upstream is not None else self._connection(scheme, host, port)
        sent = [[k, "<redacted>" if k.lower() in REDACTED else v] for k, v in request.headers]
        try:
            connection.putrequest(request.method, target, skip_host=True, skip_accept_encoding=True)
            names = set()
            for key, value in request.headers:
                if key.lower() in HOP_BY_HOP:
                    continue
                connection.putheader(key, value)
                names.add(key.lower())
            if "host" not in names:
                connection.putheader("Host", make_url(scheme, host, port, "/").split("://", 1)[1].rstrip("/"))
            if request.body and "content-length" not in names:
                connection.putheader("Content-Length", str(len(request.body)))
            connection.endheaders(request.body or None)
            response = connection.getresponse()
            body = response.read()
            status, reason = response.status, response.reason
            headers = [[k, v] for k, v in response.getheaders()]
        except (OSError, ssl.SSLError, http.client.HTTPException, ValueError) as error:
            detail = f"{type(error).__name__}: {error}"
            self._record(kind="exchange", scheme=scheme, host=host, port=port, method=request.method,
                         target=target, url=url, request_headers=sent, error=detail)
            self.log.write(kind="upstream_error", method=request.method, url=url, error=detail, miss=True)
            connection.close()
            return MISS_STATUS, MISS_REASON, UPSTREAM_ERROR_HEADERS, b"d153 web record: upstream error\n"
        finally:
            if upstream is None:
                connection.close()
        self._record(kind="exchange", scheme=scheme, host=host, port=port, method=request.method, target=target,
                     url=url, request_headers=sent, request_body_b64=base64.b64encode(request.body).decode(),
                     status=status, reason=reason, headers=headers, body_b64=base64.b64encode(body).decode(),
                     body_sha256=hashlib.sha256(body).hexdigest())
        self.log.write(kind="recorded", method=request.method, url=url, status=status, bytes=len(body))
        return status, reason, headers, body

    def close_tunnel(self, upstream) -> None:
        if upstream is not None:
            upstream.close()


# == the proxy ==


class Handler(socketserver.StreamRequestHandler):
    timeout = IDLE_TIMEOUT

    def handle(self) -> None:
        try:
            self._serve(self.rfile, self.wfile, None, None, None, None)
        except BadRequest as error:
            self.server.log.write(kind="bad_request", error=str(error), miss=True)
            try:
                write_response(self.wfile, 400, "Bad Request", [["Content-Type", "text/plain; charset=utf-8"]],
                               b"bad request\n", head=False, close=True)
            except OSError:
                pass
        except (OSError, ssl.SSLError):
            return

    def _serve(self, rfile, wfile, scheme, host, port, upstream) -> None:
        app = self.server.app
        while True:
            request = read_request(rfile)
            if request is None:
                return
            close = request.wants_close()
            head = request.method == "HEAD"
            if scheme is not None:
                answer = app.exchange(scheme, host, port, request, upstream)
            elif request.method == "CONNECT":
                self._tunnel(request)
                return
            elif request.target.startswith("http://"):
                parts = urlsplit(request.target)
                if not parts.hostname:
                    raise BadRequest("bad absolute target")
                answer = app.exchange("http", parts.hostname.lower(), parts.port or 80, request, None)
            elif request.target == READY and request.method in ("GET", "HEAD"):
                answer = (200, "OK", [["Content-Type", "text/plain; charset=utf-8"]], b"ok\n")
            else:
                self.server.log.write(kind="not_proxy", method=request.method, target=request.target[:200],
                                      status=404, miss=True)
                answer = (404, "Not Found", [["Content-Type", "text/plain; charset=utf-8"]], b"not a proxy request\n")
            status, reason, headers, body = answer
            write_response(wfile, status, reason, headers, body, head=head, close=close)
            if close:
                return

    def _tunnel(self, request: Request) -> None:
        app = self.server.app
        host, port = split_authority(request.target)
        opened = app.open_tunnel(host, port)
        if opened is None:
            write_response(self.wfile, MISS_STATUS, MISS_REASON, MISS_HEADERS, MISS_BODY, head=False, close=True)
            self.server.log.write(kind="tunnel", target=f"{host}:{port}", status=MISS_STATUS, miss=True)
            return
        context, upstream = opened
        try:
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self.wfile.flush()
            self.server.log.write(kind="tunnel", target=f"{host}:{port}", status=200)
            try:
                tls = context.wrap_socket(self.connection, server_side=True)
            except (ssl.SSLError, OSError) as error:
                self.server.log.write(kind="tls", target=f"{host}:{port}", error=f"{type(error).__name__}: {error}",
                                      miss=True)
                return
            tls.settimeout(IDLE_TIMEOUT)
            rfile, wfile = tls.makefile("rb"), tls.makefile("wb")
            try:
                self._serve(rfile, wfile, "https", host, port, upstream)
            except BadRequest as error:
                self.server.log.write(kind="bad_request", target=f"{host}:{port}", error=str(error), miss=True)
            except (OSError, ssl.SSLError):
                pass
            finally:
                for stream in (rfile, wfile):
                    try:
                        stream.close()
                    except (OSError, ssl.SSLError):
                        pass
                try:
                    tls.close()
                except OSError:
                    pass
        finally:
            app.close_tunnel(upstream)


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address, app, log: Log) -> None:
        self.app = app
        self.log = log
        self.address_family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        super().__init__(address, Handler)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=("serve", "record"))
    parser.add_argument("--root", required=True, help="serve: the unpacked replay; record: the output directory")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1", help="a loopback address")
    parser.add_argument("--upstream-ca", help="record: the CA file that verifies the real hosts")
    parser.add_argument("--resolve", action="append", default=[], metavar="HOST:PORT:ADDRESS",
                        help="record: connect to ADDRESS for HOST:PORT (offline tests)")
    parser.add_argument("--upstream-timeout", type=float, default=UPSTREAM_TIMEOUT)
    args = parser.parse_args(argv)
    if not is_loopback(args.host):
        print(f"webreplayd: refusing to bind {args.host!r}: loopback only", file=sys.stderr)
        return 2
    log = Log(sys.stderr)
    root = os.path.realpath(args.root)
    if args.mode == "serve":
        app = Replay(root, log)
    else:
        resolve = {}
        for item in args.resolve:
            host, port, address = item.rsplit(":", 2)
            resolve[f"{host.lower()}:{int(port)}"] = address
        app = Recorder(root, log, args.upstream_ca, resolve, args.upstream_timeout)
    server = Server((args.host, args.port), app, log)
    log.write(kind="start", version=VERSION, mode=app.mode, port=server.server_address[1], **app.start_fields())
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
