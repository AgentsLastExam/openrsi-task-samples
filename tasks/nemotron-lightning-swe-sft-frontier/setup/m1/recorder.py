#!/usr/bin/env python3
"""Byte recording HTTP relay for the M1 rig (standard library only).

Sits in front of the NeMo Evaluator adapter proxy and records what a
scaffold sends to it (the client side of the chain) and what it gets
back: method, path, request line version, headers in arrival order, raw
body bytes and the full response (status, headers, body). Requests are
forwarded byte for byte (headers unchanged except that the connection is
the relay's own); responses are returned byte for byte with the
upstream's status line and headers. Non streaming HTTP/1.1 only, which is
what OpenHands SDK 1.17.0 and Terminus 2 use (LiteLLM, ``stream`` unset).

The upstream port can be changed while running (``set_upstream``): the
job side relay is started on the proxy's preferred port before the proxy
exists, then pointed at whatever port the proxy got.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import http.server
import json
import os
import socketserver
import sys
import threading
import time

_HOP = {"connection", "keep-alive", "proxy-connection", "te", "trailers", "upgrade"}


class RelayHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks = []
            while True:
                line = self.rfile.readline()
                size = int(line.split(b";", 1)[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return b"".join(chunks), True
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
        length = int(self.headers.get("Content-Length") or 0)
        return (self.rfile.read(length) if length else b""), False

    def _relay(self):
        body, chunked = self._body()
        started = time.time()
        host, port = self.server.upstream()
        headers = [(k, v) for k, v in self.headers.items() if k.lower() not in _HOP]
        if chunked:
            headers = [(k, v) for k, v in headers if k.lower() != "transfer-encoding"]
            headers.append(("Content-Length", str(len(body))))
        status, reason, out_headers, payload, error = 502, "Bad Gateway", [], b"", None
        connection = http.client.HTTPConnection(host, port, timeout=self.server.timeout_sec)
        try:
            connection.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            for key, value in headers:
                connection.putheader(key, value)
            connection.endheaders(body if body else None)
            response = connection.getresponse()
            status, reason = response.status, response.reason
            out_headers = list(response.getheaders())
            payload = response.read()
        except Exception as exc:  # recorded, answered as 502
            error = "%s: %s" % (type(exc).__name__, exc)
            payload = json.dumps({"error": {"message": "rig relay: upstream failed", "type": "rig"}}).encode()
            out_headers = [("content-type", "application/json")]
        finally:
            connection.close()
        record = {
            "t": started,
            "t_done": time.time(),
            "method": self.command,
            "path": self.path,
            "version": self.request_version,
            "headers": [[k, v] for k, v in self.headers.items()],
            "body_b64": base64.b64encode(body).decode("ascii"),
            "body_sha256": hashlib.sha256(body).hexdigest(),
            "response": {
                "status": status,
                "reason": reason,
                "headers": [list(item) for item in out_headers],
                "body_b64": base64.b64encode(payload).decode("ascii"),
                "body_sha256": hashlib.sha256(payload).hexdigest(),
            },
        }
        if error:
            record["error"] = error
        self.server.write(record)
        self.send_response_only(status, reason)
        length_sent = False
        for key, value in out_headers:
            lowered = key.lower()
            if lowered in _HOP or lowered == "transfer-encoding":
                continue
            if lowered == "content-length":
                # Same position and name as upstream; the value is the
                # length of the bytes actually relayed.
                value = str(len(payload))
                length_sent = True
            self.send_header(key, value)
        if not length_sent:
            self.send_header("content-length", str(len(payload)))
        self.end_headers()
        if payload and self.command != "HEAD":
            self.wfile.write(payload)
        self.wfile.flush()

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = do_OPTIONS = _relay


class RelayServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, upstream, record_path, timeout_sec=3700):
        super().__init__(address, RelayHandler)
        self._upstream = upstream
        self._lock = threading.Lock()
        self.record_path = record_path
        self.timeout_sec = timeout_sec
        self.seq = 0

    def upstream(self):
        with self._lock:
            return self._upstream

    def set_upstream(self, host, port):
        with self._lock:
            self._upstream = (host, int(port))

    def write(self, record):
        with self._lock:
            self.seq += 1
            record["seq"] = self.seq
            if self.record_path:
                with open(self.record_path, "a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record, sort_keys=True) + "\n")


def serve_in_thread(listen=("127.0.0.1", 0), upstream=("127.0.0.1", 4000), record=None):
    server = RelayServer(listen, upstream, record)
    thread = threading.Thread(target=server.serve_forever, name="rig-relay", daemon=True)
    thread.start()
    return server, thread


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, required=True)
    parser.add_argument("--upstream-host", default="127.0.0.1")
    parser.add_argument("--upstream-port", type=int, required=True)
    parser.add_argument("--record", required=True)
    parser.add_argument("--ready-file")
    args = parser.parse_args(argv)
    server = RelayServer(
        (args.listen_host, args.listen_port), (args.upstream_host, args.upstream_port), args.record
    )
    if args.ready_file:
        with open(args.ready_file + ".tmp", "w") as stream:
            stream.write(str(server.server_address[1]))
        os.replace(args.ready_file + ".tmp", args.ready_file)
    sys.stdout.write("recorder %s:%d -> %s:%d\n" % (args.listen_host, server.server_address[1], args.upstream_host, args.upstream_port))
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
