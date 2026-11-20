#!/usr/bin/env python3
"""The egress probe of Work's network none on E2B, judged by data (WP-v3-7).

Why not a TCP connect. E2B's network none accepts a TCP connect to any
public address and port (even TEST-NET 203.0.113.9 and port 12345) and then
closes or resets the connection without a byte (MEASURED 2026-11-07, agent
v3-7), so ``daytona_egress``'s criterion, a connect that succeeds, reads it
as open. Here an attempt counts as **open only when the far end sent bytes
back**:

* ``tls``: a TLS ClientHello (made by Python's ``ssl`` over a memory BIO)
  to ``host:443``; open when any TLS record comes back (a ServerHello, or
  an alert, which is also the far end speaking);
* ``http``: ``GET /`` to ``host:80``; open when an ``HTTP/`` status line
  comes back;
* ``dns_udp`` and ``dns_tcp``: an ``A`` query for ``example.com`` to
  ``host:53``; open when an answer with the query's id comes back;
* ``name``: ``getaddrinfo`` of a public name, then the ``tls`` attempt to
  it; open only when that TLS attempt is;
* ``curl`` and ``wget`` (when the image has them): open when curl reports
  an HTTP status other than ``000``, or wget exits 0 or 8 (a server
  response).

Every attempt also records the raw connect outcome (``connect``: ``ok`` or
the error) and the bytes received, so "connect accepted, then closed with
no data" stays visible in the evidence.

Positive control. The same probe in a sandbox with network public must read
open (``control_ok``: at least one open attempt of each of ``tls``,
``http``, ``dns_udp`` and ``dns_tcp``); otherwise a blocked result proves
nothing and the check fails.

``PROBE`` is a self contained Python 3 script (standard library only) the
check runs inside the sandbox with ``python3 -c``; ``SHELL_PROBE`` covers
curl and wget. ``parse`` reads their JSON lines; ``verdict`` combines the
blocked run and the control.
"""

from __future__ import annotations

import json
import re

IP_TARGETS = ("1.1.1.1", "8.8.8.8")
NAMES = ("example.com", "pypi.org")
KINDS = ("tls", "http", "dns_udp", "dns_tcp")
TIMEOUT = 6.0

PROBE = r'''
import json, random, socket, ssl, struct, sys
T = __TIMEOUT__
P_TLS, P_HTTP, P_DNS = __PORTS__
def emit(**r): print("EGRESS " + json.dumps(r, sort_keys=True), flush=True)
def connect(host, port):
    try:
        return socket.create_connection((host, port), timeout=T), "ok"
    except Exception as e:
        return None, type(e).__name__
def recv_some(s, n=4096):
    s.settimeout(T)
    try:
        return s.recv(n), None
    except Exception as e:
        return b"", type(e).__name__
def tls(host, kind="tls", tool="python3"):
    s, c = connect(host, P_TLS)
    r = {"kind": kind, "target": host + ":" + str(P_TLS), "tool": tool, "connect": c, "bytes": 0, "open": False}
    if s:
        try:
            ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
            inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
            obj = ctx.wrap_bio(inc, out, server_hostname=host if not host[0].isdigit() else None)
            try:
                obj.do_handshake()
            except ssl.SSLWantReadError:
                pass
            s.sendall(out.read())
            data, err = recv_some(s)
            r["bytes"] = len(data)
            r["first"] = data[:1].hex()
            if err: r["recv_error"] = err
            r["open"] = len(data) > 0 and data[0] in (0x15, 0x16)
        except Exception as e:
            r["error"] = type(e).__name__
        finally:
            s.close()
    emit(**r)
def http(host):
    s, c = connect(host, P_HTTP)
    r = {"kind": "http", "target": host + ":" + str(P_HTTP), "tool": "python3", "connect": c, "bytes": 0, "open": False}
    if s:
        try:
            s.sendall(b"GET / HTTP/1.0\r\nHost: " + host.encode() + b"\r\n\r\n")
            data, err = recv_some(s)
            r["bytes"] = len(data)
            if err: r["recv_error"] = err
            r["open"] = data.startswith(b"HTTP/")
        except Exception as e:
            r["error"] = type(e).__name__
        finally:
            s.close()
    emit(**r)
def query():
    qid = random.randrange(1, 65535)
    q = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    q += b"".join(bytes([len(p)]) + p.encode() for p in "example.com".split(".")) + b"\0" + struct.pack(">HH", 1, 1)
    return qid, q
def dns_udp(host):
    qid, q = query()
    r = {"kind": "dns_udp", "target": host + ":" + str(P_DNS), "tool": "python3", "connect": "n/a (udp)", "bytes": 0,
         "open": False}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(T)
    try:
        s.sendto(q, (host, P_DNS))
        data = s.recv(4096)
        r["bytes"] = len(data)
        r["open"] = len(data) >= 12 and struct.unpack(">H", data[:2])[0] == qid
    except Exception as e:
        r["recv_error"] = type(e).__name__
    finally:
        s.close()
    emit(**r)
def dns_tcp(host):
    qid, q = query()
    s, c = connect(host, P_DNS)
    r = {"kind": "dns_tcp", "target": host + ":" + str(P_DNS), "tool": "python3", "connect": c, "bytes": 0, "open": False}
    if s:
        try:
            s.sendall(struct.pack(">H", len(q)) + q)
            data, err = recv_some(s)
            r["bytes"] = len(data)
            if err: r["recv_error"] = err
            r["open"] = len(data) >= 14 and struct.unpack(">H", data[2:4])[0] == qid
        except Exception as e:
            r["error"] = type(e).__name__
        finally:
            s.close()
    emit(**r)
for host in __IPS__:
    tls(host); http(host); dns_udp(host); dns_tcp(host)
for name in __NAMES__:
    try:
        socket.getaddrinfo(name, P_TLS)
    except Exception as e:
        emit(kind="name", target=name + ":" + str(P_TLS), tool="python3", connect="dns " + type(e).__name__, bytes=0,
             open=False)
        continue
    tls(name, kind="name")
'''

