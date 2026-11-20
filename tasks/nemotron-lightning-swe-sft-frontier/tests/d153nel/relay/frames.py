"""Wire format of the model only relay, protocol d153r/2 (DESIGN_v3 5.5).

One module serves both ends. The Judge imports it as
``d153nel.relay.frames``; inside a SWE-V agent sandbox ``relayd.py`` loads
it from its own directory and runs under ``python3.11 -I -S``, so this file
uses the standard library only and Python 3.11 syntax.

Uplink (relayd's stdout, read by the Judge with uncharged ``exec_wait``
long polls): one ASCII line per frame::

    R2 <seq> <type> <id> <sha16> <b64(zlib(payload))>\\n

* ``seq`` numbers every frame of one relayd instance from 1, so the Judge
  sees a gap (an E2B stream reattach can lose bytes without a truncation
  flag, RSI-Harness ``sandbox_e2b.py:1769-1797``) and asks for a RESEND
  from its 8 MiB ring.
* ``type`` is HELLO, REQ, CANCEL, ACK, STAT, SPILL or BYE.
* ``id`` is the request id, ``-`` when there is none, and
  ``<rid>:<part>:<parts>`` for one part of a REQ split into parts.
* ``sha16`` is the first 16 hex digits of the sha256 of ``<seq> <type>
  <id>\\n`` followed by the payload, so a line spliced from two damaged
  lines never passes.

A REQ payload is ``<json header>\\n<middle>``: method, target, HTTP
version and the raw header lines of the client request, plus the body
delta encoded against one of the last ``HISTORY`` bodies (common prefix
and suffix lengths, total length and sha256 of the rebuilt body).

Downlink (Judge to relayd): one message ``zlib(<json header>\\n<body>)``,
either in the environment of a ``relayd.py put`` exec (option A, at most
``A_MAX`` compressed bytes, which keeps argv plus environment under the
broker's 64 KiB cap) or as a file pair copied into the drop directory
(option B). Kinds: ``resp`` (status line, raw header lines, body),
``abort`` (close the client connection without an answer, as a failed
upstream connection would) and ``resend`` (re-emit frames from a sequence
number).

Path pinning: only ``POST /s/<own session>/...`` in plain origin form is
forwarded (``FORWARD_RE``); the session pattern is the NeMo Evaluator
proxy's own (``NEL 230c8411 adapters/proxy.py:54``).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import zlib

PROTOCOL = "d153r/2"
MAGIC = b"R2"
FRAME_TYPES = ("HELLO", "REQ", "CANCEL", "ACK", "STAT", "SPILL", "BYE")
_TYPE_SET = frozenset(FRAME_TYPES)

KIB = 1024
MIB = 1024 * KIB

# Sizes.
PART_RAW = 1 * MIB           # raw payload bytes per frame; larger REQ payloads are split
MAX_LINE = 2 * MIB           # one encoded frame line, newline included
MAX_BODY = 64 * MIB          # request or response body
MAX_HEAD_JSON = 1 * MIB      # JSON header of a REQ payload or a downlink message
MAX_PARTS = (MAX_BODY + MAX_HEAD_JSON) // PART_RAW + 1
MAX_HEADER_LINES = 256
MAX_HEADER_BYTES = 64 * KIB
HISTORY = 8                  # delta bases (DESIGN_v2 2.5.3)
MIN_DELTA = 64               # a delta must save at least this many bytes
RING_BYTES = 8 * MIB         # relayd's resend ring (DESIGN_v3 5.5)
RING_MIN_FRAMES = 16         # the ring keeps at least this many frames
ROTATE_AT = 15 * MIB         # stdout bytes after which relayd writes to the spill file
STDOUT_RESERVE = 512 * KIB   # stdout room kept after rotation for SPILL reminders
TAIL_LIMIT = 15 * MIB        # stdout bytes of one ``relayd.py tail`` exec
A_MAX = 48_750               # compressed downlink bytes of option A
COMMAND_CAP = 64 * KIB       # broker argv plus environment cap (sandbox_env_contracts.py:43)
MSG_ENV = "D153_MSG"
SPILL_NAME = "up.spill"
CTL_NAME = "relay.sock"
DROP_DIR = "drop"
PID_NAME = "relayd.pid"

# The NeMo Evaluator proxy's session pattern (adapters/proxy.py:54).
SESSION_RE = re.compile(r"^/s/([a-f0-9]+)(/.*)?$")
# What the relay forwards: origin form, no percent escapes, so the session
# relayd sees is the session the proxy sees after its own decoding.
FORWARD_RE = re.compile(
    r"^/s/(?P<sid>[a-f0-9]+)(?P<rest>/[A-Za-z0-9._~!$&'()*+,;=:@/-]*)?"
    r"(?:\?[\x21\x22\x24-\x7e]*)?$"
)
_ID_RE = re.compile(r"^(?:-|[0-9]{1,15}(?::[0-9]{1,6}:[0-9]{1,6})?)$")
_TOKEN_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_SHA16_RE = re.compile(rb"^[0-9a-f]{16}$")


class FrameError(ValueError):
    """A line or message that does not decode, or fails a bound or a hash."""


def sha16(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dumps(value) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True, sort_keys=True).encode("ascii")


# Frames.


class Frame:
    __slots__ = ("seq", "type", "id", "payload")

    def __init__(self, seq: int, ftype: str, fid: str, payload: bytes) -> None:
        self.seq = seq
        self.type = ftype
        self.id = fid
        self.payload = payload

    def json(self) -> dict:
        try:
            value = json.loads(self.payload)
        except ValueError as error:
            raise FrameError(f"{self.type} payload is not JSON") from error
        if not isinstance(value, dict):
            raise FrameError(f"{self.type} payload is not an object")
        return value

    def __repr__(self) -> str:
        return f"Frame({self.seq}, {self.type}, {self.id}, {len(self.payload)} B)"


def line_hash(seq: int, ftype: str, fid: str, payload: bytes) -> str:
    digest = hashlib.sha256(b"%d %s %s\n" % (seq, ftype.encode(), fid.encode()))
    digest.update(payload)
    return digest.hexdigest()[:16]


def encode_line(seq: int, ftype: str, fid: str, payload: bytes) -> bytes:
    if ftype not in _TYPE_SET:
        raise FrameError(f"unknown frame type {ftype}")
    if not _ID_RE.match(fid):
        raise FrameError(f"bad frame id {fid!r}")
    if len(payload) > PART_RAW + MAX_HEAD_JSON:
        raise FrameError("frame payload too large; split it")
    blob = base64.b64encode(zlib.compress(payload, 6))
    line = b"R2 %d %s %s %s %s\n" % (seq, ftype.encode(), fid.encode(), line_hash(seq, ftype, fid, payload).encode(),
                                      blob)
    if len(line) > MAX_LINE:
        raise FrameError("frame line too long")
    return line


def inflate(blob: bytes, limit: int) -> bytes:
    """zlib decompression bounded to ``limit`` output bytes."""
    stream = zlib.decompressobj()
    try:
        data = stream.decompress(blob, limit + 1)
    except zlib.error as error:
        raise FrameError(f"zlib: {error}") from error
    if len(data) > limit or stream.unconsumed_tail:
        raise FrameError("inflated payload exceeds its bound")
    if not stream.eof:
        raise FrameError("truncated zlib stream")
    if stream.unused_data:
        raise FrameError("trailing bytes after the zlib stream")
    return data


def decode_line(line: bytes) -> Frame:
    """One frame line (with or without its newline) to a checked Frame."""
    if line.endswith(b"\n"):
        line = line[:-1]
    if len(line) >= MAX_LINE:
        raise FrameError("frame line too long")
    parts = line.split(b" ")
    if len(parts) != 6 or parts[0] != MAGIC:
        raise FrameError("not a d153r/2 frame line")
    _, seq_raw, type_raw, id_raw, sha_raw, blob = parts
    if not seq_raw.isdigit() or len(seq_raw) > 15 or seq_raw.startswith(b"0"):
        raise FrameError("bad sequence number")
    try:
        ftype = type_raw.decode("ascii")
        fid = id_raw.decode("ascii")
    except UnicodeDecodeError as error:
        raise FrameError("non ASCII frame field") from error
    if ftype not in _TYPE_SET:
        raise FrameError(f"unknown frame type {ftype!r}")
    if not _ID_RE.match(fid):
        raise FrameError("bad frame id")
    if not _SHA16_RE.match(sha_raw):
        raise FrameError("bad payload hash field")
    try:
        compressed = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError) as error:
        raise FrameError("bad base64") from error
    payload = inflate(compressed, PART_RAW + MAX_HEAD_JSON)
    seq = int(seq_raw)
    if line_hash(seq, ftype, fid, payload).encode() != sha_raw:
        raise FrameError("frame hash mismatch")
    return Frame(seq, ftype, fid, payload)


def frame_type_of(line: bytes) -> str | None:
    """The type token of a frame line without decoding it (tail uses it)."""
    parts = line.split(b" ", 3)
    if len(parts) >= 3 and parts[0] == MAGIC:
        try:
            return parts[2].decode("ascii")
        except UnicodeDecodeError:
            return None
    return None


class LineSplitter:
    """Bytes of a stream to complete lines. A line longer than ``MAX_LINE``
    is dropped up to its newline and counted, so a damaged stream (lost
    bytes joined two lines) resynchronizes at the next newline."""

    def __init__(self, max_line: int = MAX_LINE) -> None:
        self._buf = bytearray()
        self._skipping = False
        self.max_line = max_line
        self.dropped_bytes = 0

    def feed(self, data: bytes) -> list[bytes]:
        lines: list[bytes] = []
        self._buf += data
        start = 0
        while True:
            end = self._buf.find(b"\n", start)
            if end < 0:
                break
            if self._skipping:
                self.dropped_bytes += end + 1 - start
                self._skipping = False
            else:
                lines.append(bytes(self._buf[start:end + 1]))
            start = end + 1
        del self._buf[:start]
        if len(self._buf) > self.max_line:
            self.dropped_bytes += len(self._buf)
            self._buf.clear()
            self._skipping = True
        return lines

    @property
    def pending(self) -> int:
        return len(self._buf)


# Body delta.


def common_prefix(a: bytes, b: bytes) -> int:
    n = min(len(a), len(b))
    ma, mb = memoryview(a), memoryview(b)
    i = 0
    block = 1 << 16
    while block:
        while i + block <= n and ma[i:i + block] == mb[i:i + block]:
            i += block
        block >>= 4
    return i


def common_suffix(a: bytes, b: bytes, limit: int) -> int:
    la, lb = len(a), len(b)
    n = max(0, min(limit, la, lb))
    ma, mb = memoryview(a), memoryview(b)
    i = 0
    block = 1 << 16
    while block:
        while i + block <= n and ma[la - i - block:la - i] == mb[lb - i - block:lb - i]:
            i += block
        block >>= 4
    return i


def choose_base(body: bytes, history) -> tuple:
    """(base rid or None, prefix, suffix) against the best of ``history``
    (an iterable of ``(rid, body)``)."""
    best = (None, 0, 0)
    for rid, base in history:
        prefix = common_prefix(base, body)
        suffix = common_suffix(base, body, min(len(base), len(body)) - prefix)
        if prefix + suffix > best[1] + best[2]:
            best = (rid, prefix, suffix)
    if best[1] + best[2] < MIN_DELTA:
        return (None, 0, 0)
    return best


def apply_delta(base: bytes, prefix: int, suffix: int, middle: bytes) -> bytes:
    if prefix < 0 or suffix < 0 or prefix + suffix > len(base):
        raise FrameError("delta bounds outside the base")
    tail = base[len(base) - suffix:] if suffix else b""
    return base[:prefix] + middle + tail


# Header lines.


def header_name(line: str) -> str:
    return line.split(":", 1)[0].strip().lower()


def check_header_lines(lines) -> list:
    if not isinstance(lines, list) or len(lines) > MAX_HEADER_LINES:
        raise FrameError("bad header list")
    total = 0
    for line in lines:
        if not isinstance(line, str) or any(c in line for c in "\r\n\x00"):
            raise FrameError("bad header line")
        name, sep, _ = line.partition(":")
        if not sep or not _TOKEN_RE.match(name):
            raise FrameError("bad header name")
        try:
            line.encode("latin-1")
        except UnicodeEncodeError as error:
            raise FrameError("header line is not latin-1") from error
        total += len(line) + 2
    if total > MAX_HEADER_BYTES:
        raise FrameError("header block too large")
    return lines


def set_content_length(lines: list, length: int, *, drop_transfer_encoding: bool = True) -> list:
    """Header lines with exactly one Content-Length equal to ``length``,
    written in place of the first Content-Length (or Transfer-Encoding)
    line, keeping the name's case and the spacing around the value."""
    out: list = []
    placed = False
    for line in lines:
        name = header_name(line)
        if name == "content-length" or (drop_transfer_encoding and name == "transfer-encoding"):
            if placed:
                continue
            raw_name, _, rest = line.partition(":")
            lead = rest[:len(rest) - len(rest.lstrip(" \t"))]
            trail = rest[len(rest.rstrip(" \t")):]
            if name == "transfer-encoding":
                raw_name, lead, trail = "Content-Length" if raw_name[:1].isupper() else "content-length", " ", ""
            out.append(f"{raw_name}:{lead}{length}{trail}")
            placed = True
        else:
            out.append(line)
    if not placed:
        out.append(f"content-length: {length}")
    return out


