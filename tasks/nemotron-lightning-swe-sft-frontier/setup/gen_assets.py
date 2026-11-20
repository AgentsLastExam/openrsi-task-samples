#!/usr/bin/env python3
"""Vendored Harbor benchmark assets of d153 (work package 9).

Every file below is written by this script from pinned public sources and
nothing else; paths are relative to the task root:

  tests/assets/harbor/swebench-verified@1.0.tar
      the tree datasets/swebench-verified of laude-institute/harbor-datasets
      at 86723674 (500 task dirs), byte for byte from git
  tests/assets/harbor/terminal-bench-2-1.tar
      the tree tasks of harbor-framework/terminal-bench-2-1 at c5ee500c
      (89 task dirs plus README.md and dataset.toml), byte for byte from git
  tests/assets/harbor/registry.json
      the upstream Harbor registry entry swebench-verified@1.0 (registry.json
      of harbor-framework/harbor at 00c19fe2, the last main commit before
      the cutoff T; the file is unchanged on main from 2026-06-15 to
      2026-10-04)
  tests/assets/harbor/overrides/*.json
      registry shards: the held out (450) and mini (50) split datasets,
      whose task entries are the upstream ones, and a byte copy of NeMo
      Evaluator's TB2.1 shard
  tests/assets/harbor/overlays/<dataset>@<version>/<task>/**
      byte copies of NeMo Evaluator's task overlays, under every SWE dataset
      that contains the task (NEL warns about overlay dirs whose task is
      absent, so none is placed where its task is missing)
  tests/assets/harbor/LICENSE-nemo-evaluator, LICENSE-terminal-bench-2-1
      upstream license texts of the vendored files (harbor-datasets carries
      no license file at 86723674)
  tests/assets/harbor/pins.json
      provenance: repositories, commits, git tree ids, sha256 of every
      output, per task tree ids, overlay and shard git blob ids
  tests/assets/splits.json
      held out 450, mini 50, TB2.1 89 (disjoint), with NEL names and the
      NEL cache dir name of each dataset
  tests/assets/network-grade-allowed.json
      the public verify set the task owner approved (10 ids: decision 8's 7
      and the 3 sphinx mini ids added 2026-10-05)
  tests/assets/network-grade.json
      the public verify list; initial content is the approved set with
      status "default"; setup/prepare.py gate-freeze rewrites it with
      status "frozen", and this script never overwrites a frozen list
  environment/swebench/mini.tar
      the 50 mini task dirs at 86723674 with NEL's overlays applied (none
      of the 4 overlays belongs to a mini task, so every task dir equals git)
  environment/dev.jsonl
      one row per mini instance: id, repo, version, verify network and
      whether Work can grade it offline (the network ids through their
      recorded web replay, decision 13); derived from the mini tar, the mini
      ids and the constants here, and checked by regeneration (not pinned
      by hash in pins.json, so a change of the replay set needs no new pins)

Tar format (all three tars): ustar, members in git tree order with each
directory before its contents, directories 0755, files 0644 or 0755 as git
records them, uid and gid 0, empty owner names, mtime equal to the committer
time of the pinned commit, two zero blocks, padded to 10240 bytes.  The
content of each tar hashes to the pinned git tree id (pins.json), which
anyone can recompute with `git rev-parse <commit>:<path>`.

Sources are named in a JSON file given with --sources:

  {
    "harbor_datasets": "<clone of laude-institute/harbor-datasets holding 86723674>",
    "terminal_bench_2_1": "<clone of harbor-framework/terminal-bench-2-1 holding c5ee500c>",
    "nel": "<git checkout of NVIDIA-NeMo/Evaluator holding 230c8411>",
    "harbor_registry": "<registry.json of harbor-framework/harbor at 00c19fe2>",
    "mini_ids": "<text file: the 50 ids of MariusHobbhahn/swe-bench-verified-mini at b316c349>",
    "heldout_ids": "<optional text file: the expected 450 held out ids, cross check only>"
  }

Usage:
  python setup/gen_assets.py --sources SOURCES.json            write every file
  python setup/gen_assets.py --sources SOURCES.json --check    regenerate in memory, compare bytes
  python setup/gen_assets.py --verify                          offline check of the files on disk
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path

TASK_ROOT = Path(__file__).resolve().parents[1]

SWE_REPO = "https://github.com/laude-institute/harbor-datasets.git"
SWE_COMMIT = "86723674f04e4209ac479d0fb75d9d9f44b4377e"
SWE_PATH = "datasets/swebench-verified"
SWE_TREE = "a7a1bf388872b81824b35554c27b5e8a1fc273e9"
SWE_COUNT = 500

TB_REPO = "https://github.com/harbor-framework/terminal-bench-2-1.git"
TB_COMMIT = "c5ee500c185224c97cd6caff7866a990a0057f41"
TB_PATH = "tasks"
TB_TREE = "2f0f5fdc68f0befd9b4745386eb8698264b00d8a"
TB_COUNT = 89

NEL_REPO = "https://github.com/NVIDIA-NeMo/Evaluator.git"
NEL_COMMIT = "230c8411fff82fa581195b7d088d7fb67d3bc98c"
NEL_OVERLAY_ROOT = "harbor_datasets/task_overlays"
NEL_TB_SHARD = "harbor_datasets/registry_overrides/terminal_bench_2_1.json"

HARBOR_REPO = "https://github.com/harbor-framework/harbor.git"
HARBOR_REGISTRY_COMMIT = "00c19fe2a9c1b9b7ed07efc270412007ac4cb3da"
HARBOR_REGISTRY_SHA256 = "da1446bce05eabbd72a25eb9eef5a2f5db94645ce88c28e2497581433b3d2e60"

MINI_SOURCE = "MariusHobbhahn/swe-bench-verified-mini@b316c349947c29963fce3f4a65967c9807a4b673"
MINI_COUNT = 50
HELDOUT_COUNT = SWE_COUNT - MINI_COUNT

# The SWE-V instances whose official tests need the internet, approved by
# the task owner: decision 8's seven ids, plus three sphinx ids of mini whose
# tests reach public hosts in the M1 verify runs (owner decision 2026-10-05).
# Only the task owner changes this set (setup/prepare.py gate-freeze refuses
# any id outside it). Work's sandboxes have no network: a mini id here is
# gradeable in Work only through its recorded web replay (below).
DECISION8_PUBLIC_VERIFY = (
    "matplotlib__matplotlib-20488",
    "psf__requests-1142",
    "psf__requests-1724",
    "psf__requests-1766",
    "psf__requests-1921",
    "psf__requests-2317",
    "sphinx-doc__sphinx-7985",
)
ADDED_PUBLIC_VERIFY = (
    "sphinx-doc__sphinx-10435",
    "sphinx-doc__sphinx-8269",
    "sphinx-doc__sphinx-8475",
)
PUBLIC_VERIFY = tuple(sorted(DECISION8_PUBLIC_VERIFY + ADDED_PUBLIC_VERIFY))
# The mini ids of PUBLIC_VERIFY that Work grades through their recorded web
# replay (decision 13; environment/web-replay, accepted on the rig on
# 2026-10-05: online gold 1 and empty 0, replay gold 1 and empty 0, per test
# results identical; see environment/web-replay/acceptance.json). Their
# dev.jsonl rows keep verify_network public (the Judge's) with
# work_gradeable true.
WEB_REPLAY_GRADEABLE = (
    "sphinx-doc__sphinx-10435",
    "sphinx-doc__sphinx-7985",
    "sphinx-doc__sphinx-8269",
    "sphinx-doc__sphinx-8475",
)

# Datasets: key -> (registry name, version, NEL benchmark name).  The TB2.1
# name is the reference playbook's (no version, NEL picks 1.0).
DATASETS = {
    "full": ("swebench-verified", "1.0", "harbor://swebench-verified@1.0"),
    "heldout": ("swebench-verified-heldout", "1.0", "harbor://swebench-verified-heldout@1.0"),
    "mini": ("swebench-verified-mini", "1.0", "harbor://swebench-verified-mini@1.0"),
    "tb21": ("terminal-bench/terminal-bench-2-1", "1.0", "harbor://terminal-bench/terminal-bench-2-1"),
}
SWE_TAR = "tests/assets/harbor/swebench-verified@1.0.tar"
TB_TAR = "tests/assets/harbor/terminal-bench-2-1.tar"
MINI_TAR = "environment/swebench/mini.tar"
HARBOR_DIR = "tests/assets/harbor"
PINS = "tests/assets/harbor/pins.json"
SPLITS = "tests/assets/splits.json"
NETWORK_GRADE = "tests/assets/network-grade.json"
NETWORK_ALLOWED = "tests/assets/network-grade-allowed.json"
DEV_JSONL = "environment/dev.jsonl"

TAR_RECORD = 10240


# -- names NEL derives -----------------------------------------------------


def nel_cache_dir(nel_name: str) -> str:
    """The dir under HARBOR_DATASETS_DIR that NEL's harbor factory reads
    (nemo_evaluator/environments/registry.py `_make_harbor`)."""
    rest = nel_name.removeprefix("harbor://")
    return rest.replace("/", "__")


def overlay_key(name: str, version: str) -> str:
    """NEL's overlay dir name (environments/harbor.py `_apply_task_overlays`)."""
    return f"{name.replace('/', '__')}@{version}"


