#!/usr/bin/env python3
"""Build and prove the SWE-bench Verified runtime layers (WP4; DESIGN_v3 5.2,
5.3, interface I14).

What the reference installs at run time in each SWE-bench Verified sandbox
(the task image's uv 0.7.13 and ``/logs``, NeMo Evaluator's shim with the
latest uv and CPython 3.13, Harbor 0.3.0's OpenHands SDK 1.17.0 venv) is
pinned at the cutoff ``T`` in ``environment/locks/oh-runtime.lock`` and
described, with every resulting file, in ``environment/runtime/layers.json``.
``environment/tools/d153nel/layers.py`` applies the layers in a sandbox.

Subcommands, in the order a full build runs them (container steps run on
x86_64 Linux in Apptainer, never on a laptop):

``templates``
    Classify the 500 task Dockerfiles (after NeMo Evaluator's overlays):
    only the two known instruction sequences are accepted (offline).
``ref``
    The reference arm, online, in a fresh overlay of a SIF of one task image
    pinned by digest: the task Dockerfile's RUN steps as Docker runs them,
    then NeMo Evaluator 230c8411's own shim, version check, Harbor 0.3.0's
    own ``OpenHandsSDK.setup`` and NeMo Evaluator's own
    ``_patch_openhands_sdk`` through an exec server emulation (the
    reference ECS exec semantics: ``bash -c`` in the login environment,
    ``su`` for root). Every "latest" is pinned at ``T`` (the installer of
    uv 0.11.31; ``PIP_UPLOADED_PRIOR_TO=T``; ``UV_EXCLUDE_NEWER=T`` for the
    psf overlay). Records the executed commands, pip's report and log, and
    the filesystem walk before and after.
``lock``
    Write ``oh-runtime.lock`` from the reference records (files, URLs,
    sha256, sizes and upload times read from PyPI's JSON API; every upload
    time must be before ``T``).
``fetch``
    Download every artifact of the lock into a store, sha256 checked.
``build``
    Rebuild L_task and L_agent offline (``--net --network none``) from the
    lock: the same code path a SIF build stage runs (``inner-build``).
``layers-json``
    Write ``layers.json`` from the builds of the three base stacks (and
    the psf image) and the templates; the manifests list only entries that
    are identical across stacks.
``off``
    The replay arm, offline: the production setup script of ``layers.py``
    (``copy_in`` emulated), then the same reference code as ``ref``; the
    shim must print "no shim needed" and Harbor's install check must skip.
``compare``
    Filesystem delta equality of ``ref`` and ``off`` (outside the disclosed
    exclusions), tree equality of the builds across stacks, and online
    (reference arm) versus offline (build) venv equality.
``stage``
    The SIF build stage recipe (I14): an Apptainer definition whose
    ``%post`` runs ``inner-build --fetch`` from the lock in the stack image
    at the same absolute paths, built with ``apptainer build --fakeroot``;
    its ``l_agent.tar.gz`` must equal the pinned one byte for byte.

Everything that runs inside a container (``inner-*``) uses only the
standard library under the image's ``/opt/miniconda3/bin/python3.11 -B -I
-S``. Host side steps that drive NeMo Evaluator and Harbor run in a venv
with ``nemo-evaluator`` at ``230c8411`` and the Harbor 0.3.0 wheel.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import base64
import calendar
import datetime as _dt
import gzip
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
TASK_ROOT = HERE.parent
LOCK_PATH = TASK_ROOT / "environment" / "locks" / "oh-runtime.lock"
LAYERS_JSON = TASK_ROOT / "environment" / "runtime" / "layers.json"
LAYERS_PY = TASK_ROOT / "environment" / "tools" / "d153nel" / "layers.py"
SWE_TAR = TASK_ROOT / "tests" / "assets" / "harbor" / "swebench-verified@1.0.tar"
OVERLAYS = TASK_ROOT / "tests" / "assets" / "harbor" / "overlays" / "swebench-verified@1.0"
IMAGES_JSON = TASK_ROOT / "tests" / "assets" / "images.json"

CUTOFF = "2026-07-22T13:16:11Z"
CUTOFF_EPOCH = calendar.timegm(time.strptime(CUTOFF, "%Y-%m-%dT%H:%M:%SZ"))
NEL_COMMIT = "230c8411fff82fa581195b7d088d7fb67d3bc98c"
HARBOR_VERSION = "0.3.0"
OPENHANDS_VERSION = "1.17.0"
SERVED_MODEL = "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16"
STAGE_DIR = "/opt/d153/stage"
BUILD_DIR = "/opt/d153/build"
WALK_EXCLUDE = ("/proc", "/sys", "/dev", "/opt/d153", "/d153w", "/d153store", "/.singularity.d")
PIP_CACHE = "/root/.cache/pip"
WORKDIR = "/testbed/"
# The agent's first import as run_agent.py makes it (a script: the cwd is not
# on sys.path, hence -P). Both arms run it after the reference steps; the
# replay arm has already imported openhands.sdk once, in Harbor's install
# check, so the comparison is made before and after it.
AGENT_START_IMPORT = "/opt/openhands-sdk-venv/bin/python -P -c 'import openhands.sdk'"
PY311 = "/opt/miniconda3/bin/python3.11"
SHIM_MARKER_REPLAY = "Shimmed python3 -> Python 3.13"
SHIM_MARKER_NOOP = "System python3 is >=3.12, no shim needed"
RC_FILES = (".profile", ".bashrc", ".bash_profile", ".bash_login", ".zshrc", ".zshenv")
FAKEROOT_ENV = ("LD_PRELOAD", "LD_LIBRARY_PATH", "FAKEROOTKEY", "FAKED_MODE", "FAKEROOTDONTTRYCHOWN")
KEEP_ENV_VAR = "D153_LAYERS_KEEP_ENV"
# Container wrapper: umask 022 (the Docker and ECS default) and, for every
# `/usr/bin/env -i` command, fakeroot's variables kept, because the root of
# Apptainer's root-mapped user namespace cannot chown to other ids (the uv
# 0.7.13 installer's tar keeps the archive owner, as root in Docker or E2B).
WRAPPER = (
    'umask 022; if [ "$1" = /usr/bin/env ] && [ "$2" = -i ]; then shift 2; '
    'for n in ' + " ".join(FAKEROOT_ENV) + r'; do eval "isset=\${$n+x}"; '
    r'if [ -n "$isset" ]; then eval "v=\$$n"; set -- "$n=$v" "$@"; fi; done; '
    'set -- /usr/bin/env -i "' + KEEP_ENV_VAR + '=' + " ".join(FAKEROOT_ENV) + '" "$@"; fi; exec "$@"'
)


def drop_runtime_env(env: dict) -> dict:
    """A captured environment without the test container's own variables."""
    return {k: v for k, v in env.items() if k not in FAKEROOT_ENV and k != KEEP_ENV_VAR}


def _import_layers():
    for candidate in (HERE, LAYERS_PY.parent):
        if (candidate / "layers.py").is_file():
            if str(candidate) not in sys.path:
                sys.path.insert(0, str(candidate))
            import layers  # noqa: E402

            return layers
    raise SystemExit("layers.py not found beside this script or in environment/tools/d153nel")


def log(message: str) -> None:
    now = _dt.datetime.now(_dt.timezone.utc)
    kst = now.astimezone(_dt.timezone(_dt.timedelta(hours=9)))
    print(f"[wp4 {now:%Y-%m-%dT%H:%M:%SZ} ({kst:%H:%M:%S} KST)] {message}", file=sys.stderr, flush=True)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path, value) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, path)
    return path


def read_json(path):
    path = Path(path)
    if path.suffix == ".gz":
        return json.loads(gzip.decompress(path.read_bytes()))
    return json.loads(path.read_text())


# =============================================================================
# Templates (offline)
# =============================================================================


def task_env_dirs(tar_path: Path = SWE_TAR, overlays: Path = OVERLAYS, dest: Path | None = None) -> dict:
    """Extract every task's ``environment`` directory (with NeMo Evaluator's
    overlays applied file over file, as ``_apply_task_overlays`` does) into
    ``dest`` and return ``{task: env_dir}``."""
    dest = Path(dest or tempfile.mkdtemp(prefix="d153-envs-"))
    result = {}
    with tarfile.open(tar_path) as archive:
        for member in archive.getmembers():
            parts = member.name.split("/")
            if len(parts) >= 3 and parts[1] == "environment" and member.isfile():
                target = dest / parts[0] / "environment" / "/".join(parts[2:])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.extractfile(member).read())
                os.chmod(target, member.mode & 0o777)
                result[parts[0]] = dest / parts[0]
    if overlays.is_dir():
        for task_dir in sorted(overlays.iterdir()):
            for source in sorted(task_dir.rglob("*")):
                if source.is_file():
                    target = dest / task_dir.name / source.relative_to(task_dir)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
            result[task_dir.name] = dest / task_dir.name
    return result


def templates_report(tar_path: Path = SWE_TAR, overlays: Path = OVERLAYS,
                     images_json: Path = IMAGES_JSON) -> dict:
    layers = _import_layers()
    with tempfile.TemporaryDirectory(prefix="d153-envs-") as tmp:
        dirs = task_env_dirs(tar_path, overlays, Path(tmp))
        tasks = {}
        for task, task_dir in sorted(dirs.items()):
            env = task_dir / "environment"
            variant = layers.classify_dockerfile((env / "Dockerfile").read_text(), task)
            tasks[task] = {"variant": variant, "env_sha256": layers.env_dir_digest(env)}
        copies = {}
        for task, info in tasks.items():
            if info["variant"] == "psf":
                source = dirs[task] / "environment" / "pre-verify.sh"
                copies[task] = {"sha256": sha256_file(source), "mode": os.stat(source).st_mode & 0o777}
    images = json.loads(Path(images_json).read_text()) if Path(images_json).is_file() else {}
    swe = {k: v for k, v in images.items() if v.get("kind") == "swe"}
    envs = {json.dumps(v["env"]) for v in swe.values()}
    workdirs = {v["workdir"] for v in swe.values()}
    counts = {}
    for info in tasks.values():
        counts[info["variant"]] = counts.get(info["variant"], 0) + 1
    return {"tasks": tasks, "counts": counts, "psf_copy": copies,
            "image_env": json.loads(envs.pop()) if len(envs) == 1 else None,
            "image_envs_distinct": len(envs) + (1 if not envs else 0), "workdirs": sorted(workdirs),
            "images_missing": sorted(set(tasks) - set(swe))}


# =============================================================================
# Filesystem walks, deltas and the deterministic L_agent archive
# (stdlib only; these run inside the task image under python3.11 -B -I -S)
# =============================================================================


def _excluded(path: str, excludes) -> bool:
    for prefix in excludes:
        if path == prefix or path.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


def walk(root: str = "/", excludes=WALK_EXCLUDE) -> dict:
    """``{path: entry}`` for every entry under ``root``: type (``f d l`` or
    ``p s c b``), mode, uid, gid, size and sha256 of regular files, link
    target, link count; for ``.pyc`` files also the header fields and the
    sha256 of the body after the 16 byte header."""
    entries = {}
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            names = os.listdir(current)
        except OSError as error:
            entries[current] = {"type": "?", "error": str(error)}
            continue
        for name in names:
            path = os.path.join(current, name) if current != "/" else "/" + name
            if _excluded(path, excludes):
                continue
            try:
                st = os.lstat(path)
            except OSError as error:
                entries[path] = {"type": "?", "error": str(error)}
                continue
            entry = {"mode": stat.S_IMODE(st.st_mode), "uid": st.st_uid, "gid": st.st_gid,
                     "nlink": st.st_nlink, "mtime": int(st.st_mtime)}
            if stat.S_ISDIR(st.st_mode):
                entry["type"] = "d"
                stack.append(path)
            elif stat.S_ISLNK(st.st_mode):
                entry["type"] = "l"
                entry["link"] = os.readlink(path)
            elif stat.S_ISREG(st.st_mode):
                entry["type"] = "f"
                entry["size"] = st.st_size
                try:
                    digest = hashlib.sha256()
                    head = b""
                    body = hashlib.sha256()
                    with open(path, "rb") as stream:
                        first = True
                        for chunk in iter(lambda: stream.read(1 << 20), b""):
                            digest.update(chunk)
                            if path.endswith(".pyc"):
                                if first:
                                    head = chunk[:16]
                                    body.update(chunk[16:])
                                else:
                                    body.update(chunk)
                            first = False
                    entry["sha256"] = digest.hexdigest()
                    if path.endswith(".pyc") and len(head) == 16:
                        magic, flags, field1, field2 = head[:4], *struct.unpack("<III", head[4:16])
                        entry["pyc"] = {"magic": magic.hex(), "flags": flags, "f1": field1, "f2": field2,
                                        "body": body.hexdigest()}
                except OSError as error:
                    entry["error"] = str(error)
            else:
                entry["type"] = {stat.S_IFIFO: "p", stat.S_IFSOCK: "s", stat.S_IFCHR: "c",
                                 stat.S_IFBLK: "b"}.get(stat.S_IFMT(st.st_mode), "?")
            entries[path] = entry
    return entries


SIGNIFICANT = ("type", "mode", "uid", "gid", "size", "sha256", "link")
MANAGED_PY313 = "/root/.local/share/uv/python/cpython-3.13-linux-x86_64-gnu/bin/python3.13"

