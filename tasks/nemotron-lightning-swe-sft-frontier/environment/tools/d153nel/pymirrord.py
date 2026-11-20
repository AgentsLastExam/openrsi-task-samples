"""Static loopback package index for one SWE-bench Verified verify sandbox
(DESIGN_v3 5.6, work package 5).

Runs inside the sandbox as ``python3.11 -I -S pymirrord.py --root DIR
--port Q`` with the standard library only. It serves the per instance
mirror archive that ``pymirror.archive_for`` built and the backend copied to
``DIR``, and nothing else:

* ``GET`` and ``HEAD`` of ``/simple/``, ``/simple/<project>/`` (PEP 503
  pages with ``data-requires-python`` and ``#sha256=`` fragments),
  ``/files/<name>`` (the frozen package files) and ``/python/<path>`` (a
  managed CPython archive for uv's ``UV_PYTHON_INSTALL_MIRROR``, present only
  when the lock says the instance needs one);
* ``CONNECT host:443`` for the hosts in ``ghraw/index.json`` only: the
  tunnel is answered here with the archive's throwaway certificate and the
  recorded GitHub raw responses are replayed byte for byte (status, content
  type and body), so swebench 4.0.3's ``make_test_spec`` in the verifier's
  parser gets the same bytes it fetched online. Every other CONNECT target
  is refused with 403.

It binds loopback only, never opens an outbound connection and never
writes below ``DIR``. Every request is logged as one JSON line on stderr
(the census of what the verifier asked for); misses are logged with
``"miss": true``.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import posixpath
import re
import socket
import socketserver
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import unquote, urlsplit

VERSION = "d153-pymirrord/1"
CHUNK = 1 << 20
MAX_HEADER_LINES = 100
TUNNEL_TIMEOUT = 120.0
_NORMALIZE = re.compile(r"[-_.]+")


def normalize(name: str) -> str:
    """PEP 503 project name normalization."""
    return _NORMALIZE.sub("-", name).lower()


def remove_dot_segments(path: str) -> str:
    """RFC 3986 5.2.4 for an absolute path."""
    out = []
    for segment in path.split("/"):
        if segment == "..":
            if len(out) > 1:
                out.pop()
        elif segment != ".":
            out.append(segment)
    return "/".join(out) if out and out[0] == "" else "/" + "/".join(out)


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Log:
    """One JSON object per line on a stream, thread safe."""

    def __init__(self, stream) -> None:
        self.stream = stream
        self.lock = threading.Lock()

    def write(self, **record) -> None:
        record = {"t": round(time.time(), 3), **record}
        line = json.dumps(record, sort_keys=True)
        with self.lock:
            try:
                self.stream.write(line + "\n")
                self.stream.flush()
            except (OSError, ValueError):
                pass


class Mirror:
    """The files below ``root`` that this server may serve."""

    def __init__(self, root: str) -> None:
        self.root = os.path.realpath(root)
        if not os.path.isdir(os.path.join(self.root, "simple")):
            raise SystemExit(f"pymirrord: {self.root}/simple is missing")
        self.ghraw: dict[str, dict] = {}
        self.hosts: set[str] = set()
        index = os.path.join(self.root, "ghraw", "index.json")
        if os.path.isfile(index):
            with open(index, "rb") as stream:
                self.ghraw = json.loads(stream.read().decode("utf-8"))
            self.hosts = {urlsplit(url).hostname or "" for url in self.ghraw}
        self.tls = None
        if self.ghraw:
            cert = os.path.join(self.root, "tls", "leaf.pem")
            key = os.path.join(self.root, "tls", "leaf.key")
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            self.tls = context

    def local(self, url_path: str) -> str | None:
        """Map a request path to a regular file below the root, or None."""
        path = unquote(urlsplit(url_path).path)
        if "\x00" in path or "\\" in path:
            return None
        parts = [p for p in path.split("/") if p]
        if any(p in (".", "..") for p in parts) or not parts:
            return None
        top = parts[0]
        if top == "simple":
            if len(parts) == 1:
                rel = ["simple", "index.html"]
            elif len(parts) == 2 or (len(parts) == 3 and parts[2] == "index.html"):
                rel = ["simple", normalize(parts[1]), "index.html"]
            else:
                return None
        elif top in ("files", "python") and len(parts) >= 2:
            rel = parts
        else:
            return None
        full = os.path.realpath(os.path.join(self.root, *rel))
        if not full.startswith(self.root + os.sep) or not os.path.isfile(full):
            return None
        return full


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = VERSION
    sys_version = ""

    # BaseHTTPRequestHandler writes an access line per request; ours is JSON.
    def log_message(self, fmt, *args) -> None:  # noqa: D401
        return None

    def _send(self, status: int, body: bytes, content_type: str, head_only: bool) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _serve(self, head_only: bool) -> None:
        mirror: Mirror = self.server.mirror
        full = mirror.local(self.path)
        kind = (urlsplit(self.path).path.split("/") + ["", ""])[1] or "root"
        if full is None:
            self._send(404, b"not in the verify mirror\n", "text/plain; charset=utf-8", head_only)
            self.server.log.write(method=self.command, path=self.path, kind=kind, status=404, miss=True)
            return
        size = os.path.getsize(full)
        content_type = "text/html; charset=utf-8" if full.endswith(".html") else "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.end_headers()
        sent = 0
        if not head_only:
            with open(full, "rb") as stream:
                while True:
                    chunk = stream.read(CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    sent += len(chunk)
        self.server.log.write(method=self.command, path=self.path, kind=kind, status=200, bytes=sent)

    def do_GET(self) -> None:  # noqa: N802
        self._serve(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._serve(head_only=True)

    def _refuse(self) -> None:
        self._send(405, b"method not allowed\n", "text/plain; charset=utf-8", head_only=False)
        self.server.log.write(method=self.command, path=self.path, kind="refused", status=405, miss=True)

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse

    def do_CONNECT(self) -> None:  # noqa: N802
        mirror: Mirror = self.server.mirror
        host, _, port = self.path.rpartition(":")
        host = host.strip("[]").lower()
        if mirror.tls is None or host not in mirror.hosts or port != "443":
            self._send(403, b"host not in the verify mirror\n", "text/plain; charset=utf-8", head_only=False)
            self.server.log.write(method="CONNECT", path=self.path, kind="tunnel", status=403, miss=True)
            self.close_connection = True
            return
        self.send_response(200, "Connection Established")
        self.end_headers()
        self.wfile.flush()
        self.server.log.write(method="CONNECT", path=self.path, kind="tunnel", status=200)
        self.close_connection = True
        try:
            tls = mirror.tls.wrap_socket(self.connection, server_side=True)
        except (ssl.SSLError, OSError) as error:
            self.server.log.write(method="CONNECT", path=self.path, kind="tls", status=0, miss=True,
                                  error=f"{type(error).__name__}: {error}")
            return
        try:
            tls.settimeout(TUNNEL_TIMEOUT)
            self._replay(tls, host)
        finally:
            try:
                tls.close()
            except OSError:
                pass

    def _replay(self, tls, host: str) -> None:
        """Answer HTTP/1.1 requests inside the tunnel from the recording."""
        mirror: Mirror = self.server.mirror
        reader = tls.makefile("rb")
        try:
            while True:
                line = reader.readline(65537)
                if not line:
                    return
                request = line.decode("latin-1").strip()
                if not request:
                    continue
                headers: dict[str, str] = {}
                for _ in range(MAX_HEADER_LINES):
                    raw = reader.readline(65537).decode("latin-1")
                    if raw in ("\r\n", "\n", ""):
                        break
                    key, _, value = raw.partition(":")
                    headers[key.strip().lower()] = value.strip()
                parts = request.split(" ")
                method = parts[0] if parts else ""
                target = parts[1] if len(parts) > 1 else "/"
                length = int(headers.get("content-length") or 0)
                if length:
                    reader.read(length)
                url = f"https://{host}{remove_dot_segments(urlsplit(target).path or '/')}"
                if urlsplit(target).query:
                    url += "?" + urlsplit(target).query
                entry = mirror.ghraw.get(url)
                body_file = None
                if entry is not None and method in ("GET", "HEAD"):
                    status = int(entry["status"])
                    content_type = entry.get("content_type") or "text/plain; charset=utf-8"
                    body_file = os.path.realpath(os.path.join(mirror.root, "ghraw", entry["file"]))
                    if not body_file.startswith(mirror.root + os.sep) or not os.path.isfile(body_file):
                        body_file = None
                if body_file is None:
                    status, content_type, body = 404, "text/plain; charset=utf-8", b"404: Not Found"
                else:
                    with open(body_file, "rb") as stream:
                        body = stream.read()
                reason = {200: "OK", 404: "Not Found"}.get(status, "Status")
                keep = headers.get("connection", "").lower() != "close"
                head = (f"HTTP/1.1 {status} {reason}\r\n"
                        f"Content-Type: {content_type}\r\n"
                        f"Content-Length: {len(body)}\r\n"
                        f"Connection: {'keep-alive' if keep else 'close'}\r\n\r\n").encode("latin-1")
                tls.sendall(head + (b"" if method == "HEAD" else body))
                self.server.log.write(method=method, path=url, kind="ghraw", status=status, bytes=len(body),
                                      miss=body_file is None or None)
                if not keep:
                    return
        except (OSError, ssl.SSLError, ValueError):
            return
        finally:
            reader.close()


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address, mirror: Mirror, log: Log) -> None:
        self.mirror = mirror
        self.log = log
        self.address_family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        super().__init__(address, Handler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind resolves a host name; nothing here may
        # depend on name resolution in an offline sandbox.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, help="the unpacked per instance mirror archive")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1", help="a loopback address")
    args = parser.parse_args(argv)
    if not is_loopback(args.host):
        print(f"pymirrord: refusing to bind {args.host!r}: loopback only", file=sys.stderr)
        return 2
    mirror = Mirror(args.root)
    log = Log(sys.stderr)
    server = Server((args.host, args.port), mirror, log)
    log.write(kind="start", version=VERSION, root=mirror.root, port=server.server_address[1],
              tunnel_hosts=sorted(mirror.hosts))
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
