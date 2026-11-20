"""What the d153 screens read of a file that is not UTF-8 text (screens.py).

A task file that is not UTF-8 text without NUL bytes (``tree.read_text``) is
not skipped: its text is recovered and screened like any other file's.

* Compressed streams (gzip, bzip2, xz, zlib) are decompressed, and archives
  (zip, tar, either one compressed) are opened member by member, nested up to
  ``MAX_DEPTH`` levels; every member is read by these same rules, and the
  member names are screened as text too.
* Text in UTF-16 or UTF-32 (with a byte order mark, or UTF-16 without one,
  recognised by its NUL bytes on every other position) is decoded.
* Any other binary file is read as its bytes without NUL bytes, decoded as
  UTF-8 with the undecodable bytes left out, so plain text inside a binary
  container (a SQLite page, an uncompressed column, text sprinkled with NUL
  bytes) is screened.

Refused (rule names as Work's report shows them; an operator may admit one
exact file by its sha256, ``admission.unscanned_allow_sha256``, after reading
it):

* ``archive_unreadable``: a compressed or archive format the route does not
  open (zstd, 7z, rar, lz4, Unix compress), an encrypted zip member, a
  corrupt stream, or archives nested deeper than ``MAX_DEPTH``;
* ``archive_too_large``: more than ``MAX_EXPANDED`` bytes or ``MAX_MEMBERS``
  members once expanded (one file's whole expansion counted);
* ``binary_too_large``: a binary file of more than ``MAX_SCAN`` bytes that is
  neither text nor an archive.

What stays unread (INFERRED risk, V3_PLAN.md): text inside formats the route
does not decode (image codecs, compression inside columnar files, encrypted
or custom encoded data), and text encoded inside text (base64, for example).
"""
from __future__ import annotations

import bz2
import codecs
import gzip
import io
import lzma
import tarfile
import zipfile
import zlib

MAX_DEPTH = 5
MAX_EXPANDED = 256 << 20
MAX_MEMBERS = 10000
MAX_SCAN = 64 << 20

OPAQUE = ((b"\x28\xb5\x2f\xfd", "zstd"), (b"7z\xbc\xaf\x27\x1c", "7z"), (b"Rar!\x1a\x07", "rar"),
          (b"\x04\x22\x4d\x18", "lz4"), (b"\x1f\x9d", "compress"), (b"\x1f\xa0", "compress"))
STREAMS = ((b"\x1f\x8b", "gzip"), (b"BZh", "bz2"), (b"\xfd7zXZ\x00", "xz"))
ZIP = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


class Unscannable(Exception):
    def __init__(self, rule):
        super().__init__(rule)
        self.rule = rule


def sniff(data):
    """The container kind of the bytes: a stream, an archive, an opaque format, or None."""
    for magic, kind in OPAQUE:
        if data.startswith(magic):
            return "opaque"
    for magic, kind in STREAMS:
        if data.startswith(magic):
            return kind
    if data.startswith(ZIP):
        return "zip"
    if len(data) > 262 and data[257:262] == b"ustar":
        return "tar"
    if len(data) >= 2 and data[0] == 0x78 and (data[0] << 8 | data[1]) % 31 == 0:
        return "zlib"
    return None


def decode_text(data):
    """The text of UTF-8 (no NUL bytes), UTF-32 or UTF-16 bytes, else None."""
    if b"\x00" not in data:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    for bom, codec in ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
                       (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16")):
        if data.startswith(bom):
            try:
                return data.decode(codec)
            except UnicodeDecodeError:
                return None
    head = data[:4096]
    if len(head) >= 4 and len(head) % 2 == 0:
        even, odd = head[0::2], head[1::2]
        for zeros, codec in ((odd, "utf-16-le"), (even, "utf-16-be")):
            if zeros.count(0) >= 0.9 * len(zeros):
                try:
                    return data.decode(codec)
                except UnicodeDecodeError:
                    return None
    return None


class _State:
    def __init__(self, limit):
        self.left = limit
        self.members = 0

    def take(self, n):
        if n > self.left:
            raise Unscannable("archive_too_large")
        self.left -= n

    def member(self):
        self.members += 1
        if self.members > MAX_MEMBERS:
            raise Unscannable("archive_too_large")


def _bounded(read, state):
    out = read(state.left + 1)
    state.take(len(out))
    return out


def _decompress(kind, data, state):
    try:
        if kind == "gzip":
            return _bounded(gzip.GzipFile(fileobj=io.BytesIO(data)).read, state)
        if kind == "bz2":
            return _bounded(bz2.BZ2File(io.BytesIO(data)).read, state)
        if kind == "xz":
            return _bounded(lzma.LZMAFile(io.BytesIO(data)).read, state)
        stream = zlib.decompressobj()
        return _bounded(lambda n: stream.decompress(data, n), state)
    except Unscannable:
        raise
    except (OSError, EOFError, ValueError, zlib.error, lzma.LZMAError):
        return None


def _expand(data, depth, state, scan_limit):
    kind = sniff(data)
    if kind == "opaque":
        raise Unscannable("archive_unreadable")
    if kind in ("gzip", "bz2", "xz", "zlib"):
        if depth >= MAX_DEPTH:
            raise Unscannable("archive_unreadable")
        out = _decompress(kind, data, state)
        if out is None:
            if kind != "zlib":  # two bytes are a weak sign of zlib: read such a file as a binary instead
                raise Unscannable("archive_unreadable")
        else:
            yield from _expand(out, depth + 1, state, scan_limit)
            return
    if kind == "zip":
        if depth >= MAX_DEPTH:
            raise Unscannable("archive_unreadable")
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                infos = zf.infolist()
                yield "\n".join(i.filename for i in infos)
                for info in infos:
                    if info.is_dir():
                        continue
                    state.member()
                    if info.flag_bits & 0x1:
                        raise Unscannable("archive_unreadable")  # encrypted
                    with zf.open(info) as member:
                        body = _bounded(member.read, state)
                    yield from _expand(body, depth + 1, state, scan_limit)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, OSError, EOFError, zlib.error,
                lzma.LZMAError, ValueError, RuntimeError):
            raise Unscannable("archive_unreadable") from None
        return
    if kind == "tar":
        if depth >= MAX_DEPTH:
            raise Unscannable("archive_unreadable")
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
                names = []
                for member in tar:
                    state.member()
                    names.append(member.name)
                    if member.isfile():
                        body = _bounded(tar.extractfile(member).read, state)
                        yield from _expand(body, depth + 1, state, scan_limit)
                yield "\n".join(names)
        except (tarfile.TarError, OSError, EOFError, ValueError):
            raise Unscannable("archive_unreadable") from None
        return
    text = decode_text(data)
    if text is not None:
        yield text
        return
    if len(data) > scan_limit:
        raise Unscannable("binary_too_large")
    yield data.replace(b"\x00", b"").decode("utf-8", errors="ignore")


def texts(data, *, limit=MAX_EXPANDED, scan_limit=MAX_SCAN):
    """Every text the screens read of one file's bytes; raises Unscannable with the refusal rule."""
    yield from _expand(data, 0, _State(limit), scan_limit)