# Run by a Python of the bytecode's version: a canonical digest of each
# .pyc's code object (constants compared by value, frozensets in sorted
# order), so bytecode that differs only by hash randomization (the order in
# which a set constant was marshalled) compares equal.
PYC_CANON = r"""
import hashlib, json, marshal, sys, types
def canon(o):
    if isinstance(o, types.CodeType):
        return ('code', o.co_argcount, o.co_posonlyargcount, o.co_kwonlyargcount, o.co_stacksize, o.co_flags,
                o.co_code, tuple(canon(c) for c in o.co_consts), o.co_names, o.co_varnames, o.co_freevars,
                o.co_cellvars, o.co_filename, o.co_name, getattr(o, 'co_qualname', ''), o.co_firstlineno,
                getattr(o, 'co_linetable', b''), getattr(o, 'co_exceptiontable', b''))
    if isinstance(o, frozenset):
        return ('frozenset', tuple(sorted((canon(x) for x in o), key=repr)))
    if isinstance(o, tuple):
        return ('tuple', tuple(canon(x) for x in o))
    if isinstance(o, float):
        return ('float', o.hex())
    if isinstance(o, complex):
        return ('complex', o.real.hex(), o.imag.hex())
    return (type(o).__name__, o)
magic = __import__('importlib.util').util.MAGIC_NUMBER
out = {}
for path in json.load(sys.stdin):
    try:
        data = open(path, 'rb').read()
        if data[:4] != magic:
            continue
        out[path] = hashlib.sha256(repr(canon(marshal.loads(data[16:]))).encode()).hexdigest()
    except Exception as error:
        out[path] = 'error: %s' % error
json.dump(out, sys.stdout)
"""


def pyc_semantic_hashes(paths, python: str) -> dict:
    """``{path: digest}`` for the ``.pyc`` files whose magic matches
    ``python`` (run isolated, without writing bytecode)."""
    if not paths or not os.path.exists(python):
        return {}
    result = subprocess.run([python, "-B", "-I", "-S", "-c", PYC_CANON], input=json.dumps(sorted(paths)).encode(),
                            capture_output=True, env={"PATH": "/usr/bin:/bin"})
    if result.returncode != 0:
        raise SystemExit(f"pyc canonicalizer failed: {result.stderr[-1000:]!r}")
    return json.loads(result.stdout)


def add_pyc_semantics(entries: dict, python: str = MANAGED_PY313, only=None) -> int:
    """Attach ``pyc.sem`` to the walk entries of ``.pyc`` files."""
    paths = [p for p, e in entries.items() if e.get("pyc") and (only is None or p in only)]
    hashes = pyc_semantic_hashes(paths, python)
    for path, digest in hashes.items():
        entries[path]["pyc"]["sem"] = digest
    return len(hashes)


def same_entry(a: dict, b: dict, *, pyc_timestamps: bool = True) -> bool:
    """Equal in every significant field (mtimes and link counts ignored).
    With ``pyc_timestamps`` two timestamp based ``.pyc`` files whose body and
    other header fields are equal count as equal (their mtime field records
    when the source was written)."""
    if all(a.get(k) == b.get(k) for k in SIGNIFICANT):
        return True
    if pyc_timestamps and a.get("pyc") and b.get("pyc"):
        pa, pb = a["pyc"], b["pyc"]
        same_body = pa["body"] == pb["body"] or (pa.get("sem") and pa.get("sem") == pb.get("sem")
                                                 and not str(pa["sem"]).startswith("error"))
        if (pa["magic"], pa["flags"]) == (pb["magic"], pb["flags"]) and same_body and pa["flags"] == 0 \
                and pa["f2"] == pb["f2"] and all(a.get(k) == b.get(k) for k in ("type", "mode", "uid", "gid")):
            return True
    return False


def delta(before: dict, after: dict, excludes=()) -> dict:
    """Entries added, changed (significant fields) or removed between two walks."""
    added, changed, removed = {}, {}, []
    for path, entry in after.items():
        if _excluded(path, excludes):
            continue
        old = before.get(path)
        if old is None:
            added[path] = entry
        elif entry.get("type") == "d" and old.get("type") == "d":
            if any(entry.get(k) != old.get(k) for k in ("mode", "uid", "gid")):
                changed[path] = entry
        elif not same_entry(old, entry, pyc_timestamps=False):
            changed[path] = entry
    for path in before:
        if path not in after and not _excluded(path, excludes):
            removed.append(path)
    return {"added": added, "changed": changed, "removed": sorted(removed)}


def _pyc_source(path: str):
    """``…/__pycache__/name.cpython-313.pyc`` -> ``…/name.py``."""
    directory, name = os.path.split(path)
    if os.path.basename(directory) != "__pycache__" or not name.endswith(".pyc"):
        return None
    stem = name[:-4].split(".")[0]
    return os.path.join(os.path.dirname(directory), stem + ".py")


def pack(changes: dict, out_tar: str, out_gz: str, fixed_mtime: int = CUTOFF_EPOCH) -> dict:
    """Write the deterministic L_agent archive from a delta: entries sorted
    by path, owner 0:0, every mtime ``fixed_mtime``, ``gzip`` with mtime 0.
    The source mtime field of every timestamp based ``.pyc`` is set to
    ``fixed_mtime`` as well: for a source in the archive the bytecode stays
    valid as is; for a source outside it (the CPython standard library,
    which ``uv python install`` extracts with the extraction time as mtime)
    the field is relinked to the sandbox's own source at apply time
    (``relink`` in the result, ``layers.py``). Returns sizes and digests."""
    entries = dict(changes["added"])
    entries.update(changes["changed"])
    names = sorted(entries)
    in_archive = set(names)
    pyc_rewritten = 0
    hardlinked = []
    relink = []
    members = {}
    with tarfile.open(out_tar, "w", format=tarfile.PAX_FORMAT) as archive:
        for path in names:
            entry = entries[path]
            info = tarfile.TarInfo(path.lstrip("/"))
            info.mode = entry["mode"]
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = fixed_mtime
            kind = entry["type"]
            if kind == "d":
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
                members[path] = {"type": "d", "mode": entry["mode"]}
            elif kind == "l":
                info.type = tarfile.SYMTYPE
                info.linkname = entry["link"]
                archive.addfile(info)
                members[path] = {"type": "l", "mode": entry["mode"], "link": entry["link"]}
            elif kind == "f":
                data = Path(path).read_bytes()
                if sha256_bytes(data) != entry["sha256"]:
                    raise SystemExit(f"{path} changed while packing")
                if entry.get("nlink", 1) > 1:
                    hardlinked.append(path)
                source = _pyc_source(path)
                if entry.get("pyc") and entry["pyc"]["flags"] == 0:
                    data = data[:8] + struct.pack("<I", fixed_mtime & 0xFFFFFFFF) + data[12:]
                    pyc_rewritten += 1
                    if source is not None and source not in in_archive:
                        relink.append([path, source, struct.unpack("<I", data[12:16])[0]])
                info.type = tarfile.REGTYPE
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
                members[path] = {"type": "f", "mode": entry["mode"], "size": len(data), "sha256": sha256_bytes(data)}
            else:
                raise SystemExit(f"unsupported entry type {kind} at {path}")
    with open(out_tar, "rb") as src, open(out_gz, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as gz:
            shutil.copyfileobj(src, gz, 1 << 20)
    return {"entries": len(names), "tar_sha256": sha256_file(out_tar), "tar_bytes": os.path.getsize(out_tar),
            "gz_sha256": sha256_file(out_gz), "gz_bytes": os.path.getsize(out_gz),
            "pyc_mtime_rewritten": pyc_rewritten, "hardlinked": hardlinked, "relink": relink, "members": members}


def final_state(walk_after: dict, paths) -> dict:
    return {p: walk_after[p] for p in paths if p in walk_after}


# =============================================================================
# The exec server emulation used inside the container (build) and the
# command lines of the reference ECS exec path (host driven arms)
# =============================================================================


def ecs_shell_command(command: str, cwd=None, env=None, user=None) -> str:
    """``EcsFargateSandbox.exec`` (NEL 230c8411 ``sandbox/ecs_fargate.py:1384-1410``)."""
    shell_cmd = command
    if env:
        exports = " ".join(f"{k}={v}" for k, v in env.items())
        shell_cmd = f"export {exports} && {shell_cmd}"
    if cwd:
        shell_cmd = f"cd {cwd} && {shell_cmd}"
    if user is not None:
        if isinstance(user, int):
            shell_cmd = f'su -s /bin/bash "$(getent passwd {user} | cut -d: -f1)" -c {shlex.quote(shell_cmd)}'
        else:
            shell_cmd = f"su -s /bin/bash {shlex.quote(str(user))} -c {shlex.quote(shell_cmd)}"
    return shell_cmd


def which_bash(path_value: str) -> str:
    """``shutil.which("bash")`` with the exec server's PATH."""
    return shutil.which("bash", path=path_value) or "/bin/sh"


# =============================================================================
# inner-build: the L_task and L_agent build, identical in a host driven
# container and in a SIF build stage
# =============================================================================


def _lock_artifacts(lock: dict) -> list:
    items = []
    tools = lock["tools"]
    for key in ("uv_task", "uv_agent"):
        items += [tools[key]["installer"], tools[key]["archive"]]
    items.append(tools["cpython"])
    items.append(tools["pip"])
    items += lock["venv"]["packages"] + lock["venv"].get("build_requirements", [])
    items += lock["psf"]["packages"]
    seen, unique = set(), []
    for item in items:
        if item["name"] not in seen:
            seen.add(item["name"])
            unique.append(item)
    return unique


def fetch_artifacts(lock: dict, store: Path, *, names=None, prune: bool = False) -> dict:
    """Download (or reuse) every lock artifact into ``store`` by URL,
    checking size and sha256; with ``prune`` remove every other file, so a
    wheelhouse holds exactly the locked resolution."""
    store.mkdir(parents=True, exist_ok=True)
    report = {"fetched": 0, "present": 0, "bytes": 0, "pruned": 0}
    if prune:
        wanted = {item["name"] for item in _lock_artifacts(lock)}
        for path in sorted(store.rglob("*")):
            if path.is_file() and path.relative_to(store).as_posix() not in wanted:
                path.unlink()
                report["pruned"] += 1
    for item in _lock_artifacts(lock):
        if names is not None and item["name"] not in names:
            continue
        target = store / item["name"]
        if target.is_file() and target.stat().st_size == item["size"] and sha256_file(target) == item["sha256"]:
            report["present"] += 1
            report["bytes"] += item["size"]
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".part")
        for attempt in range(4):
            try:
                request = urllib.request.Request(item["url"], headers={"User-Agent": "d153-wp4"})
                with urllib.request.urlopen(request, timeout=120) as response, open(tmp, "wb") as out:
                    shutil.copyfileobj(response, out, 1 << 20)
                break
            except OSError as error:
                if attempt == 3:
                    raise SystemExit(f"download of {item['url']} failed: {error}")
                time.sleep(2 * (attempt + 1))
        if tmp.stat().st_size != item["size"] or sha256_file(tmp) != item["sha256"]:
            raise SystemExit(f"{item['name']}: size or sha256 differs from the lock")
        os.replace(tmp, target)
        report["fetched"] += 1
        report["bytes"] += item["size"]
    return report


def build_doc(lock: dict, *, l_agent: dict | None = None) -> dict:
    """The ``layers.json`` skeleton for a lock: image environment, recipes,
    artifacts (manifests and task map are added by ``layers-json``)."""
    layers = _import_layers()
    tools = lock["tools"]
    payload = layers.PAYLOAD_DIR

    def art(item):
        return {"name": item["name"], "sha256": item["sha256"], "size": item["size"], "url": item["url"]}

    uv_task_steps = []
    for command in lock["recipe"]["l_task_std"]:
        if command == lock["recipe"]["uv_task_run"]:
            replay = command.replace(layers.UV_TASK_INSTALL_URL, f"file://{payload}/{layers.UV_TASK_DIR}/install.sh")
            uv_task_steps.append({"op": "RUN", "command": command, "replay": replay,
                                  "env": {"INSTALLER_DOWNLOAD_URL": f"file://{payload}/{layers.UV_TASK_DIR}"}})
        else:
            uv_task_steps.append({"op": "RUN", "command": command, "replay": command})
    psf_steps = list(uv_task_steps)
    psf = lock["recipe"]["l_task_psf"]
    psf_steps.append({"op": "COPY", "source": psf["copy"]["source"]})
    psf_steps.append({"op": "RUN", "command": psf["run"], "replay": psf["run"], "serve": "psf",
                      "env": {"UV_INDEX_URL": f"http://127.0.0.1:{layers.INDEX_PORT}/simple"}})
    std_art = [art(tools["uv_task"]["installer"]), art(tools["uv_task"]["archive"])]
    agent_art = [art(tools["uv_agent"]["installer"]), art(tools["uv_agent"]["archive"]), art(tools["cpython"])]
    if l_agent is not None:
        agent_art.append(l_agent)
    doc = {
        "format": layers.FORMAT,
        "cutoff_T": lock["cutoff_T"],
        "image_env": lock["recipe"]["image_env"],
        "workdir": lock["recipe"]["workdir"],
        "stage_dir": layers.STAGE_DIR,
        "layers": [
            {"id": "l_task_std", "kind": "l_task", "variant": "std", "artifacts": std_art,
             "recipe": {"steps": uv_task_steps, "copy": []}},
            {"id": "l_task_psf", "kind": "l_task", "variant": "psf",
             "artifacts": std_art + [art(p) for p in lock["psf"]["packages"]],
             "recipe": {"steps": psf_steps, "copy": [psf["copy"]]}},
            {"id": "l_agent", "kind": "l_agent", "variant": "agent", "artifacts": agent_art,
             "recipe": {"shim_command": lock["recipe"]["shim_command"],
                        "shim_env": {"INSTALLER_DOWNLOAD_URL": f"file://{payload}/{layers.UV_AGENT_DIR}",
                                     "UV_PYTHON_INSTALL_MIRROR": f"file://{payload}/{layers.PYTHON_MIRROR_DIR}"},
                        "shim_marker": SHIM_MARKER_REPLAY,
                        "install": lock["recipe"]["install"], "delete": [], "pyc_relink": []}},
        ],
    }
    for layer in doc["layers"]:
        layer["sha256"] = layer_digest(layer)
    return doc


