"""HTTP/1.1, WebSocket and tunnel helpers on asyncio streams (standard library only).

The gateway speaks HTTP/1.1 to its clients and to its upstreams. This module
holds the wire level pieces: request and response heads, body framing
(Content-Length, chunked, until close), a small upstream client with an
optional CONNECT proxy, RFC 6455 frames, and the address checks of the
gate's CONNECT proxy.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import http
import ipaddress
import os
import re
import socket
import ssl
from urllib.parse import urlsplit

MAX_HEAD_BYTES = 64 * 1024
MAX_HEADERS = 200
READER_LIMIT = 1024 * 1024
HOP_BY_HOP = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
                        "trailers", "transfer-encoding", "upgrade", "proxy-connection"})
TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0, 1, 2, 8, 9, 10


class HttpError(Exception):
    """An error answered with a status code and a small body."""

    def __init__(self, status, message, *, headers=None, body=None, content_type="application/json", code=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = headers or []
        self.body = body
        self.content_type = content_type
        self.code = code


class Headers:
    """Ordered, case insensitive header list."""

    def __init__(self, items=()):
        self.items = [(str(k), str(v)) for k, v in items]

    def get(self, name, default=None):
        lname = name.lower()
        for key, value in self.items:
            if key.lower() == lname:
                return value
        return default

    def get_all(self, name):
        lname = name.lower()
        return [v for k, v in self.items if k.lower() == lname]

    def remove(self, *names):
        lnames = {n.lower() for n in names}
        self.items = [(k, v) for k, v in self.items if k.lower() not in lnames]

    def set(self, name, value):
        self.remove(name)
        self.items.append((name, str(value)))

    def add(self, name, value):
        self.items.append((name, str(value)))

    def __contains__(self, name):
        return self.get(name) is not None

    def copy(self):
        return Headers(self.items)

    def encode(self):
        out = []
        for key, value in self.items:
            if not TOKEN.match(key) or any(c in value for c in "\r\n\0"):
                raise ValueError("invalid header " + repr(key))
            out.append(f"{key}: {value}\r\n")
        return "".join(out).encode("latin-1")


def connection_tokens(headers):
    return {t.strip().lower() for v in headers.get_all("connection") for t in v.split(",") if t.strip()}


def end_to_end(headers, keep=()):
    """A copy without hop by hop headers (and those named in Connection), keeping the names in keep."""
    drop = (HOP_BY_HOP | connection_tokens(headers)) - {k.lower() for k in keep}
    return Headers((k, v) for k, v in headers.items if k.lower() not in drop)


def reason(status):
    try:
        return http.HTTPStatus(status).phrase
    except ValueError:
        return "Status"


async def read_head(reader, limit=MAX_HEAD_BYTES):
    """Bytes of one head up to and excluding the blank line; None on a clean EOF.

    Leading empty lines are skipped (RFC 9112 2.2).
    """
    lines = []
    total = 0
    try:
        while True:
            line = await reader.readuntil(b"\r\n")
            total += len(line)
            if total > limit:
                raise HttpError(431, "head too large")
            if line == b"\r\n":
                if lines:
                    break
                continue
            lines.append(line[:-2])
    except asyncio.IncompleteReadError as exc:
        if not exc.partial and not lines:
            return None
        raise HttpError(400, "incomplete head") from None
    except asyncio.LimitOverrunError:
        raise HttpError(431, "head too large") from None
    return b"\r\n".join(lines)


def parse_headers(lines):
    if len(lines) > MAX_HEADERS:
        raise HttpError(431, "too many headers")
    items = []
    for line in lines:
        if not line:
            continue
        if line[:1] in (" ", "\t"):
            raise HttpError(400, "obsolete line folding")
        name, sep, value = line.partition(":")
        if not sep or not TOKEN.match(name):
            raise HttpError(400, "malformed header line")
        items.append((name, value.strip(" \t")))
    return Headers(items)


class Request:
    def __init__(self, method, target, version, headers, reader, writer, *, tls, peer):
        self.method = method
        self.target = target
        self.version = version
        self.headers = headers
        self.reader = reader
        self.writer = writer
        self.tls = tls
        self.peer = peer
        if target.startswith("/"):
            path, _, query = target.partition("?")
        else:
            path, query = target, ""
        self.path = path
        self.query = query
        self.body = Body.for_request(reader, headers, writer=writer, version=version)

    @property
    def keep_alive(self):
        tokens = connection_tokens(self.headers)
        if self.version == "HTTP/1.0":
            return "keep-alive" in tokens
        return "close" not in tokens


async def read_request(reader, writer, *, tls, peer):
    head = await read_head(reader)
    if head is None:
        return None
    try:
        text = head.decode("latin-1")
    except UnicodeDecodeError:
        raise HttpError(400, "undecodable head") from None
    lines = text.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not TOKEN.match(parts[0]) or parts[2] not in ("HTTP/1.1", "HTTP/1.0") or not parts[1]:
        raise HttpError(400, "malformed request line")
    return Request(parts[0], parts[1], parts[2], parse_headers(lines[1:]), reader, writer, tls=tls, peer=peer)


class Body:
    """Body framing of one message: none, a known length, chunked, or until EOF."""

    def __init__(self, reader, mode, length=0, *, continue_writer=None):
        self.reader = reader
        self.mode = mode
        self.remaining = length
        self.done = mode == "none"
        self.continue_writer = continue_writer
        self.received = 0

    @classmethod
    def for_request(cls, reader, headers, *, writer=None, version="HTTP/1.1"):
        te = [t.strip().lower() for v in headers.get_all("transfer-encoding") for t in v.split(",") if t.strip()]
        lengths = headers.get_all("content-length")
        expect = (headers.get("expect") or "").lower() == "100-continue" and version == "HTTP/1.1"
        if te:
            if lengths or te[-1] != "chunked":
                raise HttpError(400, "unsupported transfer coding")
            return cls(reader, "chunked", continue_writer=writer if expect else None)
        if lengths:
            values = {v.strip() for raw in lengths for v in raw.split(",")}
            if len(values) != 1 or not next(iter(values)).isdigit():
                raise HttpError(400, "bad content length")
            length = int(next(iter(values)))
            return cls(reader, "length" if length else "none", length, continue_writer=writer if expect and length else None)
        return cls(reader, "none")

    @classmethod
    def for_response(cls, reader, headers, method, status):
        if method == "HEAD" or 100 <= status < 200 or status in (204, 304):
            return cls(reader, "none")
        te = [t.strip().lower() for v in headers.get_all("transfer-encoding") for t in v.split(",") if t.strip()]
        if te and te[-1] == "chunked":
            return cls(reader, "chunked")
        length = headers.get("content-length")
        if length is not None and length.strip().isdigit():
            n = int(length.strip())
            return cls(reader, "length" if n else "none", n)
        return cls(reader, "eof")

    async def _continue(self):
        if self.continue_writer is not None:
            self.continue_writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            await self.continue_writer.drain()
            self.continue_writer = None

    async def chunks(self, size=65536):
        await self._continue()
        while not self.done:
            if self.mode == "length":
                data = await self.reader.read(min(size, self.remaining))
                if not data:
                    raise ConnectionError("body ended early")
                self.remaining -= len(data)
                self.done = self.remaining == 0
            elif self.mode == "eof":
                data = await self.reader.read(size)
                if not data:
                    self.done = True
                    return
            else:
                if self.remaining == 0:
                    line = await self.reader.readuntil(b"\r\n")
                    n = int(line.split(b";", 1)[0].strip() or b"x", 16)
                    if n == 0:
                        while (await self.reader.readuntil(b"\r\n")) != b"\r\n":
                            pass
                        self.done = True
                        return
                    self.remaining = n
                data = await self.reader.read(min(size, self.remaining))
                if not data:
                    raise ConnectionError("chunk ended early")
                self.remaining -= len(data)
                if self.remaining == 0:
                    if await self.reader.readexactly(2) != b"\r\n":
                        raise ConnectionError("bad chunk terminator")
            self.received += len(data)
            yield data

    async def read(self, limit):
        parts = []
        total = 0
        try:
            async for data in self.chunks():
                total += len(data)
                if total > limit:
                    raise HttpError(413, "body too large")
                parts.append(data)
        except (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            raise HttpError(400, "malformed body") from None
        return b"".join(parts)

    async def drain(self, limit=1 << 20):
        async for _ in self.chunks():
            limit -= 1
            if limit < 0:
                raise HttpError(413, "body too large")


class ResponseWriter:
    """One response: Content-Length when known, else chunked (HTTP/1.1) or close delimited."""

    def __init__(self, writer, *, version="HTTP/1.1", head=False):
        self.writer = writer
        self.version = version
        self.head = head
        self.mode = None
        self.close_after = False
        self.status = None
        self.sent = 0

    @property
    def started(self):
        return self.mode is not None

    async def start(self, status, headers=None, length=None):
        headers = headers.copy() if isinstance(headers, Headers) else Headers(headers or [])
        headers.remove("content-length", "transfer-encoding", "connection", "keep-alive")
        if 100 <= status < 200 or status in (204, 304):
            self.mode = "none"
        elif length is not None:
            headers.set("Content-Length", str(length))
            self.mode = "length"
        elif self.version == "HTTP/1.1":
            headers.set("Transfer-Encoding", "chunked")
            self.mode = "chunked"
        else:
            self.mode = "eof"
            self.close_after = True
        if self.close_after:
            headers.set("Connection", "close")
        self.status = status
        self.writer.write(f"{self.version} {status} {reason(status)}\r\n".encode("latin-1") + headers.encode() + b"\r\n")
        await self.writer.drain()

    async def write(self, data):
        if not data or self.head or self.mode == "none":
            return
        self.sent += len(data)
        if self.mode == "chunked":
            self.writer.write(b"%x\r\n" % len(data) + data + b"\r\n")
        else:
            self.writer.write(data)
        await self.writer.drain()

    async def finish(self):
        if self.mode == "chunked" and not self.head:
            self.writer.write(b"0\r\n\r\n")
        await self.writer.drain()


async def send_simple(writer, status, body=b"", content_type="application/json", headers=None, *, head=False,
                      version="HTTP/1.1", close=False):
    out = ResponseWriter(writer, version=version, head=head)
    hdrs = Headers(headers or [])
    if body or status not in (204, 304):
        hdrs.set("Content-Type", content_type)
    if close:
        out.close_after = True
    await out.start(status, hdrs, length=len(body))
    await out.write(body)
    await out.finish()
    return out


# Upstream client.

class UpstreamResponse:
    def __init__(self, status, version, headers, reader, writer, method):
        self.status = status
        self.version = version
        self.headers = headers
        self.reader = reader
        self.writer = writer
        self.body = Body.for_response(reader, headers, method, status)

    def chunks(self, size=65536):
        return self.body.chunks(size)

    async def read(self, limit):
        parts = []
        total = 0
        async for data in self.chunks():
            total += len(data)
            if total > limit:
                raise HttpError(502, "upstream body too large")
            parts.append(data)
        return b"".join(parts)

    def close(self):
        try:
            self.writer.close()
        except Exception:  # noqa: BLE001
            pass


def _client_context(cafile=None):
    context = ssl.create_default_context(cafile=cafile)
    context.set_alpn_protocols(["http/1.1"])
    return context


class Upstream:
    """One connection per request; optional plain HTTP CONNECT proxy."""

    def __init__(self, *, connect_timeout=30.0, proxy=None, cafile=None):
        self.connect_timeout = connect_timeout
        self.proxy = urlsplit(proxy) if proxy else None
        self.context = _client_context(cafile)

    async def tunnel(self, host, port):
        """A raw stream to host:port, through the CONNECT proxy when one is configured."""
        if self.proxy is None:
            return await asyncio.wait_for(asyncio.open_connection(host, port, limit=READER_LIMIT), self.connect_timeout)
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.proxy.hostname, self.proxy.port or 3128, limit=READER_LIMIT), self.connect_timeout)
        authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        writer.write(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode("latin-1"))
        await writer.drain()
        head = await asyncio.wait_for(read_head(reader), self.connect_timeout)
        status_line = (head or b"").split(b"\r\n", 1)[0].split(b" ")
        if len(status_line) < 2 or status_line[1] != b"200":
            writer.close()
            raise HttpError(502, "upstream proxy refused the tunnel")
        return reader, writer

    async def open(self, url):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise HttpError(502, "bad upstream url")
        host = parts.hostname
        port = parts.port or (443 if parts.scheme == "https" else 80)
        tls = parts.scheme == "https"
        if self.proxy is None:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, ssl=self.context if tls else None,
                                        server_hostname=host if tls else None, limit=READER_LIMIT),
                self.connect_timeout)
            return reader, writer, parts
        reader, writer = await self.tunnel(host, port)
        if tls:
            await writer.start_tls(self.context, server_hostname=host)
        return reader, writer, parts

    async def request(self, method, url, headers, body=None, *, timeout=None, extra_lines=None):
        reader, writer, parts = await self.open(url)
        try:
            hdrs = headers.copy()
            hdrs.remove("host", "content-length", "transfer-encoding", "connection")
            default_port = 443 if parts.scheme == "https" else 80
            host = parts.hostname if ":" not in parts.hostname else f"[{parts.hostname}]"
            hdrs.items.insert(0, ("Host", host if (parts.port or default_port) == default_port else f"{host}:{parts.port}"))
            for key, value in extra_lines or []:
                hdrs.add(key, value)
            # One connection per request; an upgrade (the WebSocket handshake
            # of the agent route) keeps the connection and says so.
            hdrs.set("Connection", "Upgrade" if hdrs.get("upgrade") else "close")
            if isinstance(body, (bytes, bytearray)):
                if body or method in ("POST", "PUT", "PATCH"):
                    hdrs.set("Content-Length", str(len(body)))
            target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
            writer.write(f"{method} {target} HTTP/1.1\r\n".encode("latin-1") + hdrs.encode() + b"\r\n")
            if isinstance(body, (bytes, bytearray)):
                writer.write(body)
            await writer.drain()
            while True:
                head = await asyncio.wait_for(read_head(reader), timeout)
                if head is None:
                    raise ConnectionError("upstream closed before responding")
                lines = head.decode("latin-1").split("\r\n")
                status_parts = lines[0].split(" ", 2)
                if len(status_parts) < 2 or not status_parts[1].isdigit():
                    raise ConnectionError("malformed upstream status line")
                status = int(status_parts[1])
                if 100 <= status < 200 and status != 101:
                    continue
                return UpstreamResponse(status, status_parts[0], parse_headers(lines[1:]), reader, writer, method)
        except BaseException:
            writer.close()
            raise


# Addresses for the gate's CONNECT proxy.

def is_public_address(address):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def resolve_target(host, port, allow_private=()):
    """Addresses of host that a tunnel may reach: public ones only, unless host is listed in allow_private."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = []
    for info in infos:
        address = info[4][0]
        if address not in addresses:
            addresses.append(address)
    if host in allow_private:
        return addresses
    allowed = [a for a in addresses if is_public_address(a)]
    if not allowed:
        raise HttpError(403, "target resolves to a non public address")
    return allowed


