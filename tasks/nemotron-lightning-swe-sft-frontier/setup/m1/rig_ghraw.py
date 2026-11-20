# /// script
# requires-python = ">=3.11"
# dependencies = ["swebench==4.0.3", "datasets==2.16.1", "fastcore<1.11"]
# ///
"""The non index fetches of the SWE-bench Verified verifier, recorded and
replayed (M1 rig stand in for a WP5 decision).

Finding behind it: the Harbor ``tests/test.sh`` runs ``uv run parser.py``,
whose ``make_test_spec`` (swebench 4.0.3,
``harness/test_spec/python.py:get_requirements_by_commit`` and
``get_environment_yml_by_commit``) downloads the instance's
``requirements.txt`` or ``environment.yml`` from
``https://raw.githubusercontent.com/<repo>/<commit>/<path>`` at grade time
for every spec whose ``packages`` is ``requirements.txt`` or
``environment.yml`` (298 of the 500 instances). With network ``none`` the
parser crashes and every such instance scores 0, gold included.

``prefetch`` (run with ``uv run`` in a sandbox with network ``public``, so
the same dependency set as ``parser.py``) calls swebench's own
``make_test_spec`` on ``/tests/config.json`` with ``requests.get`` wrapped,
and saves every response (URL, status, bytes, sha256). ``serve`` (standard
library only, ``python3.11 -I``) is a loopback CONNECT proxy that answers
TLS for the recorded hosts with a throwaway rig certificate and replays the
recorded responses byte for byte; anything else is refused and logged. The
verify environment then carries ``HTTPS_PROXY``, ``NO_PROXY`` for the
loopback index and ``REQUESTS_CA_BUNDLE`` for the rig CA.
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import socketserver
import ssl
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit


def prefetch(config: str, out: str) -> int:
    import requests

    saved = []
    original = requests.get

    def recording_get(url, *args, **kwargs):
        response = original(url, *args, **kwargs)
        saved.append((url, response.status_code, response.content))
        return response

    requests.get = recording_get
    from swebench.harness.test_spec.test_spec import make_test_spec

    datum = json.load(open(config))
    make_test_spec(datum)
    root = Path(out)
    index = []
    for url, status, content in saved:
        parts = urlsplit(url)
        target = root / "files" / parts.netloc / parts.path.lstrip("/")
        if status == 200:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        index.append({"url": url, "status": status, "bytes": len(content),
                      "sha256": hashlib.sha256(content).hexdigest()})
    (root / "index.json").write_text(json.dumps(index, indent=1))
    print(json.dumps(index))
    return 0


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % args))
        sys.stderr.flush()

    def do_CONNECT(self):
        host, _, port = self.path.partition(":")
        if host not in self.server.hosts:
            self.send_response(403, "host not mirrored")
            self.send_header("content-length", "0")
            self.end_headers()
            self.log_message("REFUSED CONNECT %s", self.path)
            return
        self.send_response(200, "Connection Established")
        self.end_headers()
        self.wfile.flush()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.server.cert, self.server.key)
        tls = context.wrap_socket(self.connection, server_side=True)
        stream = tls.makefile("rb")
        line = stream.readline().decode("latin-1").strip()
        headers = {}
        while True:
            raw = stream.readline().decode("latin-1")
            if raw in ("\r\n", "\n", ""):
                break
            key, _, value = raw.partition(":")
            headers[key.strip().lower()] = value.strip()
        method, path = (line.split(" ") + ["", ""])[:2]
        entry = self.server.index.get(f"https://{host}{path}")
        if entry is not None and entry["status"] == 200:
            body = (self.server.root / "files" / host / path.lstrip("/")).read_bytes()
            status, reason = 200, "OK"
        else:
            body, status, reason = b"404: Not Found", 404, "Not Found"
        head = (f"HTTP/1.1 {status} {reason}\r\ncontent-type: text/plain; charset=utf-8\r\n"
                f"content-length: {len(body)}\r\nconnection: close\r\n\r\n").encode()
        tls.sendall(head + (body if method != "HEAD" else b""))
        self.log_message("TLS %s %s https://%s%s -> %d (%d bytes)", method, host, host, path, status, len(body))
        try:
            tls.unwrap()
        except (OSError, ssl.SSLError):
            pass
        self.close_connection = True

    def do_GET(self):
        self.send_response(403, "plain proxying refused")
        self.send_header("content-length", "0")
        self.end_headers()
        self.log_message("REFUSED %s %s", self.command, self.path)

    do_POST = do_HEAD = do_GET


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(root: str, port: int) -> int:
    base = Path(root)
    index = {item["url"]: item for item in json.loads((base / "index.json").read_text())}
    server = Server(("127.0.0.1", port), Handler)
    server.root = base
    server.index = index
    server.hosts = {urlsplit(url).netloc for url in index}
    server.cert = str(base / "tls" / "leaf.pem")
    server.key = str(base / "tls" / "leaf.key")
    sys.stderr.write(f"ghraw replay on 127.0.0.1:{port} for {sorted(server.hosts)}\n")
    sys.stderr.flush()
    server.serve_forever()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prefetch")
    p.add_argument("config")
    p.add_argument("out")
    p = sub.add_parser("serve")
    p.add_argument("--root", required=True)
    p.add_argument("--port", type=int, default=8766)
    args = parser.parse_args(argv)
    if args.command == "prefetch":
        return prefetch(args.config, args.out)
    return serve(args.root, args.port)


if __name__ == "__main__":
    sys.exit(main())