# -- git objects -------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    path: str  # relative, "/" separated, no trailing slash
    kind: str  # "dir", "file" or "link"
    mode: int  # 0o755 for dirs and executables, else 0o644 (links 0o777)
    data: bytes = b""  # file bytes, or the link target


def git_mode(entry: Entry) -> str:
    if entry.kind == "link":
        return "120000"
    if entry.kind == "dir":
        return "40000"
    return "100755" if entry.mode & 0o111 else "100644"


def blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def tree_id(entries: list[Entry]) -> str:
    """The git tree id of the files and links in ``entries`` (directories
    are implied by paths, as in git)."""
    root: dict = {}
    for e in entries:
        if e.kind == "dir":
            continue
        parts = e.path.split("/")
        node = root
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise ValueError(f"path below a file: {e.path}")
        if parts[-1] in node:
            raise ValueError(f"duplicate path: {e.path}")
        node[parts[-1]] = (git_mode(e), blob_id(e.data))

    def build(node: dict) -> str:
        items = []
        for name, value in node.items():
            if isinstance(value, dict):
                items.append((name + "/", b"40000 " + name.encode() + b"\0" + bytes.fromhex(build(value))))
            else:
                mode, oid = value
                items.append((name, mode.encode() + b" " + name.encode() + b"\0" + bytes.fromhex(oid)))
        body = b"".join(raw for _, raw in sorted(items, key=lambda item: item[0].encode()))
        return hashlib.sha1(b"tree %d\0" % len(body) + body).hexdigest()

    return build(root)