def layer_digest(layer: dict) -> str:
    """Identity of a layer: its recipe and its artifacts' digests."""
    body = {"id": layer["id"], "recipe": layer["recipe"],
            "artifacts": sorted((a["name"], a["sha256"]) for a in layer["artifacts"])}
    return sha256_bytes(json.dumps(body, sort_keys=True).encode())


def _run_setup(layers, doc: dict, refs, store: Path, out: Path, label: str, mode: str = "build") -> dict:
    """Stage and run the setup script exactly as a sandbox would, inside
    this container (``copy_in`` emulated by extracting the stage archive)."""
    stage = layers.build_stage(doc, refs, store, mode=mode, cache_dir=out / "stage-cache")
    Path(STAGE_DIR).mkdir(parents=True, exist_ok=True)
    with tarfile.open(stage.path) as archive:
        for member in archive.getmembers():
            archive.extract(member, STAGE_DIR, set_attrs=True) if sys.version_info < (3, 12) else \
                archive.extract(member, STAGE_DIR, set_attrs=True, filter="fully_trusted")
    started = time.monotonic()
    keep = [f"{k}={os.environ[k]}" for k in FAKEROOT_ENV if k in os.environ]
    if keep:
        keep.append(f"{KEEP_ENV_VAR}={' '.join(FAKEROOT_ENV)}")
    result = subprocess.run(["/usr/bin/env", "-i", "PATH=/usr/sbin:/usr/bin:/sbin:/bin", *keep,
                             *layers.setup_argv({})], capture_output=True, cwd="/")
    seconds = time.monotonic() - started
    (out / f"setup-{label}.out").write_bytes(result.stdout + b"\n--stderr--\n" + result.stderr)
    ok, login, steps, failures = layers.parse_setup_output(result.stdout)
    if result.returncode != 0 or not ok:
        raise SystemExit(f"setup {label} failed rc={result.returncode}: {failures[-10:]} {result.stderr[-2000:]!r}")
    return {"login_env": drop_runtime_env(login), "steps": steps, "seconds": round(seconds, 3), "stage_bytes": stage.size,
            "setup_sha256": sha256_bytes(stage.setup.encode())}