def status_code(status_line: str) -> int:
    parts = status_line.split(" ", 2)
    if len(parts) < 2 or not parts[1].isdigit():
        raise FrameError("bad status line")
    return int(parts[1])


def framed_headers(lines: list, status_line: str, length: int) -> list:
    """Response header lines with the framing a client needs: a correct
    Content-Length, except for statuses without a body (1xx, 204, 304),
    whose lines are kept as they are."""
    code = status_code(status_line)
    if code < 200 or code in (204, 304):
        return list(lines)
    return set_content_length(lines, length)


# REQ payloads.


def req_payload(method: str, target: str, version: str, headers: list, body: bytes, history) -> bytes:
    """The REQ payload of one request, delta encoded against ``history``."""
    base, prefix, suffix = choose_base(body, history)
    middle = body[prefix:len(body) - suffix] if (prefix or suffix) else body
    header = {
        "method": method, "target": target, "version": version, "headers": headers,
        "base": base, "prefix": prefix, "suffix": suffix,
        "length": len(body), "sha256": sha256(body),
    }
    return dumps(header) + b"\n" + middle


def split_parts(rid: int, payload: bytes) -> list:
    """``[(frame id, payload slice)]`` for one REQ payload."""
    if len(payload) <= PART_RAW:
        return [(str(rid), payload)]
    count = (len(payload) + PART_RAW - 1) // PART_RAW
    if count > MAX_PARTS:
        raise FrameError("request too large for the relay")
    return [(f"{rid}:{i}:{count}", payload[i * PART_RAW:(i + 1) * PART_RAW]) for i in range(count)]


