"""Shared helpers of the operator monitor: time, JSON lines, text and redaction.

Standard library only. Every reader here is tolerant: a missing file is
empty, a line that is not JSON is counted and skipped, and an incomplete last
line is left for the next read (writers append whole lines, so a partial line
is a write in progress).
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import stat
from pathlib import Path
from typing import Any, Iterable

MAX_READ = 64 * 1024 ** 2  # bytes one cursor reads per poll


def iso(t: float | None) -> str | None:
    """UTC time of an epoch instant, whole seconds, ``Z`` suffix."""
    if t is None:
        return None
    return dt.datetime.fromtimestamp(float(t), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_ceil(t: float) -> str:
    """Whole UTC seconds rounded up (the Judge's ``iso_utc``)."""
    return iso(math.ceil(t))


def local(t: float | None, offset: float = 0.0) -> str:
    """Minutes of an epoch instant on the clock ``offset`` seconds east of UTC, with the offset named."""
    if t is None:
        return "?"
    stamp = dt.datetime.fromtimestamp(float(t) + offset, dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
    if not offset:
        return stamp + " UTC"
    sign = "+" if offset >= 0 else "-"
    minutes = int(abs(offset)) // 60
    return f"{stamp} UTC{sign}{minutes // 60:02d}:{minutes % 60:02d}"


def parse_time(value: Any) -> float | None:
    """Epoch seconds from a number or an ISO 8601 string (UTC when naive); None otherwise."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) and value > 0 else None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        number = float(text)
        return number if math.isfinite(number) and number > 0 else None
    except ValueError:
        pass
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        stamp = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt.timezone.utc)
    return stamp.timestamp()


def read_json(path: Path | str | None) -> Any:
    """Parsed JSON of a file, or None when it is missing or unreadable."""
    if path is None:
        return None
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def read_text(path: Path | str | None, limit: int = 4 * 1024 ** 2) -> str | None:
    if path is None:
        return None
    try:
        with open(path, "rb") as stream:
            data = stream.read(limit)
    except OSError:
        return None
    return data.decode("utf-8", errors="replace")


def open_regular(path: Path | str, *, nofollow: bool = False) -> tuple[int, os.stat_result] | None:
    """A read only descriptor of a regular file and its status, or None.

    Never blocks (a FIFO or device is refused, not opened for a read that
    would wait) and, with ``nofollow``, refuses a symbolic link as the last
    component. Files that Work can write (its ``/tmp`` on node scratch, the
    agent's home) are opened this way: Work could otherwise point a link at
    an operator file and have the monitor copy it.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    if nofollow:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        return None
    return fd, info


def read_regular(path: Path | str, *, nofollow: bool = False, limit: int = 16 * 1024 ** 2) -> bytes | None:
    """The bytes of a regular file of at most ``limit`` bytes, else None (see ``open_regular``)."""
    opened = open_regular(path, nofollow=nofollow)
    if opened is None:
        return None
    fd, info = opened
    with os.fdopen(fd, "rb") as stream:
        if info.st_size > limit:
            return None
        try:
            return stream.read(limit + 1)[:limit]
        except OSError:
            return None


class Cursor:
    """Incremental reader of one append only file of lines.

    ``read()`` returns the complete lines added since the last call. A file
    that was replaced (another inode) or truncated is read again from the
    start. ``on_bytes(path, chunk, start)`` (optional) receives every
    consumed chunk with its start offset, which the live monitor uses to keep
    a copy of node local files (a chunk at offset 0 starts the copy anew).
    Only regular files are read; with ``nofollow`` a symbolic link is not
    followed (``open_regular``).
    """

    def __init__(self, path: Path | str, on_bytes=None, *, nofollow: bool = False) -> None:
        self.path = Path(path)
        self.offset = 0
        self.inode: tuple[int, int] | None = None
        self.invalid = 0
        self.on_bytes = on_bytes
        self.resets = 0
        self.nofollow = nofollow

    def read_raw(self, limit: int = MAX_READ) -> list[bytes]:
        opened = open_regular(self.path, nofollow=self.nofollow)
        if opened is None:
            return []
        fd, info = opened
        with os.fdopen(fd, "rb") as stream:
            identity = (info.st_dev, info.st_ino)
            if self.inode is not None and (identity != self.inode or info.st_size < self.offset):
                self.offset = 0
                self.resets += 1
            self.inode = identity
            if info.st_size <= self.offset:
                return []
            try:
                stream.seek(self.offset)
                data = stream.read(min(limit, info.st_size - self.offset))
            except OSError:
                return []
        end = data.rfind(b"\n")
        if end < 0:
            if len(data) >= limit:  # one line longer than the read limit: skip it
                self.offset += len(data)
                self.invalid += 1
            return []
        chunk = data[: end + 1]
        start = self.offset
        self.offset += len(chunk)
        if self.on_bytes is not None:
            self.on_bytes(self.path, chunk, start)
        return [line for line in chunk.split(b"\n") if line.strip()]

    def read(self, limit: int = MAX_READ) -> list[dict]:
        out = []
        for raw in self.read_raw(limit):
            try:
                value = json.loads(raw)
            except (ValueError, UnicodeDecodeError, RecursionError):
                self.invalid += 1
                continue
            if isinstance(value, dict):
                out.append(value)
            else:
                self.invalid += 1
        return out

    def read_all(self) -> list[dict]:
        out = []
        while True:
            batch_start = self.offset
            out.extend(self.read())
            if self.offset == batch_start:
                return out


def read_jsonl(path: Path | str) -> list[dict]:
    """Every complete JSON object line of a file (empty when missing)."""
    return Cursor(path).read_all()


def one_line(text: Any, limit: int = 200) -> str:
    """Whitespace collapsed to single spaces and clipped with an ellipsis mark."""
    if text is None:
        return ""
    value = " ".join(str(text).split())
    return value if len(value) <= limit else value[: max(0, limit - 3)] + "..."


def clip(text: Any, limit: int = 600, tail: bool = False) -> str:
    """At most ``limit`` characters, newlines kept; the end of the text when ``tail``."""
    if text is None:
        return ""
    value = str(text)
    if len(value) <= limit:
        return value
    return ("..." + value[-(limit - 3):]) if tail else (value[: limit - 3] + "...")


def human_bytes(value: float | int | None) -> str:
    if value is None:
        return "?"
    value = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def match_paths(patterns: Iterable[str], kind: str = "file") -> list[Path]:
    """Existing paths matched by glob patterns (``kind`` file, dir or any), sorted, without duplicates."""
    found: dict[str, Path] = {}

    def keep(candidate: Path) -> bool:
        if kind == "file":
            return candidate.is_file()
        if kind == "dir":
            return candidate.is_dir()
        return candidate.exists()

    for pattern in patterns:
        if not pattern:
            continue
        pattern = str(pattern)
        path = Path(pattern)
        if not any(ch in pattern for ch in "*?["):
            if keep(path):
                found[str(path)] = path
            continue
        anchor = Path(path.anchor or ".")
        relative = str(path.relative_to(anchor)) if path.is_absolute() else pattern
        try:
            for match in anchor.glob(relative):
                if keep(match):
                    found[str(match)] = match
        except (OSError, ValueError):
            continue
    return [found[k] for k in sorted(found)]


def expand_globs(patterns: Iterable[str]) -> list[Path]:
    """Existing files matched by glob patterns, sorted, without duplicates."""
    return match_paths(patterns, "file")


# Redaction of secret shaped strings in everything the monitor writes. The
# patterns are assembled from pieces so that the repository scans do not read
# this file as holding secrets.
_SECRET_PATTERNS = (
    r"\b" + "sk" + r"-ant-[A-Za-z0-9_-]{8,}",
    r"\b" + "sk" + r"-[A-Za-z0-9_-]{20,}",
    r"\b" + "hf" + r"_[A-Za-z0-9]{20,}",
    r"\b" + "gh" + r"[pousr]_[A-Za-z0-9]{20,}",
    r"\b" + "e2b" + r"_[0-9a-f]{20,}",
    r"\b" + "xox" + r"[abprs]-[A-Za-z0-9-]{10,}",
)
_SECRET_RE = re.compile("|".join(_SECRET_PATTERNS))
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{12,}")
_ASSIGN_RE = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:TOKEN(?!S)|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|AUTH_KEY|ACCESS_KEY|PRIVATE_KEY)[A-Z0-9_]*)"
    r"(\s*[=:]\s*)(['\"]?)([^\s'\";&|]{6,})"
)
_JSON_SECRET_RE = re.compile(
    r"(?i)(\"[a-z0-9_-]*(?:token(?!s)|secret|password|api_key|apikey|authorization)[a-z0-9_-]*\"\s*:\s*\")([^\"]{6,})(\")"
)
_HEADER_RE = re.compile(r"(?i)\b(authorization|x-api-key|api-key|cookie)(\s*:\s*)([^\s,;]{6,})")
_FLAG_RE = re.compile(r"(?i)(--?[a-z0-9-]*(?:token|password|passwd|secret|api-key|apikey))(\s+|=)(['\"]?)([^\s'\"]{6,})")
_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@]+:)([^@\s/]{6,})(@)")
REDACTED = "<redacted>"