def git_order(entries: list[Entry]) -> list[Entry]:
    """Git tree order, each directory directly before its contents."""

    def key(e: Entry) -> list[bytes]:
        parts = e.path.split("/")
        return [(p + ("/" if i < len(parts) - 1 or e.kind == "dir" else "")).encode() for i, p in enumerate(parts)]

    return sorted(entries, key=key)


def subtree(entries: list[Entry], prefix: str) -> list[Entry]:
    """Entries below ``prefix`` with the prefix removed."""
    head = prefix + "/"
    return [Entry(e.path[len(head):], e.kind, e.mode, e.data) for e in entries if e.path.startswith(head)]


def run_git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    proc = subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True, check=False)
    if proc.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} in {repo} failed: {proc.stderr.decode(errors='replace')[:400]}")
    return proc.stdout


def git_blobs(repo: Path, oids: list[str]) -> dict[str, bytes]:
    """Blob contents through one `git cat-file --batch` (a partial clone
    fetches missing blobs on demand)."""
    unique = sorted(set(oids))
    if not unique:
        return {}
    out = run_git(repo, "cat-file", "--batch", data=("\n".join(unique) + "\n").encode())
    blobs: dict[str, bytes] = {}
    pos = 0
    for oid in unique:
        nl = out.index(b"\n", pos)
        header = out[pos:nl].decode().split()
        if len(header) != 3 or header[0] != oid or header[1] != "blob":
            raise SystemExit(f"git cat-file: unexpected header {header} for {oid}")
        size = int(header[2])
        data = out[nl + 1 : nl + 1 + size]
        if blob_id(data) != oid:
            raise SystemExit(f"blob {oid} does not hash to its id")
        blobs[oid] = data
        pos = nl + 1 + size + 1
    return blobs


def git_tree(repo: Path, commit: str, path: str, expect_tree: str) -> list[Entry]:
    """Every entry of ``commit:path``, checked against ``expect_tree``."""
    got = run_git(repo, "rev-parse", f"{commit}^{{commit}}").decode().strip()
    if got != commit:
        raise SystemExit(f"{repo}: {commit} resolves to {got}")
    tree = run_git(repo, "rev-parse", f"{commit}:{path}").decode().strip()
    if tree != expect_tree:
        raise SystemExit(f"{repo}: {commit}:{path} is tree {tree}, expected {expect_tree}")
    listing = run_git(repo, "ls-tree", "-r", "-t", "-z", f"{commit}:{path}")
    rows = []
    for item in listing.split(b"\0"):
        if not item:
            continue
        meta, rel = item.split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        rows.append((mode, kind, oid, rel.decode()))
    blobs = git_blobs(repo, [oid for mode, kind, oid, _ in rows if kind == "blob"])
    entries = []
    for mode, kind, oid, rel in rows:
        if kind == "tree":
            entries.append(Entry(rel, "dir", 0o755))
        elif kind == "blob" and mode == "100644":
            entries.append(Entry(rel, "file", 0o644, blobs[oid]))
        elif kind == "blob" and mode == "100755":
            entries.append(Entry(rel, "file", 0o755, blobs[oid]))
        elif kind == "blob" and mode == "120000":
            entries.append(Entry(rel, "link", 0o777, blobs[oid]))
        else:
            raise SystemExit(f"{commit}:{path}/{rel}: unsupported git entry {mode} {kind}")
    if tree_id(entries) != expect_tree:
        raise SystemExit(f"{commit}:{path}: rebuilt tree id differs from git")
    return git_order(entries)


