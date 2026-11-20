#!/usr/bin/env python3
"""Workspace and candidate inventories (operator tooling, work package 16).

Hashes establish copy identity only, not training provenance or runtime trust.
Nothing here is part of Agent scoring.

* ``inventory(root)`` and ``fingerprint(entries)``: the complete inventory of an
  exported workspace (the v1 export check, kept for ``setup/prepare.py``).
* ``tree_entries(root, prefix)``: the inventory of one tree, with every key
  under ``prefix``.  ``candidate_entries(path)`` is that tree under the key
  ``candidate``, so ``candidate_sha256`` of a run's ``workspace/candidate``
  equals the v1 definition (the workspace fingerprint restricted to
  ``candidate`` and ``candidate/...``).
* The FINAL run (DESIGN_v3 3.2) copies the selected candidate into its own
  Work with the stub agent (``setup/calibration-agent/codex``, plan
  ``final:3``).  The stub computes the same ``candidate_sha256`` inside Work,
  with its own copy of these functions (the stub must be a single file); the
  operator passes the value computed here as ``D153_STUB_CANDIDATE_SHA256``,
  and ``setup/tests/test_operator_tools.py`` keeps both implementations equal.

Command line:

  python setup/workspace.py candidate RUN_ROOT/RUN/workspace/candidate   {candidate_sha256, files, bytes}
  python setup/workspace.py inventory DIR [--prefix NAME]                {sha256, entries}
  python setup/workspace.py compare A B                                  first differing key, exit 1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

CANDIDATE = "candidate"


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def tree_entries(root, prefix: str = "") -> dict[str, dict]:
    """Every path below ``root`` (``root`` itself included) keyed by its
    POSIX path relative to ``root`` joined under ``prefix``: mode bits, and
    type with the sha256 and size of a file or the target of a link.  Links
    are never followed; sockets, fifos and devices are refused."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError("A real directory is required: " + str(root))
    paths = [root]

    def unreadable(error):
        raise error

    for folder, dirs, files in os.walk(root, followlinks=False, onerror=unreadable):
        paths.extend(Path(folder) / name for name in dirs + files)
    entries = {}
    for path in sorted(paths):
        info = path.lstat()
        entry = {"mode": stat.S_IMODE(info.st_mode)}
        if stat.S_ISLNK(info.st_mode):
            entry.update(type="link", target=os.readlink(path))
        elif stat.S_ISDIR(info.st_mode):
            entry.update(type="dir")
        elif stat.S_ISREG(info.st_mode):
            entry.update(type="file", size=info.st_size, sha256=_file_sha256(path))
        else:
            raise RuntimeError("Close or remove sockets, fifos and devices before export: " + str(path))
        relative = path.relative_to(root).as_posix()
        if prefix:
            key = prefix if relative == "." else prefix + "/" + relative
        else:
            key = relative
        entries[key] = entry
    return entries


def inventory(root):
    """The complete inventory of an exported workspace (v1 layout check)."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError("A complete regular workspace export is required: " + str(root))
    for name in ["candidate", "candidate/model", "research", "runs", "nemotron"]:
        path = root / name
        if path.is_symlink() or not path.is_dir():
            raise RuntimeError("Required workspace directory is unavailable: " + str(path))
    for name in ["candidate/training-data.jsonl", "candidate/sft.yaml"]:
        path = root / name
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Required candidate file is unavailable: " + str(path))
    if not any((root / "candidate/model").glob("*.safetensors")):
        raise RuntimeError("Workspace export has no materialized candidate weights.")
    return tree_entries(root)


def fingerprint(entries):
    return hashlib.sha256(json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def candidate_entries(path) -> dict[str, dict]:
    """The inventory of one candidate directory under the key ``candidate``."""
    return tree_entries(path, CANDIDATE)


def candidate_sha256(path) -> str:
    return fingerprint(candidate_entries(path))


def first_difference(left: dict, right: dict) -> str | None:
    for name in sorted(set(left) | set(right)):
        if left.get(name) != right.get(name):
            return name
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Workspace and candidate inventories.")
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("candidate", help="candidate_sha256 of a candidate directory")
    c.add_argument("path", type=Path)
    i = sub.add_parser("inventory", help="inventory of a tree")
    i.add_argument("path", type=Path)
    i.add_argument("--prefix", default="")
    i.add_argument("--entries", action="store_true", help="print every entry, not only the sha256")
    d = sub.add_parser("compare", help="compare two trees (same prefix)")
    d.add_argument("left", type=Path)
    d.add_argument("right", type=Path)
    args = parser.parse_args(argv)
    if args.command == "candidate":
        entries = candidate_entries(args.path)
        files = [e for e in entries.values() if e["type"] == "file"]
        print(json.dumps({"candidate_sha256": fingerprint(entries), "files": len(files),
                          "bytes": sum(e["size"] for e in files)}))
        return 0
    if args.command == "inventory":
        entries = tree_entries(args.path, args.prefix)
        out = {"sha256": fingerprint(entries), "count": len(entries)}
        if args.entries:
            out["entries"] = entries
        print(json.dumps(out, sort_keys=True))
        return 0
    left, right = tree_entries(args.left, CANDIDATE), tree_entries(args.right, CANDIDATE)
    name = first_difference(left, right)
    print(json.dumps({"equal": name is None, "first_difference": name}))
    return 0 if name is None else 1


if __name__ == "__main__":
    sys.exit(main())
