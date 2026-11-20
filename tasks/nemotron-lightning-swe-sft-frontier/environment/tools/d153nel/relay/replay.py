#!/usr/bin/env python3
"""Byte exact HTTP replay of recorded client requests (T3 of DESIGN_v3 5.7).

Standard library only, so it runs where relayd runs (``python3.11 -I -S``
inside a SWE-V sandbox) and on the Judge. Input: JSON lines (optionally
``.xz``) in the M1 fixture format of ``setup/m1/fixtures`` (``method``,
``path``, ``version``, ``headers`` as ``[name, value]`` pairs in arrival
order, ``body_b64``), or ``{"raw_b64": ...}`` lines holding a complete
request. Each request is written as recorded (``Name: value`` lines,
``Content-Length`` as recorded) on one keep alive connection, in order,
each after the previous answer; a closed connection is reopened. Output:
one JSON line per request with the raw answer bytes (status line, header
block, body) and their sha256, or the error that ended it.

``--close-after-send N`` sends request N and closes the connection without
reading the answer (the client disconnect that makes relayd send CANCEL).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import socket
import sys
import time


def load(path: str) -> list:
    if path.endswith(".xz"):
        import lzma

        text = lzma.decompress(open(path, "rb").read()).decode("utf-8")
    else:
        text = open(path, encoding="utf-8").read()
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def request_bytes(record: dict) -> bytes:
    if "raw_b64" in record:
        return base64.b64decode(record["raw_b64"])
    head = f"{record['method']} {record['path']} {record.get('version', 'HTTP/1.1')}\r\n"
    head += "".join(f"{name}: {value}\r\n" for name, value in record["headers"]) + "\r\n"
    return head.encode("latin-1") + base64.b64decode(record.get("body_b64") or "")


class Closed(Exception):
    pass


def read_answer(sock: socket.socket, method: str) -> bytes:
    """One complete raw response (interim 1xx answers included)."""
    data = bytearray()
    start = 0
    while True:
        while b"\r\n\r\n" not in data[start:]:
            chunk = sock.recv(65536)
            if not chunk:
                raise Closed("closed before a complete head")
            data += chunk
        end = data.index(b"\r\n\r\n", start) + 4
        head = bytes(data[start:end]).decode("latin-1")
        lines = head.split("\r\n")
        code = int(lines[0].split(" ", 2)[1])
        if 100 <= code < 200 and code != 101:
            start = end
            continue
        break
    names = {}
    for line in lines[1:]:
        if ":" in line:
            name, _, value = line.partition(":")
            names.setdefault(name.strip().lower(), value.strip())
    if method == "HEAD" or code < 200 or code in (204, 304):
        return bytes(data[:end])
    if names.get("transfer-encoding", "").lower() == "chunked":
        pos = end
        while True:
            while b"\r\n" not in data[pos:]:
                chunk = sock.recv(65536)
                if not chunk:
                    raise Closed("closed inside a chunked body")
                data += chunk
            line_end = data.index(b"\r\n", pos)
            size = int(bytes(data[pos:line_end]).split(b";")[0], 16)
            need = line_end + 2 + size + 2
            while len(data) < need:
                chunk = sock.recv(65536)
                if not chunk:
                    raise Closed("closed inside a chunked body")
                data += chunk
            pos = need
            if size == 0:  # no trailers: the proxy never sends chunked answers anyway
                return bytes(data[:pos])
    if "content-length" in names:
        need = end + int(names["content-length"])
        while len(data) < need:
            chunk = sock.recv(65536)
            if not chunk:
                raise Closed("closed inside a body")
            data += chunk
        return bytes(data[:need])
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return bytes(data)
        data += chunk


def wants_close(raw: bytes) -> bool:
    head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1").lower()
    return any(line.startswith("connection:") and "close" in line for line in head.split("\r\n")[1:])


def replay(host: str, port: int, records: list, *, close_after_send: int = -1, timeout: float = 3900.0,
           out=None) -> list:
    results = []
    sock = None
    for index, record in enumerate(records):
        data = request_bytes(record)
        method = data.split(b" ", 1)[0].decode("latin-1")
        started = time.monotonic()
        result = {"index": index, "seq": record.get("seq", index + 1)}
        for attempt in range(2):
            fresh = sock is None
            if sock is None:
                sock = socket.create_connection((host, port), timeout=30)
                sock.settimeout(timeout)
            try:
                sock.sendall(data)
                if index == close_after_send:
                    time.sleep(0.2)
                    sock.close()
                    sock = None
                    result["closed_after_send"] = True
                    break
                raw = read_answer(sock, method)
                result.update(raw_b64=base64.b64encode(raw).decode("ascii"),
                              sha256=hashlib.sha256(raw).hexdigest(),
                              status=int(raw.split(b" ", 2)[1]))
                if wants_close(raw):
                    sock.close()
                    sock = None
                break
            except (Closed, OSError) as error:
                if sock is not None:
                    sock.close()
                    sock = None
                if fresh or attempt:
                    result["error"] = f"{type(error).__name__}: {error}"
                    break
                # A reused keep alive connection the server closed first.
        result["seconds"] = round(time.monotonic() - started, 4)
        results.append(result)
        if out is not None:
            out.write(json.dumps(result) + "\n")
            out.flush()
    if sock is not None:
        sock.close()
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--records", required=True)
    parser.add_argument("--first", type=int, default=0)
    parser.add_argument("--count", type=int, default=-1)
    parser.add_argument("--close-after-send", type=int, default=-1)
    args = parser.parse_args(argv)
    records = load(args.records)
    records = records[args.first:] if args.count < 0 else records[args.first:args.first + args.count]
    results = replay(args.host, args.port, records, close_after_send=args.close_after_send, out=sys.stdout)
    return 0 if all("error" not in r for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