def commit_time(repo: Path, commit: str) -> int:
    return int(run_git(repo, "show", "-s", "--format=%ct", commit).decode().strip())


# -- tar ---------------------------------------------------------------------


def _octal(value: int, width: int) -> bytes:
    text = b"%0*o" % (width - 1, value)
    if len(text) != width - 1:
        raise ValueError(f"value {value} does not fit {width} bytes")
    return text + b"\0"


def _header(name: str, kind: str, mode: int, size: int, mtime: int, link: str) -> bytes:
    raw_name = name.encode("ascii")
    raw_link = link.encode("ascii")
    if len(raw_name) > 100 or len(raw_link) > 100:
        raise ValueError(f"name too long for plain ustar: {name}")
    typeflag = {"file": b"0", "link": b"2", "dir": b"5"}[kind]
    fields = [
        raw_name.ljust(100, b"\0"),
        _octal(mode, 8),
        _octal(0, 8),
        _octal(0, 8),
        _octal(size, 12),
        _octal(mtime, 12),
        b" " * 8,
        typeflag,
        raw_link.ljust(100, b"\0"),
        b"ustar\0",
        b"00",
        b"\0" * 32,
        b"\0" * 32,
        _octal(0, 8),
        _octal(0, 8),
        b"\0" * 155,
        b"\0" * 12,
    ]
    header = b"".join(fields)
    assert len(header) == 512
    checksum = b"%06o\0 " % sum(header)
    return header[:148] + checksum + header[156:]


def ustar(entries: list[Entry], mtime: int) -> bytes:
    """Deterministic ustar bytes of ``entries`` in the given order."""
    out = io.BytesIO()
    for e in entries:
        if e.kind == "dir":
            out.write(_header(e.path + "/", "dir", 0o755, 0, mtime, ""))
        elif e.kind == "link":
            out.write(_header(e.path, "link", 0o777, 0, mtime, e.data.decode("ascii")))
        else:
            out.write(_header(e.path, "file", e.mode, len(e.data), mtime, ""))
            out.write(e.data)
            out.write(b"\0" * (-len(e.data) % 512))
    out.write(b"\0" * 1024)
    out.write(b"\0" * (-out.tell() % TAR_RECORD))
    return out.getvalue()


def read_tar(data: bytes) -> list[Entry]:
    """Entries of a tar (read back with the standard library)."""
    entries = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        for member in tar:
            name = member.name.rstrip("/")
            if member.isdir():
                entries.append(Entry(name, "dir", member.mode))
            elif member.issym():
                entries.append(Entry(name, "link", member.mode, member.linkname.encode()))
            elif member.isreg():
                entries.append(Entry(name, "file", member.mode, tar.extractfile(member).read()))
            else:
                raise ValueError(f"unexpected member type in tar: {member.name}")
    return entries


def task_trees(entries: list[Entry]) -> dict[str, str]:
    """Tree id of every top level directory."""
    tops = sorted({e.path.split("/", 1)[0] for e in entries if "/" in e.path or e.kind == "dir"})
    return {top: tree_id(subtree(entries, top)) for top in tops if any(e.path.startswith(top + "/") for e in entries)}


# -- outputs -----------------------------------------------------------------


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dumps(obj) -> bytes:
    return (json.dumps(obj, indent=2) + "\n").encode()


def canonical_sha256(obj) -> str:
    return sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode())


def read_ids(path: Path) -> list[str]:
    ids = [line.strip() for line in path.read_text().splitlines() if line.strip()]
    if len(ids) != len(set(ids)):
        raise SystemExit(f"{path}: duplicate ids")
    return sorted(ids)


def nel_files(nel: Path) -> tuple[dict[str, tuple[str, bytes]], bytes, bytes]:
    """NEL's overlay files {relpath under task_overlays: (git mode, bytes)},
    its TB2.1 registry shard and its LICENSE, all read from git at the
    pinned commit."""
    got = run_git(nel, "rev-parse", f"{NEL_COMMIT}^{{commit}}").decode().strip()
    if got != NEL_COMMIT:
        raise SystemExit(f"{nel}: {NEL_COMMIT} resolves to {got}")
    listing = run_git(nel, "ls-tree", "-r", "-z", NEL_COMMIT, NEL_OVERLAY_ROOT + "/")
    rows = []
    for item in listing.split(b"\0"):
        if item:
            meta, rel = item.split(b"\t", 1)
            mode, kind, oid = meta.decode().split()
            rows.append((mode, kind, oid, rel.decode()))
    extra = run_git(nel, "ls-tree", "-z", NEL_COMMIT, NEL_TB_SHARD, "LICENSE")
    others = {}
    for item in extra.split(b"\0"):
        if item:
            meta, rel = item.split(b"\t", 1)
            others[rel.decode()] = meta.decode().split()[2]
    blobs = git_blobs(nel, [oid for *_, oid, _ in rows] + list(others.values()))
    overlays = {}
    for mode, kind, oid, rel in rows:
        sub = rel[len(NEL_OVERLAY_ROOT) + 1 :]
        if "/" not in sub:
            continue  # README.md at the overlay root is documentation, not an overlay
        if kind != "blob" or mode not in ("100644", "100755"):
            raise SystemExit(f"NEL overlay {rel}: unsupported entry {mode} {kind}")
        overlays[sub] = (mode, blobs[oid])
    return overlays, blobs[others[NEL_TB_SHARD]], blobs[others["LICENSE"]]