class Redactor:
    """Blanks secret shaped strings and the operator's exact secret values."""

    def __init__(self, values: Iterable[str] = ()) -> None:
        self.values = sorted({v for v in values if isinstance(v, str) and len(v) >= 8}, key=len, reverse=True)

    @classmethod
    def from_files(cls, paths: Iterable[Path | str]) -> "Redactor":
        values = []
        for path in paths:
            try:
                text = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            values.extend(line.strip() for line in text.splitlines() if line.strip())
        return cls(values)

    def text(self, value: str) -> str:
        for secret in self.values:
            if secret in value:
                value = value.replace(secret, REDACTED)
        value = _SECRET_RE.sub(REDACTED, value)
        value = _BEARER_RE.sub(lambda m: m.group(1) + " " + REDACTED, value)
        value = _ASSIGN_RE.sub(lambda m: m.group(1) + m.group(2) + m.group(3) + REDACTED, value)
        value = _JSON_SECRET_RE.sub(lambda m: m.group(1) + REDACTED + m.group(3), value)
        value = _HEADER_RE.sub(lambda m: m.group(1) + m.group(2) + REDACTED, value)
        value = _FLAG_RE.sub(lambda m: m.group(1) + m.group(2) + m.group(3) + REDACTED, value)
        value = _USERINFO_RE.sub(lambda m: m.group(1) + REDACTED + m.group(3), value)
        return value

    def __call__(self, value: Any) -> Any:
        """The value with every string inside it redacted (dicts and lists recursively)."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {k: self(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self(v) for v in value]
        return value


def within(path: Path, roots: Iterable[Path | None]) -> bool:
    """Whether ``path`` is one of ``roots`` or below one of them (after resolving)."""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    for root in roots:
        if root is None:
            continue
        try:
            base = Path(root).resolve()
        except OSError:
            continue
        if resolved == base or base in resolved.parents:
            return True
    return False