class Request:
    __slots__ = ("rid", "method", "target", "version", "headers", "body")

    def __init__(self, rid, method, target, version, headers, body) -> None:
        self.rid = rid
        self.method = method
        self.target = target
        self.version = version
        self.headers = headers
        self.body = body


def decode_req(rid: int, payload: bytes, history: dict) -> Request:
    """Rebuild a request from its REQ payload; ``history`` maps rid to body."""
    head, sep, middle = payload.partition(b"\n")
    if not sep or len(head) > MAX_HEAD_JSON:
        raise FrameError("REQ payload without a header line")
    try:
        header = json.loads(head)
    except ValueError as error:
        raise FrameError("REQ header is not JSON") from error
    if not isinstance(header, dict):
        raise FrameError("REQ header is not an object")
    try:
        method, target, version = header["method"], header["target"], header["version"]
        headers = check_header_lines(header["headers"])
        base, prefix, suffix = header["base"], header["prefix"], header["suffix"]
        length, digest = header["length"], header["sha256"]
    except KeyError as error:
        raise FrameError(f"REQ header lacks {error}") from error
    for value in (method, target, version, digest):
        if not isinstance(value, str):
            raise FrameError("REQ header field type")
    for value in (prefix, suffix, length):
        if type(value) is not int or value < 0:
            raise FrameError("REQ header field type")
    if length > MAX_BODY:
        raise FrameError("REQ body too large")
    if base is None:
        if prefix or suffix:
            raise FrameError("delta without a base")
        body = middle
    else:
        if type(base) is not int or base not in history:
            raise FrameError("REQ delta base unknown")
        body = apply_delta(history[base], prefix, suffix, middle)
    if len(body) != length or sha256(body) != digest:
        raise FrameError("REQ body length or sha256 mismatch")
    return Request(rid, method, target, version, headers, body)


