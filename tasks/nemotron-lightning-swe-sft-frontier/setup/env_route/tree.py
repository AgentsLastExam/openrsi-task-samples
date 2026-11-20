"""Task trees: sanity limits, the content digest, a reproducible archive and a safe extraction.

``tree_sha256`` is the content identity of a task tree that the receipt names
(``task_sha256``) and that Work and the Judge recompute: sha256 over the lines
``[relative path, "x" or "-", sha256 of the file]`` (JSON, compact, one per
regular file), the rule of ``tree_files_digest`` in
``environment/tools/build.py`` for a tree without links. The order is
pathlib's (``sorted(root.rglob("*"))``): paths compared component by
component, which is not the order of the path strings (``a/b`` comes before
``a-b``, while the string ``"a-b"`` sorts before ``"a/b"``); a reimplementation
must compare the components. A task tree the
route admits has regular files and directories only: links, devices and
other special files are refused, and so are paths that are not plain
relative names.

``pack`` makes the archive Work fetches: a gzip compressed tar of the regular
files in that order, every entry with owner 0, empty owner names, mtime 0 and
mode 0755 for an executable file else 0644, gzip mtime 0, so the same tree
always packs to the same bytes (the receipt names their sha256 as
``archive_sha256``). ``unpack`` is the matching extraction with the same
refusals.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import stat
import tarfile
from pathlib import Path

MAX_FILES = 20000
MAX_BYTES = 1 << 30
MAX_FILE_BYTES = 512 << 20
NAME = re.compile(r"^[A-Za-z0-9._+@=,~-][A-Za-z0-9 ._+@=,~-]{0,254}$")


class TreeError(ValueError):
    pass


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def check_relpath(rel):
    parts = rel.split("/")
    if not rel or rel.startswith("/") or any(p in ("", ".", "..") or not NAME.fullmatch(p) for p in parts):
        raise TreeError(f"path {rel!r} is not a plain relative name")
    return rel


def files(root):
    """Sorted (relative path, Path) of the regular files under root, after the refusals."""
    root = Path(root)
    out = []
    total = 0
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        check_relpath(rel)
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise TreeError(f"{rel} is a link; a task tree holds regular files only")
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise TreeError(f"{rel} is a special file")
        if info.st_size > MAX_FILE_BYTES:
            raise TreeError(f"{rel} is larger than {MAX_FILE_BYTES} bytes")
        total += info.st_size
        out.append((rel, path))
        if len(out) > MAX_FILES or total > MAX_BYTES:
            raise TreeError(f"the tree holds more than {MAX_FILES} files or {MAX_BYTES} bytes")
    return out


def executable(path):
    return bool(Path(path).lstat().st_mode & 0o111)


def tree_sha256(root):
    digest = hashlib.sha256()
    for rel, path in files(root):
        entry = [rel, "x" if executable(path) else "-", sha256_file(path)]
        digest.update((json.dumps(entry, separators=(",", ":")) + "\n").encode())
    return digest.hexdigest()


def pack(root):
    """The reproducible tar.gz bytes of the tree."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for rel, path in files(root):
            info = tarfile.TarInfo(rel)
            info.size = path.stat().st_size
            info.mode = 0o755 if executable(path) else 0o644
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            with open(path, "rb") as stream:
                tar.addfile(info, stream)
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0, compresslevel=9) as stream:
        stream.write(raw.getvalue())
    return out.getvalue()


def unpack(data, dest):
    """Extract an archive made by pack into dest (which must not exist yet)."""
    dest = Path(dest)
    if dest.exists():
        raise TreeError(f"{dest} exists already")
    dest.mkdir(parents=True)
    count = total = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            check_relpath(member.name)
            if not member.isfile():
                raise TreeError(f"{member.name}: the archive holds regular files only")
            count += 1
            total += member.size
            if count > MAX_FILES or total > MAX_BYTES or member.size > MAX_FILE_BYTES:
                raise TreeError("the archive is larger than a task tree may be")
            target = dest / member.name
            target.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            with open(target, "wb") as stream:
                for block in iter(lambda: source.read(1 << 20), b""):
                    stream.write(block)
            os.chmod(target, 0o755 if member.mode & 0o111 else 0o644)
    return dest


def copy_tree(src, dest):
    """A plain copy of a checked tree (regular files and their modes only)."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=False)
    for rel, path in files(src):
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
        os.chmod(target, 0o755 if executable(path) else 0o644)
    return dest


def read_text(path, limit=MAX_FILE_BYTES):
    """The file's text when it is UTF-8 without NUL bytes, else None (a binary file)."""
    data = Path(path).read_bytes()[:limit]
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None