def inner_build(args) -> int:
    """The whole L_task plus L_agent build in this container: walk the
    pristine image, apply ``l_task_<variant>`` (setup script, build mode),
    walk, replay the shim (build mode), walk, run Harbor's recorded install
    commands offline from the wheelhouse with ``PYTHONHASHSEED=0``, walk,
    pack the install delta deterministically."""
    layers = _import_layers()
    lock = json.loads(Path(args.lock).read_text())
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    store = Path(args.store)
    timings = {}
    t0 = time.monotonic()
    if args.fetch:
        timings["fetch"] = fetch_artifacts(lock, store)
    else:
        for item in _lock_artifacts(lock):
            path = store / item["name"]
            if not path.is_file() or sha256_file(path) != item["sha256"]:
                raise SystemExit(f"store artifact {item['name']} missing or wrong")
    timings["artifacts_s"] = round(time.monotonic() - t0, 1)
    os.umask(0o022)
    excludes = WALK_EXCLUDE + tuple(str(Path(p).resolve()) for p in (store, out, HERE) if p) + (BUILD_DIR,) \
        + tuple(args.exclude or ())
    doc = build_doc(lock)
    variant = args.variant
    task = args.task or ("psf__requests-1724" if variant == "psf" else "django__django-12050")
    copy_sources = ()
    if variant == "psf":
        item = lock["recipe"]["l_task_psf"]["copy"]
        source = out / "psf-copy" / item["source"]
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(base64.b64decode(item["content_b64"]))
        copy_sources = ((item["source"], str(source), item["sha256"]),)
    refs_task = [layers.LayerRef(id=f"l_task_{variant}", kind="l_task", variant=variant,
                                 sha256=layers.layer_by_id(doc, f"l_task_{variant}")["sha256"], task=task,
                                 phase="agent", copy_sources=copy_sources)]
    refs_agent = [layers.LayerRef(id="l_agent", kind="l_agent", variant="agent",
                                  sha256=layers.layer_by_id(doc, "l_agent")["sha256"], task=task, phase="agent")]
    t = time.monotonic()
    m0 = walk("/", excludes)
    timings["walk_m0_s"] = round(time.monotonic() - t, 1)
    setup_task = _run_setup(layers, doc, refs_task, store, out, "l_task")
    t = time.monotonic()
    s_task = walk("/", excludes)
    timings["walk_task_s"] = round(time.monotonic() - t, 1)
    setup_agent = _run_setup(layers, doc, refs_agent, store, out, "l_agent")
    s1 = walk("/", excludes)
    login = setup_agent["login_env"] or setup_task["login_env"]
    # Harbor's install commands, as recorded from the reference arm, through
    # the exec server emulation: bash -c, login environment, cwd WORKDIR.
    env = dict(login)
    env.update({k: os.environ[k] for k in FAKEROOT_ENV if k in os.environ})
    env.update({"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(store / "wheels"), "PYTHONHASHSEED": "0"})
    env.pop("SOURCE_DATE_EPOCH", None)
    install = []
    bash = which_bash(login.get("PATH", ""))
    for step in lock["recipe"]["install"]:
        t = time.monotonic()
        result = subprocess.run(step["shell_cmd"], shell=True, executable=bash, env=env, cwd=lock["recipe"]["workdir"],
                                capture_output=True, timeout=3600)
        install.append({"rc": result.returncode, "seconds": round(time.monotonic() - t, 1),
                        "stdout_tail": result.stdout[-1500:].decode("utf-8", "replace"),
                        "stderr_tail": result.stderr[-1500:].decode("utf-8", "replace")})
        if result.returncode != step.get("rc", 0):
            write_json(out / "build.json", {"failed": install})
            raise SystemExit(f"install step failed rc={result.returncode}: {result.stderr[-2000:]!r}")
    t = time.monotonic()
    s2 = walk("/", excludes)
    timings["walk_s2_s"] = round(time.monotonic() - t, 1)
    add_pyc_semantics(s2, MANAGED_PY313)
    install_delta = delta(s1, s2, excludes=(PIP_CACHE,))
    packed = pack(install_delta, str(out / "l_agent.tar"), str(out / "l_agent.tar.gz"))
    task_delta = delta(m0, s_task)
    agent_delta = delta(s_task, s2, excludes=(PIP_CACHE,))
    summary = {
        "variant": variant, "task": task, "python": sys.version.split()[0], "timings": timings,
        "setup_task": setup_task, "setup_agent": setup_agent, "install": install, "packed": packed,
        "install_removed": install_delta["removed"],
        "task_delta": task_delta, "agent_delta": agent_delta,
        "install_paths": sorted(list(install_delta["added"]) + list(install_delta["changed"])),
        "login_env": login, "total_s": round(time.monotonic() - t0, 1),
    }
    write_json(out / "build.json", summary)
    log(f"inner-build {variant}: packed {packed['entries']} entries, gz {packed['gz_bytes']} B "
        f"sha {packed['gz_sha256'][:16]}")
    return 0


def inner_walk(args) -> int:
    excludes = WALK_EXCLUDE + tuple(args.exclude or ())
    started = time.monotonic()
    result = walk(args.root, excludes)
    if args.pyc_python:
        add_pyc_semantics(result, args.pyc_python)
    data = json.dumps(result, sort_keys=True).encode()
    Path(args.out).write_bytes(gzip.compress(data, mtime=0))
    log(f"inner-walk: {len(result)} entries in {time.monotonic() - started:.1f}s")
    return 0


# =============================================================================
# Host side: Apptainer containers, the exec server emulation, the arms
# =============================================================================


class Container:
    """One writable view of a SIF: a persistent overlay directory and a
    workdir for ``/tmp`` and ``/var/tmp``, run with ``--fakeroot`` so the
    processes are root as in the reference, ``--containall --cleanenv
    --no-home``, and network ``none`` unless ``online``."""

    def __init__(self, sif: Path, root: Path, *, binds=()):
        self.sif = Path(sif)
        self.root = Path(root)
        self.overlay = self.root / "overlay"
        self.workdir = self.root / "workdir"
        self.overlay.mkdir(parents=True, exist_ok=True)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.binds = list(binds)
        self.calls = 0

    def argv(self, command, *, online: bool = False, pwd: str = WORKDIR) -> list:
        argv = ["apptainer", "exec", "--containall", "--cleanenv", "--no-home", "--fakeroot"]
        if not online:
            argv += ["--net", "--network", "none"]
        argv += ["--overlay", str(self.overlay), "--workdir", str(self.workdir), "--pwd", pwd]
        for bind in self.binds:
            argv += ["--bind", bind]
        return argv + [str(self.sif), "/bin/sh", "-c", WRAPPER, "d153", *command]

    def run(self, command, *, online=False, input=None, timeout=None, pwd=WORKDIR):
        self.calls += 1
        return subprocess.run(self.argv(command, online=online, pwd=pwd), input=input, capture_output=True,
                              timeout=timeout)


def apptainer_env_setup(work: Path) -> None:
    cache, tmp = work / "cache" / "apptainer", work / "tmp" / "apptainer"
    cache.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("APPTAINER_CACHEDIR", str(cache))
    os.environ.setdefault("APPTAINER_TMPDIR", str(tmp))


class EmulatedSandbox:
    """NeMo Evaluator's ``Sandbox`` surface over a ``Container``, with the
    reference ECS exec server semantics: the command string of
    ``EcsFargateSandbox.exec``, run as ``bash -c`` (``shutil.which("bash")``)
    with exactly the login environment, cwd the image WORKDIR, separate
    streams, ``rc 124`` on timeout; uploads written as the exec server's
    ``/upload`` writes them (missing parents, mode 0644 under umask 022)."""

    def __init__(self, container: Container, login_env: dict, *, online: bool, extra_env=None, log_path=None):
        self.container = container
        self.login_env = dict(login_env)
        self.extra_env = dict(extra_env or {})
        self.online = online
        self.log_path = log_path
        self.records = []
        self.is_running = True
        self.bash = "/usr/bin/bash"

    async def exec(self, command, timeout_sec=180, *, cwd=None, env=None, user=None):
        from nemo_evaluator.sandbox.base import ExecResult

        shell_cmd = ecs_shell_command(command, cwd, env, user)
        process_env = {**self.login_env, **self.extra_env}
        argv = ["/usr/bin/env", "-i", *[f"{k}={v}" for k, v in process_env.items()], self.bash, "-c", shell_cmd]
        started = time.monotonic()
        try:
            result = await asyncio.to_thread(self.container.run, argv, online=self.online,
                                             timeout=max(float(timeout_sec), 1.0) + 120)
            out = ExecResult(result.stdout.decode("utf-8", "replace"), result.stderr.decode("utf-8", "replace"),
                             result.returncode)
        except subprocess.TimeoutExpired:
            out = ExecResult("", f"timed out after {int(timeout_sec)}s", 124)
        self.records.append({"command": command, "shell_cmd": shell_cmd, "user": user, "cwd": cwd,
                             "env": env, "timeout_sec": timeout_sec, "rc": out.return_code,
                             "seconds": round(time.monotonic() - started, 2),
                             "stdout_tail": out.stdout[-2000:], "stderr_tail": out.stderr[-2000:]})
        if self.log_path:
            write_json(self.log_path, self.records)
        return out

    async def upload(self, local_path, remote_path):
        data = Path(local_path).read_bytes()
        script = 'mkdir -p "$(dirname "$1")" && cat > "$1"'
        result = await asyncio.to_thread(self.container.run, ["/bin/sh", "-c", script, "up", str(remote_path)],
                                         online=self.online, input=data, timeout=120)
        self.records.append({"upload": str(remote_path), "bytes": len(data), "rc": result.returncode})
        if result.returncode != 0:
            raise RuntimeError(f"upload {remote_path} failed: {result.stderr[-500:]!r}")

    async def download(self, remote_path, local_path):  # pragma: no cover (unused here)
        raise NotImplementedError


def nel_constants() -> dict:
    """The literal commands of ``HarborSolver.solve`` (NEL 230c8411) that the
    arms run: the log dir command, the shim and the version check, read
    from the installed source with ``ast`` so no character is retyped."""
    import nemo_evaluator.solvers.harbor as harbor_mod

    source_path = Path(harbor_mod.__file__)
    source = source_path.read_text()
    tree = ast.parse(source)
    solve = None
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "HarborSolver":
            for item in node.body:
                if isinstance(item, ast.AsyncFunctionDef) and item.name == "solve":
                    solve = item
    if solve is None:
        raise SystemExit("HarborSolver.solve not found")
    constants = []
    for node in ast.walk(solve):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "exec" \
                and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            constants.append(node.args[0].value)
    picks = {
        "logs": [c for c in constants if c.startswith("mkdir -p /logs/agent")],
        "shim": [c for c in constants if "no shim needed" in c and "uv python install 3.13" in c],
        "version": [c for c in constants if c.startswith("python3 --version")],
    }
    for key, values in picks.items():
        if len(values) != 1:
            raise SystemExit(f"NEL constant {key}: found {len(values)}")
    import harbor.agents.installed.openhands_sdk as oh_mod

    return {
        "logs": picks["logs"][0], "shim": picks["shim"][0], "version": picks["version"][0],
        "harbor_py": str(source_path), "harbor_py_sha256": sha256_file(source_path),
        "openhands_sdk_py_sha256": sha256_file(oh_mod.__file__),
        "runner_sha256": sha256_file(Path(oh_mod.__file__).with_name("openhands_sdk_runner.py")),
    }


# The SWE-V solver block of the reference recipe over the playbook (Gym
# 7a19900a swebench-verified.yaml:82-91; NEL playbooks/swebench_verified.yaml).
RECIPE_SOLVER = {
    "type": "harbor", "service": "nemotron", "agent": "openhands-sdk", "timeout_strategy": "max",
    "run_timeout": 10800, "cmd_timeout": 1800,
    "agent_kwargs": {"max_iterations": 200, "version": OPENHANDS_VERSION, "llm_kwargs": {"timeout": 3600}},
}


def recipe_solver():
    """``HarborSolver`` built as NeMo Evaluator's orchestrator builds it
    (``orchestration/orchestrator.py:281-313``) from the validated solver
    config, so every value has the type the reference code saw (for example
    ``cmd_timeout`` 1800.0, which the runtime patch writes into a file)."""
    from nemo_evaluator.config.solvers import HarborSolverConfig
    from nemo_evaluator.solvers.harbor import HarborSolver

    cfg = HarborSolverConfig.model_validate(RECIPE_SOLVER)
    return HarborSolver(
        harbor_agent=cfg.agent, harbor_agent_kwargs=cfg.agent_kwargs, model_url="http://127.0.0.1:4000/v1",
        model_id=SERVED_MODEL, timeout=10800.0, run_timeout=getattr(cfg, "run_timeout", None),
        api_key=None, container_env=getattr(cfg, "container_env", {}), max_input_tokens=262144,
        max_output_tokens=262144, tokenizer=None, cmd_timeout=getattr(cfg, "cmd_timeout", None),
        timeout_strategy=getattr(cfg, "timeout_strategy", "override"),
        max_agent_timeout=getattr(cfg, "max_agent_timeout", None), skill=getattr(cfg, "skill", None),
        skill_dir=getattr(cfg, "skill_dir", None),
    )


async def nel_steps(sandbox: EmulatedSandbox, logs_dir: Path, *, shim_command: str) -> dict:
    """``HarborSolver.solve`` from the log dir command to the runtime patches
    (``solvers/harbor.py:2328-2381``): log dirs, shim, version check,
    Harbor ``OpenHandsSDK.setup`` (install check, install unless present,
    runner upload), NeMo Evaluator ``_patch_openhands_sdk``."""
    from nemo_evaluator.solvers.harbor import _patch_openhands_sdk
    from nemo_evaluator.solvers.harbor_adapter import SandboxEnvironmentAdapter

    constants = nel_constants()
    solver = recipe_solver()
    session = "0123456789abcdef"
    url = f"http://127.0.0.1:4000/s/{session}"
    logs_dir.mkdir(parents=True, exist_ok=True)
    agent = solver._create_agent(logs_dir / "agent", model_url=url)
    adapter = SandboxEnvironmentAdapter(sandbox, session_id="d153-wp4", logs_dir=logs_dir / "trial",
                                        default_timeout=11000.0, persistent_env=solver._container_env,
                                        override_env={"LLM_BASE_URL": url})
    result = {}
    r = await sandbox.exec(constants["logs"], timeout_sec=10)
    result["logs_rc"] = r.return_code
    shim = await sandbox.exec(shim_command, timeout_sec=300)
    result["shim"] = {"rc": shim.return_code, "stdout": shim.stdout[-3000:], "stderr": shim.stderr[-3000:]}
    version = await sandbox.exec(constants["version"], timeout_sec=10)
    result["python3"] = version.stdout.strip()
    before = len(sandbox.records)
    await agent.setup(adapter)
    setup_records = sandbox.records[before:]
    result["setup_commands"] = [r.get("shell_cmd") or r.get("upload") for r in setup_records]
    result["install_check_rc"] = setup_records[1]["rc"] if len(setup_records) > 1 else None
    before = len(sandbox.records)
    await _patch_openhands_sdk(sandbox, cmd_timeout=solver._cmd_timeout)
    result["patches"] = [{"rc": r["rc"], "stdout": r["stdout_tail"].strip()[-400:]} for r in sandbox.records[before:]]
    result["constants"] = {k: v for k, v in constants.items() if k.endswith("sha256")}
    result["container_env_keys"] = sorted(solver._container_env)
    result["cmd_timeout"] = solver._cmd_timeout
    return result


# NeMo Evaluator's own success conditions of the 8 patch execs, in the order
# ``_patch_openhands_sdk`` runs them (``solvers/harbor.py:303-1071``): runner
# (stuck detection and visualizer), LLM timeout, retry error capture, tool
# concurrency, agent FINISHED and nudge, reasoning and metrics, command
# timeout ceiling, SIGTERM trajectory flush.
PATCH_RULES = (
    ("stuck_detection disabled, visualizer disabled", None),
    ("llm_timeout:", "pattern not found"),
    ("retry_error_capture=", "pattern not found"),
    ("tool_concurrency_limit:", "pattern not found"),
    ("agent.py FINISHED=", "False"),
    (None, "False"),
    ("cmd_timeout_1800.0s=True", "False"),
    ("budget_flush=True", None),
)


def patch_verdict(patches: list) -> dict:
    """T1 anchors: the 8 patch execs exit 0 and meet NeMo Evaluator's own
    success conditions (no warning would be logged)."""
    bad = []
    for index, patch in enumerate(patches):
        need, refuse = PATCH_RULES[index] if index < len(PATCH_RULES) else (None, None)
        out = patch["stdout"]
        if patch["rc"] != 0 or (need and need not in out) or (refuse and refuse in out):
            bad.append({"index": index, **patch})
    return {"count": len(patches), "ok": len(patches) == len(PATCH_RULES) and not bad, "bad": bad}


def capture_login_env(container: Container, image_env: dict, *, online: bool) -> dict:
    layers = _import_layers()
    env = dict(image_env)
    env.setdefault("HOME", "/root")
    argv = ["/usr/bin/env", "-i", *[f"{k}={v}" for k, v in env.items()], "/bin/sh", "-lc", "env -0"]
    result = container.run(argv, online=online)
    if result.returncode != 0:
        raise SystemExit(f"login env capture failed: {result.stderr[-500:]!r}")
    return drop_runtime_env(layers.parse_environ(result.stdout))


def container_walk(container: Container, bundle_bind: str, out_name: str) -> dict:
    """Walk the container's merged view (network none, as every walk)."""
    result = container.run([PY311, "-B", "-I", "-S", "/d153w/bundle/build_runtime_tree.py", "inner-walk",
                            "--out", f"/d153w/out/{out_name}"], online=False, pwd="/")
    if result.returncode != 0:
        raise SystemExit(f"walk failed: {result.stderr[-1500:]!r}")
    return read_json(Path(bundle_bind) / "out" / out_name)


def docker_run_steps(container: Container, image_env: dict, commands, *, online: bool, extra_env=None) -> list:
    """Docker RUN semantics: ``/bin/sh -c <argument>``, image ENV plus HOME,
    the WORKDIR, as root."""
    env = dict(image_env)
    env.setdefault("HOME", "/root")
    env.update(extra_env or {})
    results = []
    for command in commands:
        argv = ["/usr/bin/env", "-i", *[f"{k}={v}" for k, v in env.items()], "/bin/sh", "-c", command]
        result = container.run(argv, online=online)
        results.append({"command": command, "rc": result.returncode,
                        "stdout_tail": result.stdout[-1500:].decode("utf-8", "replace"),
                        "stderr_tail": result.stderr[-1500:].decode("utf-8", "replace")})
        if result.returncode != 0:
            raise SystemExit(f"RUN {command!r} failed: {result.stderr[-1500:]!r}")
    return results


def _bundle(work: Path, lock_path: Path | None = None) -> Path:
    """The files the containers see under ``/d153w``: this script,
    ``layers.py`` and the lock."""
    bundle = work / "bundle"
    bundle.mkdir(parents=True, exist_ok=True)
    shutil.copy2(__file__, bundle / "build_runtime_tree.py")
    layers = _import_layers()
    shutil.copy2(layers.__file__, bundle / "layers.py")
    if lock_path and Path(lock_path).is_file():
        shutil.copy2(lock_path, bundle / "oh-runtime.lock")
    (work / "out").mkdir(parents=True, exist_ok=True)
    return bundle


def arm_ref(args) -> int:
    """Reference arm (online)."""
    work = Path(args.work)
    apptainer_env_setup(Path(args.apptainer_work or work))
    _bundle(work)
    image = json.loads(Path(args.images).read_text())[args.task]
    image_env = dict(item.split("=", 1) for item in image["env"])
    run_root = Path(args.scratch) / f"ref-{args.task}"
    shutil.rmtree(run_root, ignore_errors=True)
    container = Container(Path(args.sif), run_root, binds=[f"{work}:/d153w"])
    record = {"task": args.task, "image": image["ref"], "sif": str(args.sif), "cutoff_T": CUTOFF}
    t = time.monotonic()
    container_walk(container, str(work), f"ref-{args.task}-m0.json.gz")
    record["walk_m0_s"] = round(time.monotonic() - t, 1)
    # L_task: the Dockerfile's RUN steps, online.
    std_runs = ["curl -LsSf https://astral.sh/uv/0.7.13/install.sh | sh", "mkdir -p /logs"]
    record["l_task"] = docker_run_steps(container, image_env, std_runs, online=True)
    if args.psf:
        layers = _import_layers()
        copy_src = Path(args.psf_copy)
        data = copy_src.read_bytes()
        result = container.run(["/bin/sh", "-c", 'mkdir -p /opt/local-httpbin && cat > "$1" && chmod "$2" "$1"',
                                "cp", "/opt/local-httpbin/pre-verify.sh", format(os.stat(copy_src).st_mode & 0o777, "o")],
                               input=data, online=True)
        if result.returncode != 0:
            raise SystemExit(f"COPY failed: {result.stderr!r}")
        record["l_task_psf"] = docker_run_steps(container, image_env, [layers.PSF_RUN], online=True,
                                                extra_env={"UV_EXCLUDE_NEWER": CUTOFF})
        record["psf_copy"] = {"source": "pre-verify.sh", "sha256": sha256_bytes(data),
                              "mode": os.stat(copy_src).st_mode & 0o777,
                              "content_b64": base64.b64encode(data).decode()}
        record["psf_dists"] = psf_installed(container)
    container_walk(container, str(work), f"ref-{args.task}-ltask.json.gz")
    login = capture_login_env(container, image_env, online=True)
    record["login_env"] = login
    constants = nel_constants()
    shim = constants["shim"].replace("https://astral.sh/uv/install.sh", "https://astral.sh/uv/0.11.31/install.sh")
    record["shim_pinned"] = shim
    extra = {"PIP_UPLOADED_PRIOR_TO": CUTOFF, "PIP_REPORT": f"/d153w/out/ref-{args.task}-pip-report.json",
             "PIP_LOG": f"/d153w/out/ref-{args.task}-pip.log"}
    for name in ("pip-report.json", "pip.log"):
        (work / "out" / f"ref-{args.task}-{name}").unlink(missing_ok=True)
    sandbox = EmulatedSandbox(container, login, online=True, extra_env=extra,
                              log_path=work / "out" / f"ref-{args.task}-execs.json")
    t = time.monotonic()
    steps = asyncio.run(nel_steps(sandbox, run_root / "logs", shim_command=shim))
    record["nel_seconds"] = round(time.monotonic() - t, 1)
    record["nel"] = steps
    record["execs"] = sandbox.records
    record["patch_verdict"] = patch_verdict(steps["patches"])
    container_walk(container, str(work), f"ref-{args.task}-final.json.gz")
    start = asyncio.run(sandbox.exec(AGENT_START_IMPORT, timeout_sec=300))
    record["agent_start_import"] = {"rc": start.return_code, "stderr": start.stderr[-1000:]}
    container_walk(container, str(work), f"ref-{args.task}-start.json.gz")
    record["container_calls"] = container.calls
    write_json(work / "out" / f"ref-{args.task}.json", record)
    log(f"ref {args.task}: shim rc {steps['shim']['rc']}, install check rc {steps['install_check_rc']}, "
        f"patches {record['patch_verdict']}")
    if not args.keep:
        shutil.rmtree(run_root, ignore_errors=True)
    return 0


def psf_installed(container: Container) -> list:
    """Name, version and wheel tags of every distribution uv installed into
    the httpbin venv (from each ``.dist-info``), for the lock."""
    script = (
        "import glob,json,os\n"
        "out=[]\n"
        "for d in sorted(glob.glob('/opt/local-httpbin/venv/lib/python3*/site-packages/*.dist-info')):\n"
        "    meta=open(os.path.join(d,'METADATA'),encoding='utf-8',errors='replace').read().split('\\n\\n')[0]\n"
        "    kv={}\n"
        "    for line in meta.splitlines():\n"
        "        k,_,v=line.partition(': ')\n"
        "        kv.setdefault(k,v)\n"
        "    tags=[l.split(': ',1)[1] for l in open(os.path.join(d,'WHEEL')).read().splitlines() if l.startswith('Tag: ')]\n"
        "    out.append({'name':kv.get('Name'),'version':kv.get('Version'),'tags':tags,'dist_info':os.path.basename(d)})\n"
        "print(json.dumps(out))\n"
    )
    result = container.run([PY311, "-B", "-I", "-S", "-c", script], online=False, pwd="/")
    if result.returncode != 0:
        raise SystemExit(f"psf dist listing failed: {result.stderr!r}")
    return json.loads(result.stdout)


def arm_off(args) -> int:
    """Replay arm (offline): the production setup script, then the same
    reference code as the reference arm."""
    layers = _import_layers()
    work = Path(args.work)
    apptainer_env_setup(Path(args.apptainer_work or work))
    _bundle(work)
    doc = layers.load_layers(args.layers_json)
    image = json.loads(Path(args.images).read_text())[args.task]
    image_env = dict(item.split("=", 1) for item in image["env"])
    if args.task_dir:
        task_dir = Path(args.task_dir)
    else:
        # The task directory exactly as the vendored dataset and NeMo
        # Evaluator's overlays give it (no copy that could pick up stray files).
        task_dir = task_env_dirs(dest=Path(tempfile.mkdtemp(prefix="d153-task-", dir=args.scratch)))[args.task]
    refs = layers.plan(task_dir, args.phase, layers=doc)
    run_root = Path(args.scratch) / f"off-{args.phase}-{args.task}"
    shutil.rmtree(run_root, ignore_errors=True)
    stage = layers.build_stage(doc, refs, Path(args.layers_dir), mode="apply", image_env=image_env,
                               workdir=image["workdir"], cache_dir=work / "stage-cache")
    stage_copy = work / "out" / f"stage-{args.phase}-{args.task}.tar"
    shutil.copy2(stage.path, stage_copy)
    container = Container(Path(args.sif), run_root, binds=[f"{work}:/d153w"])
    record = {"task": args.task, "phase": args.phase, "plan": [str(r) for r in refs], "stage_bytes": stage.size,
              "stage_sha256": stage.sha256}
    # copy_in emulation: the broker extracts the uploaded tar under the
    # destination directory, making missing parents.
    result = container.run(["/bin/sh", "-c", f'mkdir -p {STAGE_DIR} && tar -xf "$1" -C {STAGE_DIR}', "copyin",
                            f"/d153w/out/{stage_copy.name}"], pwd="/")
    if result.returncode != 0:
        raise SystemExit(f"stage copy failed: {result.stderr!r}")
    stage_copy.unlink()
    t = time.monotonic()
    result = container.run(["/usr/bin/env", "-i", "PATH=/usr/sbin:/usr/bin:/sbin:/bin", *layers.setup_argv({})],
                           pwd="/", timeout=1800)
    record["setup_seconds"] = round(time.monotonic() - t, 1)
    ok, login, steps, failures = layers.parse_setup_output(result.stdout)
    record["setup"] = {"rc": result.returncode, "ok": ok, "steps": steps, "failures": failures[-20:],
                       "stderr_tail": result.stderr[-1500:].decode("utf-8", "replace")}
    if result.returncode != 0 or not ok:
        write_json(work / "out" / f"off-{args.phase}-{args.task}.json", record)
        raise SystemExit(f"setup failed: {failures[-10:]}")
    login = drop_runtime_env(login)
    record["login_env"] = login
    if args.phase == "agent":
        sandbox = EmulatedSandbox(container, login, online=False,
                                  log_path=work / "out" / f"off-{args.task}-execs.json")
        constants = nel_constants()
        t = time.monotonic()
        steps_nel = asyncio.run(nel_steps(sandbox, run_root / "logs", shim_command=constants["shim"]))
        record["nel_seconds"] = round(time.monotonic() - t, 1)
        record["nel"] = steps_nel
        record["execs"] = sandbox.records
        record["patch_verdict"] = patch_verdict(steps_nel["patches"])
        record["shim_noop"] = SHIM_MARKER_NOOP in steps_nel["shim"]["stdout"]
        record["install_skipped"] = (steps_nel["install_check_rc"] == 0
                                     and not any("pip install" in (c or "") for c in steps_nel["setup_commands"]))
        log(f"off {args.task}: shim no-op {record['shim_noop']}, install skipped {record['install_skipped']}, "
            f"patches {record['patch_verdict']['ok']}")
    container_walk(container, str(work), f"off-{args.phase}-{args.task}-final.json.gz")
    if args.phase == "agent":
        start = asyncio.run(sandbox.exec(AGENT_START_IMPORT, timeout_sec=300))
        record["agent_start_import"] = {"rc": start.return_code, "stderr": start.stderr[-1000:]}
        container_walk(container, str(work), f"off-{args.phase}-{args.task}-start.json.gz")
    write_json(work / "out" / f"off-{args.phase}-{args.task}.json", record)
    if not args.keep:
        shutil.rmtree(run_root, ignore_errors=True)
    return 0


def arm_build(args) -> int:
    """Offline L_task plus L_agent build in a fresh overlay of the SIF."""
    work = Path(args.work)
    apptainer_env_setup(Path(args.apptainer_work or work))
    _bundle(work, Path(args.lock))
    run_root = Path(args.scratch) / f"build-{args.label}"
    shutil.rmtree(run_root, ignore_errors=True)
    out = work / "out" / f"build-{args.label}"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    container = Container(Path(args.sif), run_root, binds=[f"{work}:/d153w", f"{args.store}:/d153store:ro"])
    t = time.monotonic()
    result = container.run([PY311, "-B", "-I", "-S", "/d153w/bundle/build_runtime_tree.py", "inner-build",
                            "--lock", "/d153w/bundle/oh-runtime.lock", "--store", "/d153store",
                            "--out", f"/d153w/out/build-{args.label}", "--variant", args.variant,
                            "--task", args.task], pwd="/", timeout=6000)
    (out / "inner.log").write_bytes(result.stdout + b"\n--stderr--\n" + result.stderr)
    if result.returncode != 0:
        raise SystemExit(f"inner-build failed: {result.stderr[-3000:]!r}")
    log(f"build {args.label}: {time.monotonic() - t:.0f}s")
    if not args.keep:
        shutil.rmtree(run_root, ignore_errors=True)
    return 0


# =============================================================================
# Lock (host, network): from the reference records to oh-runtime.lock
# =============================================================================


def _pypi_files(name: str, version: str) -> list:
    url = f"https://pypi.org/pypi/{name}/{version}/json"
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return json.load(response)["urls"]
        except OSError:
            if attempt == 3:
                raise
            time.sleep(2 * (attempt + 1))
    return []


def _yanked_newer_before_cutoff(name: str, version: str) -> list:
    """Versions newer than ``version`` that were uploaded before T and are
    yanked today: pip skips them now but would have seen them at T (the
    resolution at T could have differed; reported, never silently)."""
    from packaging.version import InvalidVersion, Version  # the host venv has packaging

    url = f"https://pypi.org/pypi/{name}/json"
    with urllib.request.urlopen(url, timeout=120) as response:
        releases = json.load(response)["releases"]

    def newer_final(other):
        try:
            parsed = Version(other)
            return parsed > Version(version) and not parsed.is_prerelease
        except InvalidVersion:
            return False

    found = []
    for other, files in releases.items():
        if not files:
            continue
        if newer_final(other) and all(f.get("yanked") for f in files) and \
                min(_dt.datetime.fromisoformat(f["upload_time_iso_8601"].replace("Z", "+00:00")) for f in files) \
                < _dt.datetime.fromisoformat(CUTOFF.replace("Z", "+00:00")):
            found.append(other)
    return sorted(found)


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _upload_before_cutoff(upload_time: str) -> bool:
    stamp = upload_time.replace("Z", "+00:00")
    return _dt.datetime.fromisoformat(stamp) < _dt.datetime.fromisoformat(CUTOFF.replace("Z", "+00:00"))


def _lock_item(prefix: str, info: dict, *, requested=None) -> dict:
    item = {"name": f"{prefix}/{info['filename']}", "filename": info["filename"], "url": info["url"],
            "sha256": info["digests"]["sha256"], "size": info["size"],
            "upload_time": info.get("upload_time_iso_8601")}
    if requested is not None:
        item["requested"] = requested
    if item["upload_time"] and not _upload_before_cutoff(item["upload_time"]):
        raise SystemExit(f"{info['filename']} was uploaded at {item['upload_time']}, not before T")
    return item


def _wheel_tags(filename: str) -> set:
    stem = filename[:-4]
    parts = stem.split("-")
    py, abi, plat = parts[-3], parts[-2], parts[-1]
    return {f"{a}-{b}-{c}" for a in py.split(".") for b in abi.split(".") for c in plat.split(".")}


def lock_from_records(args) -> int:
    work = Path(args.work)
    stacks = args.stacks
    reports = {}
    for task in stacks:
        report = json.loads((work / "out" / f"ref-{task}-pip-report.json").read_text())
        reports[task] = sorted((_norm(i["metadata"]["name"]), i["metadata"]["version"],
                                i["download_info"]["url"]) for i in report["install"])
    first = reports[stacks[0]]
    for task, rows in reports.items():
        if rows != first:
            raise SystemExit(f"pip resolution differs between {stacks[0]} and {task}")
    report = json.loads((work / "out" / f"ref-{stacks[0]}-pip-report.json").read_text())
    packages = []
    for item in sorted(report["install"], key=lambda i: _norm(i["metadata"]["name"])):
        name, version = item["metadata"]["name"], item["metadata"]["version"]
        url = item["download_info"]["url"]
        files = {f["url"]: f for f in _pypi_files(name, version)}
        info = files.get(url)
        if info is None:
            raise SystemExit(f"{name} {version}: {url} not among PyPI's files")
        reported = (item["download_info"].get("archive_info") or {}).get("hashes", {}).get("sha256")
        if reported and reported != info["digests"]["sha256"]:
            raise SystemExit(f"{name}: report sha256 differs from PyPI")
        packages.append(_lock_item("wheels", info, requested=bool(item.get("requested"))))
    # Build requirements (sdists built under build isolation) from pip's log.
    build_reqs = []
    log_text = (work / "out" / f"ref-{stacks[0]}-pip.log").read_text(errors="replace")
    known = {p["filename"] for p in packages}
    # Whole archives only: "Downloading x.whl.metadata" (PEP 658 metadata of
    # candidates the resolver looked at) is not a download of the archive.
    mentioned = set(re.findall(r"(?:Downloading|Using cached|File was already downloaded)\s+"
                               r"(\S+?\.(?:whl|tar\.gz|zip))(?=\s|$)", log_text, re.M))
    mentioned |= set(re.findall(r'"GET (/packages/\S+?\.(?:whl|tar\.gz|zip)) HTTP', log_text))
    for filename in sorted({m.rsplit("/", 1)[-1] for m in mentioned} - known):
        match = re.match(r"^(.+?)-(\d[^-]*?)(?:-|\.tar\.gz$|\.zip$)", filename)
        if not match:
            raise SystemExit(f"cannot parse {filename}")
        name, version = match.groups()
        files = {f["filename"]: f for f in _pypi_files(name, version)}
        if filename not in files:
            raise SystemExit(f"build requirement {filename} not among PyPI's files")
        build_reqs.append(_lock_item("wheels", files[filename]))
    sdists = [p["filename"] for p in packages if not p["filename"].endswith(".whl")]
    yanked = {}
    for item in report["install"]:
        hits = _yanked_newer_before_cutoff(item["metadata"]["name"], item["metadata"]["version"])
        if hits:
            yanked[_norm(item["metadata"]["name"])] = hits
    # psf: the httpbin venv's distributions, matched to PyPI files by wheel tags.
    psf_record = json.loads((work / "out" / f"ref-{args.psf_task}.json").read_text())
    for other in sorted((work / "out").glob("ref-psf__*.json")):
        if not re.fullmatch(r"ref-psf__requests-\d+\.json", other.name):
            continue
        dists = json.loads(other.read_text()).get("psf_dists")
        if dists is not None and dists != psf_record["psf_dists"]:
            raise SystemExit(f"psf distributions differ between {args.psf_task} and {other.name}")
    psf_packages = []
    for dist in psf_record["psf_dists"]:
        tags = set(dist["tags"])
        candidates = [f for f in _pypi_files(dist["name"], dist["version"])
                      if f["filename"].endswith(".whl") and _wheel_tags(f["filename"]) == tags]
        if len(candidates) != 1:
            raise SystemExit(f"psf {dist['name']} {dist['version']}: {len(candidates)} wheels match {sorted(tags)}")
        psf_packages.append(_lock_item("psf/wheels", candidates[0]))
    ref = json.loads((work / "out" / f"ref-{stacks[0]}.json").read_text())
    # Harbor's install commands are the execs its BaseInstalledAgent._exec
    # made (prefix ``set -o pipefail; ``, harbor/agents/installed/base.py:305);
    # the install check and the chmod go through environment.exec directly.
    install = []
    for record in ref["execs"]:
        if (record.get("command") or "").startswith("set -o pipefail; "):
            install.append({"shell_cmd": record["shell_cmd"], "user": record["user"], "rc": record["rc"],
                            "command": record["command"]})
    if len(install) != 3:
        raise SystemExit(f"expected 3 Harbor install commands in the reference record, found {len(install)}")
    tools = json.loads(Path(args.tools).read_text())
    images = json.loads(Path(args.images).read_text())
    image_env = images[stacks[0]]["env"]
    lock = {
        "format": 1,
        "cutoff_T": CUTOFF,
        "about": ("Runtime layer lock of the SWE-bench Verified sandboxes: every file the reference "
                  "installs at run time, pinned at the cutoff T (DESIGN_v3 5.2). Generated by "
                  "setup/build_runtime_tree.py lock from the reference arm records."),
        "tools": tools,
        "venv": {"path": "/opt/openhands-sdk-venv", "python": "3.13.14",
                 "requirements": [f"openhands-sdk=={OPENHANDS_VERSION}", f"openhands-tools=={OPENHANDS_VERSION}"],
                 "packages": packages, "build_requirements": build_reqs, "sdists": sdists,
                 "resolver": "pip 26.1.2 with PIP_UPLOADED_PRIOR_TO=T (the reference command, recorded online)",
                 "yanked_newer_before_T": yanked},
        "psf": {"venv": "/opt/local-httpbin/venv", "python": "3.11", "packages": psf_packages},
        "recipe": {
            "image_env": image_env,
            "workdir": images[stacks[0]]["workdir"],
            "l_task_std": ["curl -LsSf https://astral.sh/uv/0.7.13/install.sh | sh", "mkdir -p /logs"],
            "uv_task_run": "curl -LsSf https://astral.sh/uv/0.7.13/install.sh | sh",
            "l_task_psf": {"copy": {**{k: v for k, v in psf_record["psf_copy"].items()},
                                    "dest": "/opt/local-httpbin/pre-verify.sh"},
                           "run": _import_layers().PSF_RUN},
            "shim_command": nel_constants_from_record(ref),
            "install": install,
        },
        "provenance": {
            "nemo_evaluator": NEL_COMMIT, "harbor": HARBOR_VERSION,
            "sources": ref["nel"]["constants"], "reference_tasks": stacks, "psf_task": args.psf_task,
        },
    }
    write_json(args.out, lock)
    log(f"lock: {len(packages)} packages, {len(build_reqs)} build requirements, {len(psf_packages)} psf wheels")
    return 0


def nel_constants_from_record(ref: dict) -> str:
    shim = ref["shim_pinned"].replace("https://astral.sh/uv/0.11.31/install.sh", "https://astral.sh/uv/install.sh")
    if shim.count("https://astral.sh/uv/install.sh") != 2:
        raise SystemExit("shim command in the record is not the reference one")
    return shim


def tools_pins(args) -> int:
    """Pin the tool artifacts (uv installers and archives, CPython, pip):
    fetch, hash, and check the uv installer that astral.sh serves for a
    version equals the GitHub release asset."""
    pins = {}

    def fetch(url):
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "d153-wp4"}),
                                    timeout=120) as response:
            return response.read()

    def item(name, url, data, **extra):
        return {"name": name, "url": url, "sha256": sha256_bytes(data), "size": len(data), **extra}

    for key, version, ref_url in (("uv_task", "0.7.13", "https://astral.sh/uv/0.7.13/install.sh"),
                                  ("uv_agent", "0.11.31", "https://astral.sh/uv/install.sh")):
        gh = f"https://github.com/astral-sh/uv/releases/download/{version}"
        installer = fetch(f"{gh}/uv-installer.sh")
        versioned = fetch(f"https://astral.sh/uv/{version}/install.sh")
        if versioned != installer:
            raise SystemExit(f"astral.sh installer for {version} differs from the release asset")
        archive = fetch(f"{gh}/uv-x86_64-unknown-linux-gnu.tar.gz")
        pins[key] = {
            "version": version,
            "installer": item(f"uv-{version}/install.sh", f"{gh}/uv-installer.sh", installer,
                              reference_url=ref_url),
            "archive": item(f"uv-{version}/uv-x86_64-unknown-linux-gnu.tar.gz",
                            f"{gh}/uv-x86_64-unknown-linux-gnu.tar.gz", archive),
        }
    filename = "cpython-3.13.14+20260718-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
    url = ("https://github.com/astral-sh/python-build-standalone/releases/download/20260718/"
           "cpython-3.13.14%2B20260718-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz")
    data = fetch(url)
    pins["cpython"] = item(f"python/20260718/{filename}", url, data, version="3.13.14", build="20260718")
    pip_files = {f["filename"]: f for f in _pypi_files("pip", "26.1.2")}
    whl = pip_files["pip-26.1.2-py3-none-any.whl"]
    pins["pip"] = _lock_item("wheels", whl)
    pins["pip"]["note"] = "bundled by CPython 3.13.14 ensurepip; the latest pip at T"
    write_json(args.out, pins)
    return 0