def parse_part_id(fid: str) -> tuple:
    """``(rid, part, parts)`` of a REQ frame id."""
    if ":" in fid:
        rid, part, parts = (int(x) for x in fid.split(":"))
        if parts < 2 or parts > MAX_PARTS or part >= parts:
            raise FrameError("bad REQ part numbers")
        return rid, part, parts
    if fid == "-":
        raise FrameError("REQ without an id")
    return int(fid), 0, 1


# Downlink messages.


def encode_msg(header: dict, body: bytes = b"") -> bytes:
    header = dict(header, length=len(body), sha256=sha256(body))
    return zlib.compress(dumps(header) + b"\n" + body, 6)


def decode_msg(blob: bytes) -> tuple:
    """``(header, body)`` of a downlink message, length and sha256 checked."""
    data = inflate(blob, MAX_BODY + MAX_HEAD_JSON)
    head, sep, body = data.partition(b"\n")
    if not sep:
        raise FrameError("message without a header line")
    try:
        header = json.loads(head)
    except ValueError as error:
        raise FrameError("message header is not JSON") from error
    if not isinstance(header, dict) or header.get("kind") not in ("resp", "abort", "resend"):
        raise FrameError("bad message kind")
    if header.get("length") != len(body) or header.get("sha256") != sha256(body):
        raise FrameError("message body length or sha256 mismatch")
    if type(header.get("id")) is not int:
        raise FrameError("message without an id")
    if header["kind"] == "resp":
        line = header.get("status_line")
        if not isinstance(line, str) or any(c in line for c in "\r\n\x00") or not line.startswith("HTTP/"):
            raise FrameError("bad status line")
        check_header_lines(header.get("headers"))
    if header["kind"] == "resend" and (type(header.get("from")) is not int or header["from"] < 1):
        raise FrameError("bad resend start")
    return header, body