async def pipe(source, sink, counter, idle):
    """Copy bytes until EOF or idle timeout; counter is a one element list."""
    try:
        while True:
            data = await asyncio.wait_for(source.read(65536), idle)
            if not data:
                break
            counter[0] += len(data)
            sink.write(data)
            await sink.drain()
    except (asyncio.TimeoutError, ConnectionError, OSError):
        pass
    finally:
        try:
            if sink.can_write_eof():
                sink.write_eof()
        except (OSError, RuntimeError):
            pass


# WebSocket frames (RFC 6455).

def ws_accept(key):
    return base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")


class Frame:
    __slots__ = ("fin", "rsv", "opcode", "mask", "payload", "raw")

    def __init__(self, fin, rsv, opcode, mask, payload, raw):
        self.fin, self.rsv, self.opcode, self.mask, self.payload, self.raw = fin, rsv, opcode, mask, payload, raw


def _apply_mask(data, mask):
    if not mask:
        return data
    n = len(data)
    key = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big") if n else b""


async def read_frame(reader, max_payload=64 * 1024 * 1024):
    head = await reader.readexactly(2)
    fin = bool(head[0] & 0x80)
    rsv = (head[0] >> 4) & 0x07
    opcode = head[0] & 0x0F
    masked = bool(head[1] & 0x80)
    length = head[1] & 0x7F
    raw = bytearray(head)
    if length == 126:
        ext = await reader.readexactly(2)
        raw += ext
        length = int.from_bytes(ext, "big")
    elif length == 127:
        ext = await reader.readexactly(8)
        raw += ext
        length = int.from_bytes(ext, "big")
    if length > max_payload:
        raise HttpError(413, "websocket frame too large")
    mask = b""
    if masked:
        mask = await reader.readexactly(4)
        raw += mask
    data = await reader.readexactly(length) if length else b""
    raw += data
    return Frame(fin, rsv, opcode, mask, _apply_mask(data, mask), bytes(raw))


def build_frame(opcode, payload, *, fin=True, mask=False):
    first = (0x80 if fin else 0) | opcode
    n = len(payload)
    mask_bit = 0x80 if mask else 0
    if n < 126:
        head = bytes([first, mask_bit | n])
    elif n < 65536:
        head = bytes([first, mask_bit | 126]) + n.to_bytes(2, "big")
    else:
        head = bytes([first, mask_bit | 127]) + n.to_bytes(8, "big")
    if mask:
        key = os.urandom(4)
        return head + key + _apply_mask(payload, key)
    return head + payload


def close_payload(code, text=""):
    return code.to_bytes(2, "big") + text.encode("utf-8")[:120]