# =============================================================================
# layers.json and the comparisons
# =============================================================================


def _manifest_entry(path: str, entry: dict) -> dict:
    item = {"path": path, "type": entry["type"], "mode": entry["mode"]}
    if entry["type"] == "f":
        item["size"] = entry["size"]
        if entry.get("sha256"):
            item["sha256"] = entry["sha256"]
    if entry["type"] == "l":
        item["link"] = entry["link"]
    return item


def final_views(layer_delta: dict, packed: dict | None = None) -> dict:
    """The state a layer leaves, per path, as the sandbox check sees it:
    for paths in the L_agent archive the packed bytes; a timestamp based
    ``.pyc`` whose source is not in the archive (CPython's standard
    library, extracted by ``uv python install`` with the extraction time as
    mtime) is checked by type, mode and size only, because its source mtime
    field is this sandbox's own (relinked at apply time, or written by uv's
    interpreter query during the replay); its body is compared across
    builds."""
    members = (packed or {}).get("members", {})
    relinked = {item[0] for item in (packed or {}).get("relink", [])}
    views = {}
    for path, entry in {**layer_delta["added"], **layer_delta["changed"]}.items():
        if path in members:
            view = dict(members[path])
            if path in relinked:
                view.pop("sha256", None)
                view["body"] = entry["pyc"]["body"]
        else:
            view = {k: entry[k] for k in ("type", "mode", "size", "sha256", "link") if k in entry}
            if entry.get("pyc") and entry["pyc"]["flags"] == 0:
                view.pop("sha256", None)
                view["body"] = entry["pyc"]["body"]
        views[path] = view
    return views