def response_msg(rid: int, status_line: str, headers: list, body: bytes) -> bytes:
    return encode_msg({"kind": "resp", "id": rid, "status_line": status_line, "headers": headers}, body)


def abort_msg(rid: int, why: str) -> bytes:
    return encode_msg({"kind": "abort", "id": rid, "why": why[:200]})


def resend_msg(from_seq: int) -> bytes:
    return encode_msg({"kind": "resend", "id": 0, "from": from_seq})


# Requests on the wire.


def forward_session(method: str, target: str):
    """The session id a POST would be forwarded under, or None."""
    if method != "POST":
        return None
    match = FORWARD_RE.match(target)
    return match.group("sid") if match else None


def request_bytes(method: str, target: str, version: str, headers: list, body: bytes) -> bytes:
    lines = set_content_length(headers, len(body)) if (body or any(
        header_name(h) in ("content-length", "transfer-encoding") for h in headers)) else list(headers)
    head = f"{method} {target} {version}\r\n" + "".join(line + "\r\n" for line in lines) + "\r\n"
    return head.encode("latin-1") + body


def percentile(values, q: float):
    """Nearest rank percentile (q in 0..100) or None."""
    data = sorted(values)
    if not data:
        return None
    rank = max(1, min(len(data), int(-(-q * len(data) // 100))))
    return data[rank - 1]