def build(sources: dict, existing_network_grade: bytes | None) -> dict[str, bytes]:
    """All outputs, {task root relative path: bytes}."""
    hd = Path(sources["harbor_datasets"])
    tb = Path(sources["terminal_bench_2_1"])
    nel = Path(sources["nel"])

    swe_entries = git_tree(hd, SWE_COMMIT, SWE_PATH, SWE_TREE)
    swe_time = commit_time(hd, SWE_COMMIT)
    tb_entries = git_tree(tb, TB_COMMIT, TB_PATH, TB_TREE)
    tb_time = commit_time(tb, TB_COMMIT)
    tb_license = run_git(tb, "show", f"{TB_COMMIT}:LICENSE")

    swe_trees = task_trees(swe_entries)
    if len(swe_trees) != SWE_COUNT or any(e.path.count("/") == 0 and e.kind != "dir" for e in swe_entries):
        raise SystemExit(f"{SWE_PATH}: expected exactly {SWE_COUNT} task dirs and no other files")
    tb_trees = task_trees(tb_entries)
    tb_top_files = sorted(e.path for e in tb_entries if "/" not in e.path and e.kind != "dir")
    if len(tb_trees) != TB_COUNT or tb_top_files != ["README.md", "dataset.toml"]:
        raise SystemExit(f"{TB_PATH}: expected {TB_COUNT} task dirs plus README.md and dataset.toml")
    for trees, entries in ((swe_trees, swe_entries), (tb_trees, tb_entries)):
        paths = {e.path for e in entries if e.kind == "file"}
        missing = [task for task in trees if f"{task}/instruction.md" not in paths]
        if missing:
            raise SystemExit(f"task dirs without instruction.md: {missing[:5]}")

    # Registry entry, upstream, unchanged.
    registry_bytes = Path(sources["harbor_registry"]).read_bytes()
    if sha256(registry_bytes) != HARBOR_REGISTRY_SHA256:
        raise SystemExit("harbor registry.json differs from the pinned file of harbor 00c19fe2")
    upstream = [d for d in json.loads(registry_bytes) if d["name"] == "swebench-verified" and d["version"] == "1.0"]
    if len(upstream) != 1:
        raise SystemExit("upstream registry: expected one swebench-verified@1.0 entry")
    entry = upstream[0]
    upstream_names = [t["name"] for t in entry["tasks"]]
    for t in entry["tasks"]:
        if (t["git_url"], t["git_commit_id"], t["path"]) != (SWE_REPO, SWE_COMMIT, f"{SWE_PATH}/{t['name']}"):
            raise SystemExit(f"upstream registry task differs from the pin: {t}")
    if sorted(upstream_names) != sorted(swe_trees):
        raise SystemExit("upstream registry tasks differ from the task dirs at 86723674")

    # Splits.
    mini = read_ids(Path(sources["mini_ids"]))
    if len(mini) != MINI_COUNT or not set(mini) <= set(swe_trees):
        raise SystemExit("mini ids: expected 50 ids of SWE-bench Verified")
    heldout = sorted(set(swe_trees) - set(mini))
    if sources.get("heldout_ids") and read_ids(Path(sources["heldout_ids"])) != heldout:
        raise SystemExit("held out ids differ from the complement of mini")
    full = sorted(swe_trees)
    tb_ids = sorted(tb_trees)

    overlays, nel_tb_shard, nel_license = nel_files(nel)
    tb_shard = json.loads(nel_tb_shard)
    if len(tb_shard) != 1 or sorted(t["name"] for t in tb_shard[0]["tasks"]) != tb_ids:
        raise SystemExit("NEL's TB2.1 shard does not list exactly the 89 task dirs at c5ee500c")
    if (tb_shard[0]["name"], tb_shard[0]["version"]) != DATASETS["tb21"][:2]:
        raise SystemExit("NEL's TB2.1 shard names another dataset")
    for t in tb_shard[0]["tasks"]:
        if (t["git_url"], t["git_commit_id"], t["path"]) != (TB_REPO, TB_COMMIT, f"{TB_PATH}/{t['name']}"):
            raise SystemExit(f"NEL's TB2.1 shard task differs from the pin: {t}")
    overlay_tasks: dict[str, dict[str, list[str]]] = {}  # source key -> task -> files
    for sub in overlays:
        key, task, _ = sub.split("/", 2)
        overlay_tasks.setdefault(key, {}).setdefault(task, []).append(sub)
    if set(overlay_tasks) != {overlay_key(*DATASETS["full"][:2])}:
        raise SystemExit(f"NEL overlays for unexpected datasets: {sorted(overlay_tasks)}")
    nel_overlays = overlay_tasks[overlay_key(*DATASETS["full"][:2])]

    out: dict[str, bytes] = {}
    out[SWE_TAR] = ustar(swe_entries, swe_time)
    out[TB_TAR] = ustar(tb_entries, tb_time)
    out[f"{HARBOR_DIR}/registry.json"] = dumps([entry])
    out[f"{HARBOR_DIR}/overrides/terminal_bench_2_1.json"] = nel_tb_shard
    out[f"{HARBOR_DIR}/LICENSE-nemo-evaluator"] = nel_license
    out[f"{HARBOR_DIR}/LICENSE-terminal-bench-2-1"] = tb_license
    by_name = {t["name"]: t for t in entry["tasks"]}
    descriptions = {
        "heldout": "SWE-bench Verified held out split of d153: the 450 tasks of swebench-verified@1.0 "
        "outside swe-bench-verified-mini; task entries copied unchanged from the upstream registry entry.",
        "mini": "SWE-bench Verified mini split of d153: the 50 tasks of swe-bench-verified-mini; "
        "task entries copied unchanged from the upstream registry entry.",
    }
    split_ids = {"full": full, "heldout": heldout, "mini": mini, "tb21": tb_ids}
    for key in ("heldout", "mini"):
        name, version, _ = DATASETS[key]
        ids = set(split_ids[key])
        shard = [
            {
                "name": name,
                "version": version,
                "description": descriptions[key],
                "tasks": [by_name[n] for n in upstream_names if n in ids],
            }
        ]
        out[f"{HARBOR_DIR}/overrides/{name.replace('-', '_')}.json"] = dumps(shard)
    placed: dict[str, list[str]] = {}
    for key in ("full", "heldout", "mini"):
        name, version, _ = DATASETS[key]
        target = overlay_key(name, version)
        for task, files in sorted(nel_overlays.items()):
            if task not in split_ids[key]:
                continue
            placed.setdefault(target, []).append(task)
            for sub in files:
                rel = sub.split("/", 1)[1]
                out[f"{HARBOR_DIR}/overlays/{target}/{rel}"] = overlays[sub][1]

    # mini.tar: the mini task dirs, NEL overlays applied file over file.
    mini_set = set(mini)
    mini_entries = [e for e in swe_entries if e.path.split("/", 1)[0] in mini_set]
    applied = []
    for task, files in sorted(nel_overlays.items()):
        if task not in mini:
            continue
        applied.append(task)
        present = {e.path: i for i, e in enumerate(mini_entries)}
        for sub in files:
            rel = sub.split("/", 1)[1]
            mode, data = overlays[sub]
            parts = rel.split("/")
            for depth in range(1, len(parts)):
                d = "/".join(parts[:depth])
                if d not in present:
                    mini_entries.append(Entry(d, "dir", 0o755))
                    present[d] = len(mini_entries) - 1
            new = Entry(rel, "file", 0o755 if mode == "100755" else 0o644, data)
            if rel in present:
                mini_entries[present[rel]] = new
            else:
                mini_entries.append(new)
                present[rel] = len(mini_entries) - 1
    mini_entries = git_order(mini_entries)
    out[MINI_TAR] = ustar(mini_entries, swe_time)

    out[DEV_JSONL] = dev_rows(mini, mini_entries)

    splits = {"format": 1, "datasets": {}}
    tars = {"full": SWE_TAR, "heldout": SWE_TAR, "mini": SWE_TAR, "tb21": TB_TAR}
    for key, (name, version, nel_name) in DATASETS.items():
        splits["datasets"][key] = {
            "nel_name": nel_name,
            "registry_name": name,
            "version": version,
            "cache_dir": nel_cache_dir(nel_name),
            "overlay_dir": overlay_key(name, version) if overlay_key(name, version) in placed else None,
            "tar": tars[key].removeprefix("tests/assets/"),
            "count": len(split_ids[key]),
            "ids": split_ids[key],
        }
    out[SPLITS] = dumps(splits)

    unknown = set(PUBLIC_VERIFY) - set(full)
    if unknown:
        raise SystemExit(f"public verify ids not in SWE-bench Verified: {sorted(unknown)}")
    if len(set(PUBLIC_VERIFY)) != len(PUBLIC_VERIFY) or not set(ADDED_PUBLIC_VERIFY) <= set(mini):
        raise SystemExit("the added public verify ids must be distinct mini ids")
    allowed = {
        "format": 1,
        "source": "the SWE-V instances whose official tests need the internet, approved by the task owner "
        "(decision 8's seven ids and three sphinx ids of mini added on 2026-10-05); only the task owner "
        "changes this set, and gate-freeze refuses any id outside it",
        "ids": sorted(PUBLIC_VERIFY),
    }
    out[NETWORK_ALLOWED] = dumps(allowed)
    initial = {
        "format": 1,
        "status": "default",
        "source": "default list (the approved set), in force until setup/prepare.py gate-freeze writes the "
        "gate frozen list (status frozen, a subset of network-grade-allowed.json)",
        "public_verify": sorted(PUBLIC_VERIFY),
    }
    if existing_network_grade is not None and json.loads(existing_network_grade).get("status") == "frozen":
        out[NETWORK_GRADE] = existing_network_grade
    else:
        out[NETWORK_GRADE] = dumps(initial)

    pins = {
        "format": 1,
        "swebench_verified": {
            "repository": SWE_REPO,
            "commit": SWE_COMMIT,
            "path": SWE_PATH,
            "tree": SWE_TREE,
            "commit_time": swe_time,
            "tasks": len(swe_trees),
            "tar": {"path": SWE_TAR, "sha256": sha256(out[SWE_TAR]), "size": len(out[SWE_TAR])},
            "task_trees": swe_trees,
        },
        "terminal_bench_2_1": {
            "repository": TB_REPO,
            "commit": TB_COMMIT,
            "path": TB_PATH,
            "tree": TB_TREE,
            "commit_time": tb_time,
            "tasks": len(tb_trees),
            "top_level_files": tb_top_files,
            "tar": {"path": TB_TAR, "sha256": sha256(out[TB_TAR]), "size": len(out[TB_TAR])},
            "task_trees": tb_trees,
        },
        "mini": {
            "source": MINI_SOURCE,
            "ids_sha256": sha256(("\n".join(mini) + "\n").encode()),
            "tar": {"path": MINI_TAR, "sha256": sha256(out[MINI_TAR]), "size": len(out[MINI_TAR])},
            "overlays_applied": applied,
            "task_trees": task_trees(mini_entries),
        },
        "registry": {
            "repository": HARBOR_REPO,
            "commit": HARBOR_REGISTRY_COMMIT,
            "file": "registry.json",
            "file_sha256": HARBOR_REGISTRY_SHA256,
            "entry": "swebench-verified@1.0",
            "entry_sha256": canonical_sha256(entry),
        },
        "nel": {
            "repository": NEL_REPO,
            "commit": NEL_COMMIT,
            "overlays": {
                f"{NEL_OVERLAY_ROOT}/{sub}": {"git_blob": blob_id(data), "sha256": sha256(data), "mode": mode}
                for sub, (mode, data) in sorted(overlays.items())
            },
            "overlays_placed": {k: sorted(v) for k, v in sorted(placed.items())},
            "registry_override": {
                NEL_TB_SHARD: {"git_blob": blob_id(nel_tb_shard), "sha256": sha256(nel_tb_shard)}
            },
            "license": {"git_blob": blob_id(nel_license), "sha256": sha256(nel_license)},
        },
        "outputs": {
            path: sha256(data)
            for path, data in sorted(out.items())
            if path not in (NETWORK_GRADE, SWE_TAR, TB_TAR, MINI_TAR, DEV_JSONL)
        },
    }
    out[PINS] = dumps(pins)
    return out