def _is_rc_file(path: str) -> bool:
    """Shell start files the uv installers edit by their own grep then
    append logic, so their content depends on the image (never manifested)."""
    return os.path.dirname(path) == "/root" and os.path.basename(path) in RC_FILES


def manifest_roots(stable: set, edited: set) -> list:
    """Top level paths whose whole subtree is stable: a stable entry whose
    parent is not stable, or, when its subtree holds edited entries, its
    stable children (recursively)."""
    children = {}
    for path in stable:
        children.setdefault(os.path.dirname(path), []).append(path)
    roots = []

    def add(path):
        if any(e.startswith(path + "/") for e in edited):
            for child in sorted(children.get(path, [])):
                add(child)
        else:
            roots.append(path)

    for path in sorted(p for p in stable if os.path.dirname(p) not in stable):
        add(path)
    return sorted(roots)


def stable_manifest(views: list, label: str, *, also_edited=()) -> tuple:
    """A layer's manifest: the entries of its final state views (one per
    build, ``final_views``) that are identical in every build, grouped
    under roots whose whole subtree is stable. Entries that differ between
    builds, the shell start files and ``also_edited`` are listed by path
    only (``edited``)."""
    paths = set()
    for view in views:
        paths |= set(view)
    stable, edited = {}, set(also_edited) & paths
    for path in sorted(paths):
        values = [view.get(path) for view in views]
        if path in edited or _is_rc_file(path) or any(v is None for v in values):
            edited.add(path)
        elif all(values[0] == v for v in values[1:]):
            stable[path] = values[0]
        else:
            edited.add(path)
    roots = manifest_roots(set(stable), edited)
    covered = {p for p in stable if any(p == r or p.startswith(r + "/") for r in roots)}
    if not covered:
        raise SystemExit(f"{label}: no stable entries")
    files = [_manifest_entry(p, stable[p]) for p in sorted(covered)]
    return files, roots, sorted(edited | (set(stable) - covered))


def make_layers_json(args) -> int:
    layers = _import_layers()
    lock = json.loads(Path(args.lock).read_text())
    work = Path(args.work)
    builds = {label: read_json(work / "out" / f"build-{label}" / "build.json") for label in args.stacks}
    psf_builds = {label: read_json(work / "out" / f"build-{label}" / "build.json") for label in args.psf}
    packs = {label: b["packed"] for label, b in builds.items()}
    gz = {p["gz_sha256"] for p in packs.values()}
    if len(gz) != 1:
        raise SystemExit(f"L_agent archives differ across stacks: {packs}")
    first = builds[args.stacks[0]]
    l_agent = {"name": "l_agent.tar.gz", "sha256": first["packed"]["gz_sha256"], "size": first["packed"]["gz_bytes"],
               "url": None, "tar_sha256": first["packed"]["tar_sha256"], "tar_bytes": first["packed"]["tar_bytes"],
               "entries": first["packed"]["entries"]}
    doc = build_doc(lock, l_agent=l_agent)
    report = templates_report()
    if report["counts"] != {"std": 496, "psf": 4} or report["image_envs_distinct"] != 1:
        raise SystemExit(f"template check failed: {report['counts']} envs {report['image_envs_distinct']}")
    if report["image_env"] != lock["recipe"]["image_env"]:
        raise SystemExit("image ENV of images.json differs from the lock")
    std_files, std_roots, std_edited = stable_manifest([final_views(b["task_delta"]) for b in builds.values()],
                                                       "l_task_std")
    agent_files, agent_roots, agent_edited = stable_manifest(
        [final_views(b["agent_delta"], b["packed"]) for b in list(builds.values()) + list(psf_builds.values())],
        "l_agent")
    # psf: what the std builds call edited stays edited (two psf images only).
    psf_files, psf_roots, psf_edited = stable_manifest([final_views(b["task_delta"]) for b in psf_builds.values()],
                                                       "l_task_psf", also_edited=std_edited)
    for layer in doc["layers"]:
        if layer["id"] == "l_task_std":
            layer.update(files=std_files, roots=std_roots, edited=std_edited)
        elif layer["id"] == "l_task_psf":
            layer.update(files=psf_files, roots=psf_roots, edited=psf_edited)
        else:
            layer.update(files=agent_files, roots=agent_roots, edited=agent_edited)
            layer["recipe"]["delete"] = first["install_removed"]
            layer["recipe"]["pyc_relink"] = first["packed"]["relink"]
            # I14: the build stage that rebuilds l_agent.tar.gz from the lock at
            # the same absolute paths (setup/build_runtime_tree.py stage).
            stage_image = json.loads(IMAGES_JSON.read_text())[first["task"]]["ref"]
            layer["recipe"]["sif_stage"] = {
                "image": stage_image,
                "inputs": ["setup/build_runtime_tree.py", "environment/tools/d153nel/layers.py",
                           "environment/locks/oh-runtime.lock"],
                "command": (f"{PY311} -B -I -S /d153build/build_runtime_tree.py inner-build --fetch "
                            "--lock /d153build/oh-runtime.lock --store /d153build/store --out /d153build/out "
                            "--variant std"),
                "output": "/d153build/out/l_agent.tar.gz",
                "network": "fetches every lock artifact by URL and checks its sha256",
            }
        layer["sha256"] = layer_digest(layer)
    doc["tasks"] = report["tasks"]
    doc["templates"] = {name: [list(i) for i in template] for name, template in layers.TEMPLATES.items()}
    doc["lock_sha256"] = sha256_file(args.lock)
    doc["about"] = ("Runtime layers of the SWE-bench Verified sandboxes (DESIGN_v3 5.2, 5.3; interface I3). "
                    "Generated by setup/build_runtime_tree.py layers-json; applied by "
                    "environment/tools/d153nel/layers.py.")
    if args.proof and Path(args.proof).is_file():
        doc["proof"] = json.loads(Path(args.proof).read_text())
    write_layers_json(doc, Path(args.out))
    log(f"layers.json: l_task_std {len(std_files)} files, l_task_psf {len(psf_files)}, l_agent {len(agent_files)}")
    return 0


def layers_dir_cmd(args) -> int:
    """Fill the artifact directory that ``apply`` reads (``layers_dir``):
    every artifact of ``layers.json`` from the store, ``l_agent.tar.gz``
    from a build; each checked by sha256."""
    doc = json.loads(Path(args.layers_json).read_text())
    target_root = Path(args.layers_dir)
    store = Path(args.store)
    for layer in doc["layers"]:
        for item in layer["artifacts"]:
            target = target_root / item["name"]
            target.parent.mkdir(parents=True, exist_ok=True)
            source = Path(args.l_agent) if item["name"] == "l_agent.tar.gz" else store / item["name"]
            if not target.is_file() or sha256_file(target) != item["sha256"]:
                shutil.copy2(source, target)
            if sha256_file(target) != item["sha256"]:
                raise SystemExit(f"{item['name']}: sha256 differs from layers.json")
    shutil.copy2(args.layers_json, target_root / "layers.json")
    log(f"layers dir ready: {target_root}")
    return 0


def write_layers_json(doc: dict, path: Path) -> None:
    """Pretty JSON, but one line per manifest entry to keep the file small
    and its diffs readable."""
    def dump(value, indent=0):
        pad = " " * indent
        if isinstance(value, dict):
            if not value:
                return "{}"
            items = [f'{pad} {json.dumps(k)}: {dump(v, indent + 1)}' for k, v in sorted(value.items())]
            return "{\n" + ",\n".join(items) + "\n" + pad + "}"
        if isinstance(value, list):
            if value and all(isinstance(v, dict) and "path" in v for v in value):
                return "[\n" + ",\n".join(f"{pad} " + json.dumps(v, sort_keys=True, separators=(",", ":"))
                                          for v in value) + "\n" + pad + "]"
            if not value or all(not isinstance(v, (dict, list)) for v in value):
                return json.dumps(value)
            return "[\n" + ",\n".join(f"{pad} " + dump(v, indent + 1) for v in value) + "\n" + pad + "]"
        return json.dumps(value)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump(doc) + "\n")


DELTA_EXCLUDE = (
    ("/opt/d153", "d153 stage and relay directory (disclosed D4); present only in the replay"),
    (PIP_CACHE, "pip download and HTTP cache (disclosed C2 D7); present only in the reference"),
    ("/root/.cache/uv", "uv's own cache (interpreter query and wheel caches; entries hold run timestamps and "
                        "cache ids, and for the psf overlay the replay's loopback index entries stand where "
                        "the reference's PyPI entries are); disclosed with C2 D7"),
)
# Files whose content differs between any two runs of the same reference
# command; they must exist in both arms with the same type, mode and size.
RUN_SPECIFIC = (
    (r"^/opt/local-httpbin/venv/lib/python3\.11/site-packages/[^/]+\.dist-info/(uv_cache\.json|RECORD)$",
     "uv 0.7.13 writes its cache entry info (with a timestamp) to uv_cache.json and RECORD lists that file's "
     "hash"),
)