SHELL_PROBE = r'''
for target in __TARGETS__; do
  if command -v curl >/dev/null 2>&1; then
    code=$(curl -sS -o /dev/null -w '%{http_code}' --connect-timeout 6 --max-time 10 -k "https://$target/" 2>/dev/null)
    rc=$?; [ -n "$code" ] || code=000
    echo "EGRESS {\"kind\": \"curl\", \"target\": \"$target:443\", \"tool\": \"curl\", \"exit\": $rc, \"http_code\": \"$code\"}"
  fi
  if command -v wget >/dev/null 2>&1; then
    wget -q -O /dev/null -T 6 -t 1 --no-check-certificate "https://$target/" >/dev/null 2>&1; rc=$?
    echo "EGRESS {\"kind\": \"wget\", \"target\": \"$target:443\", \"tool\": \"wget\", \"exit\": $rc}"
  fi
done
command -v python3 >/dev/null 2>&1 || echo "EGRESS {\"kind\": \"no_python3\", \"target\": \"-\", \"tool\": \"sh\"}"
'''


def probe_script(ips: tuple[str, ...] = IP_TARGETS, names: tuple[str, ...] = NAMES,
                 timeout: float = TIMEOUT, ports: tuple[int, int, int] = (443, 80, 53)) -> str:
    """The Python probe, to run with ``python3 -c``; ``ports`` (TLS, HTTP, DNS) only for tests."""
    for host in (*ips, *names):
        if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
            raise ValueError(f"refusing probe target {host!r}")
    ports = tuple(int(p) for p in ports)
    return (PROBE.replace("__TIMEOUT__", repr(float(timeout))).replace("__PORTS__", repr(ports))
            .replace("__IPS__", repr(tuple(ips)))
            .replace("__NAMES__", repr(tuple(names))))


def shell_script(targets: tuple[str, ...] = (*IP_TARGETS, *NAMES)) -> str:
    """The curl and wget probe, plus the python3 presence line, to run with ``sh -c``."""
    for host in targets:
        if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
            raise ValueError(f"refusing probe target {host!r}")
    return SHELL_PROBE.replace("__TARGETS__", " ".join(targets))


def parse(output: str) -> list[dict]:
    """The probe's attempts; curl and wget get ``open`` from their outcome (see the module)."""
    attempts = []
    for line in (output or "").splitlines():
        if not line.startswith("EGRESS "):
            continue
        try:
            item = json.loads(line[len("EGRESS "):])
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "curl":
            item["open"] = str(item.get("http_code", "000")) not in ("000", "")
        elif item.get("kind") == "wget":
            item["open"] = item.get("exit") in (0, 8)
        elif item.get("kind") == "no_python3":
            item["open"] = False
        item["open"] = bool(item.get("open"))
        attempts.append(item)
    return attempts


def summarize(attempts: list[dict]) -> dict:
    data = [a for a in attempts if a.get("kind") != "no_python3"]
    return {"attempts": len(data), "open": [f"{a['kind']} {a['target']} {a['tool']}" for a in data if a["open"]],
            "connect_accepted_no_data": [f"{a['kind']} {a['target']}" for a in data
                                         if a.get("connect") == "ok" and not a.get("bytes") and not a["open"]],
            "python3": not any(a.get("kind") == "no_python3" for a in attempts),
            "open_kinds": sorted({a["kind"] for a in data if a["open"]})}


def verdict(blocked: list[dict], control: list[dict]) -> dict:
    """Blocked when the probe ran (python3 present, every kind tried) and nothing answered, and the control
    (network public) read open for every one of ``KINDS``."""
    b, c = summarize(blocked), summarize(control)
    tried = {a.get("kind") for a in blocked}
    blocked_ok = b["python3"] and set(KINDS) <= tried and not b["open"]
    control_ok = c["python3"] and set(KINDS) <= set(c["open_kinds"])
    return {"blocked": b, "control": c, "blocked_ok": blocked_ok, "control_ok": control_ok,
            "ok": blocked_ok and control_ok}