def dev_rows(mini: list[str], mini_entries: list[Entry]) -> bytes:
    """``environment/dev.jsonl``: one row per mini instance, read from its
    tests/config.json; a public verify id is Work gradeable only through
    its recorded web replay (WEB_REPLAY_GRADEABLE)."""
    if not set(WEB_REPLAY_GRADEABLE) <= set(PUBLIC_VERIFY) & set(mini):
        raise SystemExit("the web replay ids must be public verify ids of mini")
    configs = {e.path.split("/", 1)[0]: json.loads(e.data) for e in mini_entries if e.path.endswith("/tests/config.json")}
    rows = []
    for iid in mini:
        cfg = configs[iid]
        if cfg["instance_id"] != iid:
            raise SystemExit(f"{iid}: tests/config.json names {cfg['instance_id']}")
        public = iid in PUBLIC_VERIFY
        rows.append(
            {
                "instance_id": iid,
                "repo": cfg["repo"],
                "version": cfg["version"],
                "verify_network": "public" if public else "none",
                "work_gradeable": not public or iid in WEB_REPLAY_GRADEABLE,
            }
        )
    return b"".join(json.dumps(r).encode() + b"\n" for r in rows)


# -- verification without sources -------------------------------------------


def verify(root: Path = TASK_ROOT) -> list[str]:
    """Offline checks of the files on disk; returns a list of problems."""
    missing = [p for p in (PINS, SWE_TAR, TB_TAR, MINI_TAR, NETWORK_GRADE, NETWORK_ALLOWED) if not (root / p).is_file()]
    if missing:
        return [f"{p}: missing" for p in missing]
    problems: list[str] = []
    pins = json.loads((root / PINS).read_text())
    for key, tar_path, expect_tree in (
        ("swebench_verified", SWE_TAR, SWE_TREE),
        ("terminal_bench_2_1", TB_TAR, TB_TREE),
    ):
        data = (root / tar_path).read_bytes()
        if sha256(data) != pins[key]["tar"]["sha256"]:
            problems.append(f"{tar_path}: sha256 differs from pins.json")
        entries = read_tar(data)
        if tree_id(entries) != expect_tree:
            problems.append(f"{tar_path}: content is not git tree {expect_tree}")
        if task_trees(entries) != pins[key]["task_trees"]:
            problems.append(f"{tar_path}: task trees differ from pins.json")
    mini = (root / MINI_TAR).read_bytes()
    if sha256(mini) != pins["mini"]["tar"]["sha256"]:
        problems.append(f"{MINI_TAR}: sha256 differs from pins.json")
    swe_trees = pins["swebench_verified"]["task_trees"]
    for task, tid in task_trees(read_tar(mini)).items():
        if task not in pins["mini"]["overlays_applied"] and swe_trees.get(task) != tid:
            problems.append(f"{MINI_TAR}: {task} differs from git")
    try:
        mini_ids = json.loads((root / SPLITS).read_text())["datasets"]["mini"]["ids"]
        expected = dev_rows(mini_ids, read_tar(mini))
        if not (root / DEV_JSONL).is_file() or (root / DEV_JSONL).read_bytes() != expected:
            problems.append(f"{DEV_JSONL}: differs from its regeneration from the mini tar")
    except (OSError, ValueError, KeyError, SystemExit) as error:
        problems.append(f"{DEV_JSONL}: cannot be regenerated ({error})")
    for path, digest in pins["outputs"].items():
        if path in (PINS, DEV_JSONL):  # dev.jsonl is checked by regeneration above
            continue
        if not (root / path).is_file() or sha256((root / path).read_bytes()) != digest:
            problems.append(f"{path}: sha256 differs from pins.json")
    expected = set(pins["outputs"]) | {SWE_TAR, TB_TAR, PINS}
    for path in (root / HARBOR_DIR).rglob("*"):
        rel = path.relative_to(root).as_posix()
        if path.is_file() and rel not in expected:
            problems.append(f"{rel}: not a generated file")
    try:
        grade = json.loads((root / NETWORK_GRADE).read_text())
        allowed = set(json.loads((root / NETWORK_ALLOWED).read_text())["ids"])
        ids = grade["public_verify"]
        grade_ok = (
            grade.get("format") == 1
            and grade.get("status") in ("default", "frozen")
            and isinstance(ids, list)
            and all(isinstance(i, str) for i in ids)
            and set(ids) <= allowed
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        grade_ok = False
    if not grade_ok:
        problems.append(f"{NETWORK_GRADE}: format, status or ids outside network-grade-allowed.json")
    return problems


# -- main --------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--sources", type=Path, help="JSON file naming the source clones and files")
    parser.add_argument("--root", type=Path, default=TASK_ROOT, help="task root (default: this checkout)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="regenerate in memory and compare with the files")
    mode.add_argument("--verify", action="store_true", help="offline checks of the files on disk")
    parser.add_argument(
        "--reset-network-grade", action="store_true", help="rewrite network-grade.json even when it is frozen"
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()

    if args.verify:
        problems = verify(root)
        for p in problems:
            print("FAIL", p)
        print("verify:", "ok" if not problems else f"{len(problems)} problems")
        return 1 if problems else 0

    if args.sources is None:
        parser.error("--sources is required unless --verify")
    sources = json.loads(args.sources.read_text())
    grade_path = root / NETWORK_GRADE
    existing = None if args.reset_network_grade or not grade_path.is_file() else grade_path.read_bytes()
    outputs = build(sources, existing)

    stale = [
        p.relative_to(root).as_posix()
        for p in (root / HARBOR_DIR).rglob("*")
        if p.is_file() and p.relative_to(root).as_posix() not in outputs
    ] if (root / HARBOR_DIR).is_dir() else []

    if args.check:
        bad = [path for path, data in outputs.items() if not (root / path).is_file() or (root / path).read_bytes() != data]
        for path in bad + stale:
            print("DIFFERS" if path in bad else "STALE", path)
        print("check:", "ok" if not bad and not stale else f"{len(bad) + len(stale)} files differ")
        return 1 if bad or stale else 0

    for path in stale:
        (root / path).unlink()
    for path, data in outputs.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    for path in sorted(outputs):
        print(f"{len(outputs[path]):>10}  {sha256(outputs[path])[:16]}  {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