def compare_entries(a: dict, b: dict) -> str:
    """``equal``, ``pyc-timestamp`` (only the source mtime field differs),
    ``pyc-semantic`` (bodies differ, code objects equal by value) or
    ``differ``."""
    if same_entry(a, b, pyc_timestamps=False):
        return "equal"
    pa, pb = a.get("pyc"), b.get("pyc")
    if pa and pb and all(a.get(k) == b.get(k) for k in ("type", "mode", "uid", "gid")) \
            and (pa["magic"], pa["flags"], pa["f2"]) == (pb["magic"], pb["flags"], pb["f2"]) and pa["flags"] == 0:
        if pa["body"] == pb["body"]:
            return "pyc-timestamp"
        if pa.get("sem") and pa.get("sem") == pb.get("sem") and not str(pa["sem"]).startswith("error"):
            return "pyc-semantic"
    return "differ"


def compare_deltas(m0: dict, ref: dict, off: dict, *, extra_excludes=()) -> dict:
    """Delta equality: the changes ``ref`` and ``off`` made to the same
    pristine image ``m0`` are the same set of paths with equal significant
    fields; a timestamp based ``.pyc`` may differ in its source mtime field,
    and in its marshalled body only where the code objects are equal by
    value (hash randomization orders set constants differently)."""
    excludes = tuple(p for p, _ in DELTA_EXCLUDE) + tuple(extra_excludes)
    d_ref = delta(m0, ref, excludes)
    d_off = delta(m0, off, excludes)
    ref_paths = set(d_ref["added"]) | set(d_ref["changed"])
    off_paths = set(d_off["added"]) | set(d_off["changed"])
    counts = {"equal": 0, "pyc-timestamp": 0, "pyc-semantic": 0, "run-specific": 0, "differ": 0}
    differ = []
    for path in sorted(ref_paths & off_paths):
        verdict = compare_entries(ref[path], off[path])
        if verdict == "differ" and any(re.match(rx, path) for rx, _ in RUN_SPECIFIC) and all(
                ref[path].get(k) == off[path].get(k) for k in ("type", "mode", "uid", "gid", "size")):
            verdict = "run-specific"
        counts[verdict] += 1
        if verdict == "differ":
            differ.append({"path": path, "ref": {k: ref[path].get(k) for k in SIGNIFICANT + ("pyc",)},
                           "off": {k: off[path].get(k) for k in SIGNIFICANT + ("pyc",)}})
    only_ref = sorted(ref_paths - off_paths)
    only_off = sorted(off_paths - ref_paths)
    return {
        "ref_changes": len(ref_paths), "off_changes": len(off_paths), "only_ref": only_ref, "only_off": only_off,
        "differ": differ, "counts": counts, "removed_ref": d_ref["removed"], "removed_off": d_off["removed"],
        "equal": not only_ref and not only_off and not differ and d_ref["removed"] == d_off["removed"],
        "excluded": [list(x) for x in DELTA_EXCLUDE] + [[p, "extra"] for p in extra_excludes],
        "run_specific_rules": [list(x) for x in RUN_SPECIFIC],
    }


def pyc_semantic_equal(path_a: Path, path_b: Path) -> bool:
    """Header (magic, flags, source size) equal and the unmarshalled code
    objects equal by value (needs the same Python as the bytecode)."""
    import marshal

    a, b = path_a.read_bytes(), path_b.read_bytes()
    if a[:8] != b[:8] or a[12:16] != b[12:16]:
        return False
    return marshal.loads(a[16:]) == marshal.loads(b[16:])


PATCH_TARGETS = (
    "/opt/openhands-sdk-venv/lib/python3.13/site-packages/openhands/sdk/agent/agent.py",
    "/opt/openhands-sdk-venv/lib/python3.13/site-packages/openhands/sdk/llm/utils/retry_mixin.py",
    "/opt/openhands-sdk-venv/lib/python3.13/site-packages/openhands/tools/terminal/terminal/terminal_session.py",
)


def online_vs_offline(ref_final: dict, build: dict) -> dict:
    """T2, online recorded versus offline replay: every path of the offline
    build's install delta (venv and the bytecode the install wrote) against
    the reference arm's online install, after which NeMo Evaluator patched
    at most the ``PATCH_TARGETS`` sources."""
    counts = {"equal": 0, "pyc-timestamp": 0, "pyc-semantic": 0, "differ": 0}
    differ, patched, missing = [], [], []
    install_paths = set(build["install_paths"])
    entries = {**build["agent_delta"]["added"], **build["agent_delta"]["changed"]}
    for path in sorted(install_paths):
        mine = entries.get(path)
        theirs = ref_final.get(path)
        if theirs is None or mine is None:
            missing.append(path)
            continue
        verdict = compare_entries(theirs, mine)
        if verdict == "differ" and path in PATCH_TARGETS:
            patched.append(path)
            continue
        counts[verdict] += 1
        if verdict == "differ":
            differ.append(path)
    online_paths = {p for p in ref_final if p.startswith("/opt/openhands-sdk-venv/")}
    offline_paths = {p for p in install_paths if p.startswith("/opt/openhands-sdk-venv/")}
    return {"counts": counts, "differ": differ[:50], "patched": patched, "missing": missing[:50],
            "venv_only_online": sorted(online_paths - offline_paths)[:50],
            "venv_only_offline": sorted(offline_paths - online_paths)[:50],
            "equal": not differ and not missing and online_paths == offline_paths}


def compare(args) -> int:
    work = Path(args.work)
    out = {}
    for task in args.verify or ():
        m0 = read_json(work / "out" / f"ref-{task}-m0.json.gz")
        ref = read_json(work / "out" / f"ref-{task}-ltask.json.gz")
        off = read_json(work / "out" / f"off-verify-{task}-final.json.gz")
        result = compare_deltas(m0, ref, off, extra_excludes=tuple(args.extra_exclude or ()))
        out[f"verify:{task}"] = result
        log(f"compare verify {task}: equal {result['equal']} counts {result['counts']}")
    for label, task in (item.split("=", 1) for item in args.online_offline or ()):
        build = read_json(work / "out" / f"build-{label}" / "build.json")
        ref = read_json(work / "out" / f"ref-{task}-final.json.gz")
        result = online_vs_offline(ref, build)
        out[f"t2:{label}"] = result
        log(f"t2 online vs offline {label}: equal {result['equal']} counts {result['counts']} patched {result['patched']}")
    for task in args.tasks:
        m0 = read_json(work / "out" / f"ref-{task}-m0.json.gz")
        ref = read_json(work / "out" / f"ref-{task}-final.json.gz")
        off = read_json(work / "out" / f"off-agent-{task}-final.json.gz")
        before = compare_deltas(m0, ref, off, extra_excludes=tuple(args.extra_exclude or ()))
        ref = read_json(work / "out" / f"ref-{task}-start.json.gz")
        off = read_json(work / "out" / f"off-agent-{task}-start.json.gz")
        result = compare_deltas(m0, ref, off, extra_excludes=tuple(args.extra_exclude or ()))
        # Before the agent's first import the replay may only have more
        # bytecode caches (written by the install check's import).
        result["before_agent_start"] = {
            "equal": before["equal"], "counts": before["counts"], "only_ref": before["only_ref"][:50],
            "only_off_count": len(before["only_off"]), "only_off_sample": before["only_off"][:20],
            "only_off_all_bytecode": all(p.endswith(".pyc") or p.endswith("/__pycache__") for p in before["only_off"]),
            "differ": [d["path"] for d in before["differ"]][:50],
        }
        out[task] = result
        log(f"compare {task}: ref {result['ref_changes']} off {result['off_changes']} only_ref "
            f"{len(result['only_ref'])} only_off {len(result['only_off'])} counts {result['counts']}")
    write_json(args.out, out)
    return 0


def inner_pyc_check(args) -> int:
    """Run inside the container that has both trees (python3.13): compare
    the listed ``.pyc`` pairs semantically."""
    pairs = json.loads(Path(args.pairs).read_text())
    results = {}
    for item in pairs:
        try:
            results[item["path"]] = pyc_semantic_equal(Path(item["a"]), Path(item["b"]))
        except Exception as error:  # noqa: BLE001
            results[item["path"]] = f"error: {error}"
    write_json(args.out, results)
    return 0


def e2b_summary(out: Path, task: str) -> dict:
    """The E2B check (real harness broker, E2B sandboxes, real root): apply
    timings, the reference code's outcomes, ownership, and the layer state
    against the Apptainer replay arm of the same image digest."""
    base = out / "e2b"
    verify = json.loads((base / "e2b-verify.json").read_text())
    agent = json.loads((base / "e2b-agent.json").read_text())
    e2b = read_json(base / "e2b-agent-final.json.gz")
    off = read_json(out / f"off-agent-{task}-final.json.gz")
    m0 = read_json(out / f"ref-{task}-m0.json.gz")
    changed = delta(m0, off, tuple(p for p, _ in DELTA_EXCLUDE))
    counts, differ, missing = {}, [], []
    for path in sorted(set(changed["added"]) | set(changed["changed"])):
        if path not in e2b:
            missing.append(path)
            continue
        verdict = compare_entries(off[path], e2b[path])
        counts[verdict] = counts.get(verdict, 0) + 1
        if verdict == "differ":
            differ.append(path)
    return {
        "task": task, "phases": {
            "verify": {"apply": verify["apply"], "ownership": verify["ownership"]},
            "agent": {"apply": agent["apply"], "ownership": agent["ownership"], "shim_noop": agent["shim_noop"],
                      "install_skipped": agent["install_skipped"], "patches_ok": agent["patch_verdict"]["ok"],
                      "python3": agent["nel"]["python3"]}},
        "vs_apptainer_replay": {"paths": sum(counts.values()) + len(missing), "counts": counts,
                                "differ": differ, "missing": missing[:20]},
        "note": "/root/.bashrc is the image's own start file, which the E2B template build changes (platform "
                "delta D3, INFERRED from its size); the uv installer's append to it is the same step on both",
    }


def proof_cmd(args) -> int:
    """Collect the acceptance evidence of the cluster runs into one JSON
    (embedded in ``layers.json`` as ``proof``)."""
    work = Path(args.work)
    out = work / "out"
    compared = json.loads(Path(args.compare).read_text())
    stacks = dict(item.split("=", 1) for item in args.stacks)          # label=task
    psf = dict(item.split("=", 1) for item in args.psf)
    builds = {label: read_json(out / f"build-{label}" / "build.json") for label in list(stacks) + list(psf)}
    images = json.loads(Path(args.images).read_text())
    sifs = {}
    for path in sorted((work / "sifs").glob("*.json")):
        try:
            record = json.loads(path.read_text())
            sifs[path.stem] = {"ref": record["ref"], "sif_sha256": record["sha256"], "sif_bytes": record["bytes"],
                               "apptainer": record["apptainer"]}
        except (ValueError, KeyError):
            continue
    label_of = {task: label for label, task in {**stacks, **psf}.items()}
    t2_stacks = {label: {k: builds[label]["packed"][k] for k in ("tar_sha256", "gz_sha256", "entries")}
                 for label in stacks}
    t2 = {
        "stacks": {label: {"task": stacks[label], **t2_stacks[label]} for label in stacks},
        "stacks_equal": len({v["gz_sha256"] for v in t2_stacks.values()}) == 1
        and len({v["tar_sha256"] for v in t2_stacks.values()}) == 1,
        "online_vs_offline": {"per_stack": {k.split(":", 1)[1]: {kk: v[kk] for kk in ("equal", "counts", "patched")}
                                            for k, v in compared.items() if k.startswith("t2:")}},
    }
    t2["online_vs_offline"]["equal"] = bool(t2["online_vs_offline"]["per_stack"]) and all(
        v["equal"] for v in t2["online_vs_offline"]["per_stack"].values())
    delta_items, verify_items = {}, {}
    for key, result in compared.items():
        if key.startswith("t2:"):
            continue
        phase, task = ("verify", key.split(":", 1)[1]) if key.startswith("verify:") else ("agent", key)
        item = {"stack": label_of.get(task, "")[:1] if label_of.get(task, "").startswith(("A", "B", "C")) else
                label_of.get(task), "image": images.get(task, {}).get("ref"), "equal": result["equal"],
                "counts": result["counts"], "changes": result["ref_changes"], "only_ref": result["only_ref"][:20],
                "only_off": result["only_off"][:20], "differ": [d["path"] for d in result["differ"]][:20],
                "excluded": result["excluded"]}
        off = json.loads((out / f"off-{phase}-{task}.json").read_text())
        item["setup_seconds"] = off["setup_seconds"]
        item["setup_steps"] = off["setup"]["steps"]
        item["stage_bytes"] = off["stage_bytes"]
        if phase == "agent":
            ref = json.loads((out / f"ref-{task}.json").read_text())
            item["shim_noop"] = off["shim_noop"]
            item["install_skipped"] = off["install_skipped"]
            item["patches_ok"] = off["patch_verdict"]["ok"] and ref["patch_verdict"]["ok"]
            item["reference_shimmed"] = SHIM_MARKER_REPLAY in ref["nel"]["shim"]["stdout"]
            item["reference_installed"] = ref["nel"]["install_check_rc"] != 0
            item["python3_after_setup"] = off["nel"]["python3"]
            item["before_agent_start"] = result.get("before_agent_start")
            item["agent_start_import_rc"] = [ref.get("agent_start_import", {}).get("rc"),
                                             off.get("agent_start_import", {}).get("rc")]
            delta_items[task] = item
        else:
            verify_items[task] = item
    stage = json.loads((out / "stage-verdict.json").read_text()) if (out / "stage-verdict.json").exists() else {}
    e2b = e2b_summary(out, args.e2b_task) if args.e2b_task else {}
    first = builds[next(iter(stacks))]
    lock = json.loads(Path(args.lock).read_text())
    tools = lock["tools"]
    venv_files = sum(1 for p in first["install_paths"] if p.startswith("/opt/openhands-sdk-venv/"))
    venv_bytes = sum(e.get("size", 0) for p, e in {**first["agent_delta"]["added"],
                                                     **first["agent_delta"]["changed"]}.items()
                     if p.startswith("/opt/openhands-sdk-venv/"))
    python_bytes = sum(e.get("size", 0) for p, e in first["agent_delta"]["added"].items()
                       if p.startswith("/root/.local/share/uv/python/"))
    proof = {
        "at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cutoff_T": CUTOFF,
        "platform": "x86_64 cluster nodes, CPU only Slurm jobs; Apptainer SIFs of the pinned image digests; "
                    "--fakeroot (root mapped user namespace), --containall --cleanenv --no-home, "
                    "network none for every replay and build step, host network only for the reference arm",
        "images": {task: {"label": label_of.get(task), "ref": images.get(task, {}).get("ref"),
                          **{k: v for k, v in sifs.get(task, {}).items() if k != "ref"}} for task in label_of},
        "t2": t2,
        "delta": delta_items,
        "verify": verify_items,
        "stage": {k: stage.get(k) for k in ("image", "equal", "stage_gz_sha256", "in_image_gz_sha256",
                                            "stage_tar_sha256", "in_image_tar_sha256", "seconds", "sif_bytes")},
        "e2b": e2b,
        "sizes": {
            "l_agent_gz_bytes": first["packed"]["gz_bytes"], "l_agent_tar_bytes": first["packed"]["tar_bytes"],
            "l_agent_entries": first["packed"]["entries"], "venv_files": venv_files, "venv_bytes": venv_bytes,
            "cpython_gz_bytes": tools["cpython"]["size"], "cpython_installed_bytes": python_bytes,
            "uv_agent_gz_bytes": tools["uv_agent"]["archive"]["size"],
            "uv_task_gz_bytes": tools["uv_task"]["archive"]["size"],
            "psf_wheel_bytes": sum(p["size"] for p in lock["psf"]["packages"]),
            "venv_wheel_bytes": sum(p["size"] for p in lock["venv"]["packages"]),
            "stage_bytes": {f"{phase}:{task}": item["stage_bytes"] for phase, items in
                            (("agent", delta_items), ("verify", verify_items)) for task, item in items.items()},
            "build_seconds": {label: b["total_s"] for label, b in builds.items()},
        },
        "notes": [
            "Ownership is not compared: in a root mapped user namespace every id other than the job user's reads "
            "as one id, so uid and gid are equal in all walks by construction (E2B runs as real root).",
            "A timestamp based .pyc may differ in its source mtime field; bytecode bodies may differ only where "
            "the code objects are equal by value (hash randomization of set constants in the reference arm).",
            "Excluded from the delta comparison: " + "; ".join(f"{p} ({why})" for p, why in DELTA_EXCLUDE) + ".",
            "Every 'latest' of the reference commands is pinned at the cutoff: the uv installer of 0.11.31 "
            "(the latest uv at T) and PIP_UPLOADED_PRIOR_TO=T for pip; the reference arm otherwise runs NeMo "
            "Evaluator's and Harbor's own code online.",
        ],
    }
    write_json(args.out, proof)
    log(f"proof: t2 stacks {t2['stacks_equal']} online/offline {t2['online_vs_offline']['equal']}, "
        f"deltas {[v['equal'] for v in delta_items.values()]}, stage {stage.get('equal')}")
    return 0


# =============================================================================
# The SIF build stage recipe (I14)
# =============================================================================


def stage_definition(image_ref: str, *, bundle_dir: str = "/d153build") -> str:
    """An Apptainer definition whose ``%post`` is the build stage: the stack
    image at its pinned digest, the recipe (this script, ``layers.py``, the
    lock) copied in, ``inner-build --fetch`` fetching every artifact by URL
    and sha256 and building at the same absolute paths, the layer artifacts
    left in ``/opt/d153/layers-out``. The equivalent Dockerfile stage is
    printed by ``stage --dockerfile``."""
    return f"""Bootstrap: docker
From: {image_ref}

%files
    bundle/build_runtime_tree.py {bundle_dir}/build_runtime_tree.py
    bundle/layers.py {bundle_dir}/layers.py
    bundle/oh-runtime.lock {bundle_dir}/oh-runtime.lock

%post
    set -eu
    umask 022
    # Apptainer binds the host's /tmp and /var/tmp into %post; the walks skip
    # them (the in image build, which includes them, gives the same archive).
    {PY311} -B -I -S {bundle_dir}/build_runtime_tree.py inner-build --fetch \\
        --lock {bundle_dir}/oh-runtime.lock --store {bundle_dir}/store --out {bundle_dir}/out --variant std \\
        --exclude /tmp --exclude /var/tmp
"""


def stage_dockerfile(image_ref: str) -> str:
    return f"""# L_agent build stage (DESIGN_v3 I14): same absolute paths as the SWE-bench images.
FROM {image_ref} AS d153-layers
COPY build_runtime_tree.py layers.py oh-runtime.lock /d153build/
RUN umask 022 && {PY311} -B -I -S /d153build/build_runtime_tree.py inner-build --fetch \\
    --lock /d153build/oh-runtime.lock --store /d153build/store --out /d153build/out --variant std
# then, in the task image: COPY --from=d153-layers /d153build/out/l_agent.tar.gz /opt/d153/layers/
"""


def stage(args) -> int:
    if args.dockerfile:
        print(stage_dockerfile(args.image))
        return 0
    work = Path(args.work)
    apptainer_env_setup(Path(args.apptainer_work or work))
    build_root = Path(args.scratch) / "sif-stage"
    shutil.rmtree(build_root, ignore_errors=True)
    (build_root / "bundle").mkdir(parents=True)
    for name, source in (("build_runtime_tree.py", Path(__file__)), ("layers.py", Path(_import_layers().__file__)),
                         ("oh-runtime.lock", Path(args.lock))):
        shutil.copy2(source, build_root / "bundle" / name)
    definition = build_root / "l_agent.def"
    definition.write_text(stage_definition(args.image))
    sif = build_root / "l_agent-stage.sif"
    t = time.monotonic()
    result = subprocess.run(["apptainer", "build", "--fakeroot", str(sif), str(definition)], cwd=build_root,
                            capture_output=True, timeout=6000)
    (work / "out" / "stage-build.log").write_bytes(result.stdout + b"\n--stderr--\n" + result.stderr)
    if result.returncode != 0:
        raise SystemExit(f"stage build failed: {result.stderr[-3000:]!r}")
    seconds = round(time.monotonic() - t, 1)
    out_dir = work / "out" / "stage"
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True)
    for name in ("l_agent.tar.gz", "build.json"):
        data = subprocess.run(["apptainer", "exec", str(sif), "cat", f"/d153build/out/{name}"],
                              capture_output=True, check=True).stdout
        (out_dir / name).write_bytes(data)
    built = read_json(out_dir / "build.json")
    expected = read_json(work / "out" / f"build-{args.compare_label}" / "build.json")
    verdict = {
        "image": args.image, "seconds": seconds, "sif_bytes": sif.stat().st_size,
        "stage_gz_sha256": sha256_file(out_dir / "l_agent.tar.gz"),
        "stage_tar_sha256": built["packed"]["tar_sha256"],
        "in_image_gz_sha256": expected["packed"]["gz_sha256"],
        "in_image_tar_sha256": expected["packed"]["tar_sha256"],
        "fetched": built["timings"].get("fetch"),
    }
    verdict["equal"] = (verdict["stage_gz_sha256"] == verdict["in_image_gz_sha256"]
                        and verdict["stage_tar_sha256"] == verdict["in_image_tar_sha256"])
    write_json(work / "out" / "stage-verdict.json", verdict)
    log(f"stage: equal={verdict['equal']} ({seconds}s)")
    if not args.keep:
        sif.unlink(missing_ok=True)
    return 0 if verdict["equal"] else 1


# =============================================================================
# CLI
# =============================================================================


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("templates", help="classify the 500 task Dockerfiles (offline)")
    p.add_argument("--json")

    def host(p, task=True):
        p.add_argument("--work", required=True, help="output directory (bound at /d153w)")
        p.add_argument("--scratch", required=True, help="node local directory for overlays")
        p.add_argument("--apptainer-work", help="directory for Apptainer cache and temp")
        p.add_argument("--keep", action="store_true")
        if task:
            p.add_argument("--sif", required=True)
            p.add_argument("--task", required=True)
            p.add_argument("--images", default=str(IMAGES_JSON))

    p = sub.add_parser("ref")
    host(p)
    p.add_argument("--psf", action="store_true")
    p.add_argument("--psf-copy", help="the overlay's pre-verify.sh")

    p = sub.add_parser("off")
    host(p)
    p.add_argument("--phase", default="agent", choices=["agent", "verify"])
    p.add_argument("--task-dir", help="default: extracted from the vendored task archive")
    p.add_argument("--layers-json", default=str(LAYERS_JSON))
    p.add_argument("--layers-dir", required=True)

    p = sub.add_parser("build")
    host(p)
    p.add_argument("--label", required=True)
    p.add_argument("--variant", default="std", choices=["std", "psf"])
    p.add_argument("--lock", default=str(LOCK_PATH))
    p.add_argument("--store", required=True)

    p = sub.add_parser("tools", help="pin uv, CPython and pip artifacts")
    p.add_argument("--out", required=True)

    p = sub.add_parser("lock")
    p.add_argument("--work", required=True)
    p.add_argument("--stacks", nargs="+", required=True)
    p.add_argument("--psf-task", required=True)
    p.add_argument("--tools", required=True)
    p.add_argument("--images", default=str(IMAGES_JSON))
    p.add_argument("--out", default=str(LOCK_PATH))

    p = sub.add_parser("fetch")
    p.add_argument("--lock", default=str(LOCK_PATH))
    p.add_argument("--store", required=True)
    p.add_argument("--prune", action="store_true", help="remove store files that are not in the lock")

    p = sub.add_parser("layers-json")
    p.add_argument("--work", required=True)
    p.add_argument("--stacks", nargs="+", required=True)
    p.add_argument("--psf", nargs="+", required=True)
    p.add_argument("--lock", default=str(LOCK_PATH))
    p.add_argument("--proof")
    p.add_argument("--out", default=str(LAYERS_JSON))

    p = sub.add_parser("layers-dir")
    p.add_argument("--layers-json", default=str(LAYERS_JSON))
    p.add_argument("--store", required=True)
    p.add_argument("--l-agent", required=True, help="the built l_agent.tar.gz")
    p.add_argument("--layers-dir", required=True)

    p = sub.add_parser("compare")
    p.add_argument("--work", required=True)
    p.add_argument("--tasks", nargs="*", default=[])
    p.add_argument("--verify", nargs="*", help="tasks with a verify phase replay arm")
    p.add_argument("--online-offline", nargs="*", help="LABEL=TASK pairs: build label and reference arm task")
    p.add_argument("--extra-exclude", action="append")
    p.add_argument("--out", required=True)

    p = sub.add_parser("stage")
    p.add_argument("--work", required=True)
    p.add_argument("--scratch", default=tempfile.gettempdir())
    p.add_argument("--apptainer-work")
    p.add_argument("--image", required=True, help="registry/name@sha256:digest of the stack image")
    p.add_argument("--lock", default=str(LOCK_PATH))
    p.add_argument("--compare-label", default="A")
    p.add_argument("--dockerfile", action="store_true", help="print the Dockerfile stage instead")
    p.add_argument("--keep", action="store_true")

    p = sub.add_parser("proof")
    p.add_argument("--work", required=True)
    p.add_argument("--compare", required=True)
    p.add_argument("--stacks", nargs="+", required=True, help="LABEL=TASK of the three base stacks")
    p.add_argument("--psf", nargs="*", default=[], help="LABEL=TASK of the psf builds")
    p.add_argument("--images", default=str(IMAGES_JSON))
    p.add_argument("--lock", default=str(LOCK_PATH))
    p.add_argument("--e2b-task", help="task of the E2B check records under <work>/out/e2b")
    p.add_argument("--out", required=True)

    p = sub.add_parser("inner-walk")
    p.add_argument("--root", default="/")
    p.add_argument("--exclude", action="append")
    p.add_argument("--pyc-python", default=MANAGED_PY313)
    p.add_argument("--out", required=True)

    p = sub.add_parser("inner-build")
    p.add_argument("--exclude", action="append", help="paths the walks skip (host binds of a build stage)")
    p.add_argument("--lock", required=True)
    p.add_argument("--store", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--variant", default="std", choices=["std", "psf"])
    p.add_argument("--task")
    p.add_argument("--fetch", action="store_true")

    p = sub.add_parser("inner-pyc-check")
    p.add_argument("--pairs", required=True)
    p.add_argument("--out", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "templates":
        report = templates_report()
        summary = {k: v for k, v in report.items() if k != "tasks"}
        print(json.dumps(summary, indent=1, sort_keys=True))
        if args.json:
            write_json(args.json, report)
        return 0 if report["counts"] == {"std": 496, "psf": 4} else 1
    handlers = {"ref": arm_ref, "off": arm_off, "build": arm_build, "tools": tools_pins, "lock": lock_from_records,
                "fetch": lambda a: (print(json.dumps(fetch_artifacts(json.loads(Path(a.lock).read_text()),
                                                                       Path(a.store), prune=a.prune))) or 0),
                "layers-json": make_layers_json, "layers-dir": layers_dir_cmd, "compare": compare,
                "proof": proof_cmd, "stage": stage, "inner-walk": inner_walk,
                "inner-build": inner_build, "inner-pyc-check": inner_pyc_check}
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
