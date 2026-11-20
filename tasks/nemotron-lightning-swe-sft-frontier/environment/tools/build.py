#!/usr/bin/env python3
"""Task image recipe (WP10; DESIGN_v3 1.3, 2.4 and interface I14).

The image is ``FROM`` the pinned ``vllm/vllm-openai:v0.26.0`` image (index
digest in ``sources.json``), so the Judge's serve stack is that image's own
Python, packages and shared libraries, byte for byte; everything else is
added on top without changing one of the image's files (``guard`` proves
it). ``environment/Dockerfile`` runs one image step of this file per RUN
line, during the separate permitted build phase only:

``pristine``     manifest of the base image's files (before any change)
``apt``          Work's system packages from the pinned Ubuntu archive
                 snapshot, every package of the image held; it stops,
                 naming the mirror, when ``apt-get update`` leaves a
                 configured index missing
``bootstrap``    ``/opt/bootstrap/bin/uv`` (the uv wheel by sha256)
``nel``          ``/opt/venvs/nel``: NeMo Evaluator ``230c8411`` (source by
                 tree digest, wheel built offline with a pinned backend)
                 plus ``locks/nel-judge.txt`` (its ``harbor`` and ``stats``
                 extras: the Harbor 0.3.0 wheel, scipy and their closure at
                 the cutoff T, every file by URL and sha256); the installed
                 files must equal ``d153nel/nel-pins.json``
``judge-serve``  ``/opt/venvs/judge-serve``: the image's own interpreter;
                 its distributions must equal ``locks/judge-serve.txt``
``flash-serve``  ``/opt/venvs/flash-serve``: SGLang 0.5.21 for the
                 GLM-5.3-Flash teacher in Work (``locks/flash-serve.txt``)
``layers``       ``/opt/d153/layers``: ``layers.json``, every artifact by URL
                 and sha256, ``l_agent.tar.gz`` from the build stage
``mirror``       ``/opt/d153/pymirror``: every file of the verify mirror lock
                 by URL and sha256 (GitHub raw responses with their status)
``d153``         the d153nel library path, the empty read only mount point
                 of the staged GLM-5.3-Flash weights, the empty mount point
                 of the Judge's run record (``/run/d153-judge``; the Judge
                 accepts it only as the operator's bind), Work tool links,
                 the recorded web replays (``/opt/d153/web-replay``); the
                 Judge's protocol environment files equal their pins; no
                 bytecode in what the Dockerfile copies
``train``        ``/opt/venvs/train``: Work's SFT stack, the v1 recipe
                 (Megatron-Bridge ``0c565c9a``, its frozen ``uv.lock``)
                 minus the CUDA extension builds that ``work`` adds, with
                 nvidia-resiliency-ext 0.6.0 for glibc 2.35 (its release
                 wheel's files with the CUPTI module compiled from the
                 release tag on this image; ``bootstrap.json``), the cuDNN
                 of the CUDA lock (checked), megatron-core's dataset
                 Makefile from the pinned Megatron-LM checkout and the
                 recipe overlay ``lightning_sft`` (``/opt/task-tools/sft``)
                 on the venv's path
``cuda``         ``/opt/cuda-work``: the CUDA toolkit for Work's builds
                 (NVIDIA redistributable archives by sha256), outside every
                 library path of the serve stack
``train-ext``    the train venv's Transformer Engine PyTorch extension
                 (Megatron Core imports it), built against the complete
                 venv: the second phase of uv's own sync for no build
                 isolation packages
``work``         the remaining CUDA extension builds of the train venv and
                 DeepEP, then Work's data, gym and serve stacks and the
                 standalone CPython 3.11 archive of Work's rollout
                 sandboxes (``/opt/d153/sandbox-python``; full image build
                 only)
``rl``           version 3 (WP-v3-2): ``/opt/venvs/rl``, the RL stack of the
                 operator's Miles image for Lightning on this base: every
                 wheel of ``locks/rl.txt`` (made by ``rl-facts`` and ``lock
                 rl``), SGLang, Megatron-LM, Megatron-Bridge and Miles at
                 their commits in ``/opt/rl`` with the Nemotron 3 parser fix
                 and the AutoEnvScaling and Lightning patches, the vendored
                 AutoEnvScaling tree with the d153 patch on the path, the
                 Megatron dataset helpers and the six small Lightning files
                 for the self test; every compiled module must load on
                 glibc 2.35 (``rl_elf_problems``)
``rl-ext``       the source builds of ``locks/rl-builds.json``: the
                 distributions whose Miles image build needs a newer glibc
                 or was compiled in that image, rebuilt here from the same
                 version with the Work CUDA toolkit (full image build only)
``aes``          ``/opt/venvs/aes``: AutoEnvScaling (wheel built offline from
                 the patched tree) with Harbor 0.23.0 (``locks/aes.txt``) and
                 the d153 adapters; ``/opt/venvs/rl/bin/harbor`` runs it
``pi``           the Pi runtime layer, one archive under ``/opt/d153/pi-layer``
                 from ``rl/pi-layer.json`` (Node.js and Pi by URL and hash)
``rl-check``     ``/opt/task-tools/rl/selftest.sh``, the CPU self test of the
                 RL stack (full image build only)
``assets``       base weights and the baked datasets (``build_assets.py``)
``workspace``    the pristine ``/workspace``
``guard``        the base image's files are unchanged (``pristine``)
``authority``    ``/opt/build-authority.json`` (format 2, tests/integrity.py)

Host steps (operator, with network; never inside the image):

``lock nel|flash|judge-serve``  regenerate ``environment/locks/*``
``rl-facts``                    inside the operator's Miles SIF: its Python
                                distributions, their sources and what
                                their compiled modules need from glibc
``lock rl --facts F``           ``locks/rl.txt`` and ``locks/rl-builds.json``
                                from those facts
``lock aes``                    ``locks/aes.txt`` (Harbor 0.23.0 and
                                AutoEnvScaling's closure)
``rl-elf``                      the compiled modules of a venv that need
                                more than this image's glibc (self test)
``apptainer-def``               the Dockerfile as an Apptainer definition
                                (the cluster builds the stages with
                                ``apptainer build --fakeroot``, M1)
``check-context [--official]``  the build context holds no bytecode and,
                                for the official build, the web replays

Every image step uses only the standard library of the image's
``/usr/bin/python3.12``. Build scratch lives in ``/opt/d153-build`` on the
image disk (Apptainer binds the host's ``/tmp`` into ``%post``) and is
removed by ``authority``. Build time variables are passed to the commands
that need them and never become image environment, so the serve stack
runs in exactly the image's own environment. No step may leave bytecode in
the copied trees or below the image's site directories (``authority`` and
``guard`` refuse both); ``run_image_step`` checks that around every step, so
a build stops at the step that wrote it.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
TOOLS = Path("/opt/task-tools")
LOCKS = Path("/opt/locks")
D153 = Path("/opt/d153")
VENVS = Path("/opt/venvs")
SCRATCH = Path("/opt/d153-build")
BOOTSTRAP = Path("/opt/bootstrap")
UV = BOOTSTRAP / "bin" / "uv"
CUDA_WORK = Path("/opt/cuda-work")
IMAGE_PYTHON = "/usr/bin/python3.12"
LAYERS_DIR = D153 / "layers"
MIRROR_DIR = D153 / "pymirror"
IMAGE_RECORD = D153 / "image"
AUTHORITY = Path("/opt/build-authority.json")
FLASH_MOUNT = Path("/opt/assets/teachers/GLM-5.3-Flash")
# The Judge's run record (tests/judge.py Paths.run_record, the scored round
# interval): the operator binds a fresh writable directory here into the
# Judge only. The image holds the bind target as an empty directory, so the
# bind never depends on the container runtime creating its target. Without
# the bind this directory would be writable and empty in every round (the
# harness runs the Judge with --writable-tmpfs), so the Judge accepts the
# path only as a mount point (tests/judge.py RUN_RECORD_MOUNT). The mode is
# the ordinary 755: an unprivileged Apptainer build gives the owner write
# permission on every directory anyway (measured: a 555 directory made in
# %post came out 755), so a mode cannot keep the Judge out.
JUDGE_RUN_RECORD = Path("/run/d153-judge")
JUDGE_RUN_RECORD_MODE = 0o755
# The version 3 launch guard (task.toml, V3_PLAN.md "Work packages"): the
# operator binds a directory of one record per work package WP-v3-2 to
# WP-v3-7 here, read only, into the Judge, and the cluster adapter refuses a
# GPU submission while it holds fewer than 6 entries. The image holds the bind
# target as an empty directory, as for the run record above (WP-v3-2).
V3_GATES_MOUNT = Path("/opt/assets/d153-v3-gates")
V3_GATES_MODE = 0o755
TRAIN = VENVS / "train"
# The recipe overlay of Work's SFT stack (tools/sft/lightning_sft: offline
# Lightning full SFT recipe, the convert-lightning worker, the finish of a
# full export; no PEFT recipe or adapter tool since full SFT became the only
# method, P2 plan of 2026-10-08); a .pth file of the train venv puts its root on
# the path of every train process.
SFT_OVERLAY = TOOLS / "sft"
SFT_OVERLAY_PTH = "d153-lightning-sft.pth"
SFT_OVERLAY_MODULES = ("lightning_sft", "lightning_sft.recipes", "lightning_sft.convert",
                       "lightning_sft.convert_worker", "lightning_sft.finish_export")
# megatron-core's dataset helpers: Bridge's initialize runs ``make -C`` on this
# directory at every start and exits when make fails. The megatron-core wheel
# ships helpers.cpp and the compiled module but not the Makefile; the build
# copies it from the pinned Megatron-LM checkout (d12f6c8c9, this sha256).
MEGATRON_DATASETS = "megatron/core/datasets"
MEGATRON_DATASETS_MAKEFILE_SHA256 = "0555c53484b55bf1a7e40aa4d2e09329f6767512282d428e2c868c677ed50350"
# The CUDA lock's cuDNN, which the train venv must keep through every later
# sync: Transformer Engine 2.17.1's fused attention backward fails with
# 9.20.0.48 (CUDNN_STATUS_BAD_PARAM, measured on H200) and passes with it.
CUDNN_DISTRIBUTION = "nvidia-cudnn-cu13"
# The recorded web replays of the Work dev verify (environment/web-replay,
# made by the dev replay recorder); the Dockerfile copies them here.
WEB_REPLAY = D153 / "web-replay"
WEB_REPLAY_CONTEXT = "web-replay"
WEB_REPLAY_INDEX = "index.json"  # d153nel pymirror WEB_REPLAY_INDEX: the replay index of format 1
# Stage builds only (apptainer-def --allow-missing-web-replay): tolerate an
# absent environment/web-replay; the official build refuses it.
ALLOW_MISSING_WEB_REPLAY_ENV = "D153_ALLOW_MISSING_WEB_REPLAY"
# Where the Dockerfile copies build context files: no bytecode may land here.
COPY_ROOTS = (TOOLS, LOCKS, D153)
# The environment files of the Judge's protocol identity (tests/evaluator.py
# PROTOCOL_ENV_FILES), read inside the image below JUDGE_ENV_ROOT (its
# JUDGE_ENV_ROOT); the Dockerfile copies them there as regular files.
JUDGE_ENV_ROOT = D153 / "environment"
JUDGE_ENV_FILES = ("runtime/layers.json", "locks/verify-mirror.lock", "locks/judge-serve.txt", "locks/nel-judge.txt")
# The image's Python package directories: nothing may be added below them,
# so the serve stack imports exactly what the image imports.
IMAGE_SITE_DIRS = ("/usr/local/lib/python3.12", "/usr/lib/python3.12", "/usr/lib/python3/dist-packages")
# Library directories the serve stack searches (image LD_LIBRARY_PATH and
# ld.so.conf): nothing may be added there either.
IMAGE_LIBRARY_DIRS = ("/usr/local/cuda", "/usr/local/cuda-13.0", "/usr/local/nvidia")
# Paths outside the base image's file set: d153 additions, build scratch
# and what a container runtime binds or creates at build time.
PRISTINE_EXCLUDES = (
    "/proc", "/sys", "/dev", "/run", "/tmp", "/var/tmp", "/.singularity.d",
    "/opt/task-tools", "/opt/locks", "/opt/d153", "/opt/d153-build", "/opt/venvs", "/opt/assets",
    "/opt/bootstrap", "/opt/cuda-work", "/opt/python313", "/opt/bridge", "/opt/DeepEP", "/opt/rdma-core", "/opt/rl",
    "/opt/nemotron-source.tar.gz", "/opt/notices", "/opt/build-authority.json", "/workspace",
    "/etc/hosts", "/etc/hostname", "/etc/resolv.conf", "/etc/mtab",
)
# Base image files that the additions may change: package manager state
# and caches, the dynamic linker cache (rebuilt by dpkg triggers, which
# also index the libraries apt adds), the root home used as build HOME.
ALLOWED_CHANGES = (
    "/var/lib/dpkg", "/var/lib/apt", "/var/cache", "/var/log", "/etc/ld.so.cache", "/root",
    "/var/lib/ucf", "/var/lib/systemd/deb-systemd-helper-enabled", "/etc/alternatives",
    "/var/lib/dpkg/alternatives",
    "/etc/mailcap",  # rewritten by the mailcap package's dpkg trigger when a package adds MIME entries
)
# Libraries the additions may add to the system library directories: the
# packages of bootstrap.json apt (at its snapshot) and why each is there.
# Work's system packages of the v1 recipe that this base lacks include
# librdmacm-dev and rsync, which bring the libraries below; no other step
# adds a library there (the v2 image build and the v3 stage build 418311,
# 2026-11-05, both reported exactly these eight paths, read again from the
# snapshot's .deb files). The guard accepts each only when the apt step's
# record names its package as added; any other added library fails the guard.
# None is on a path the serve stack loads (the live probe compares the
# libraries vLLM maps with the base image's).
EXPECTED_LIBRARY_PACKAGES = {
    "librdmacm-dev": "requested by bootstrap.json apt, one of the v1 recipe's RDMA development packages (the "
                     "base ships the other, libibverbs-dev); its librdmacm.so is the link name of librdmacm1's library",
    "librdmacm1": "librdmacm-dev's dependency: librdmacm.so.1, and rsocket/librspreload.so, a library loaded "
                  "only through LD_PRELOAD, which nothing in the image or the task sets",
    "libpopt0": "rsync's dependency (rsync is requested by bootstrap.json apt): its option parser library",
}
EXPECTED_LIBRARIES = {
    "/usr/lib/x86_64-linux-gnu/librdmacm.so": "librdmacm-dev",
    "/usr/lib/x86_64-linux-gnu/librdmacm.so.1": "librdmacm1",
    "/usr/lib/x86_64-linux-gnu/librdmacm.so.1.3.39.0": "librdmacm1",
    "/usr/lib/x86_64-linux-gnu/rsocket/librspreload.so": "librdmacm1",
    "/usr/lib/x86_64-linux-gnu/rsocket/librspreload.so.1": "librdmacm1",
    "/usr/lib/x86_64-linux-gnu/rsocket/librspreload.so.1.0.0": "librdmacm1",
    "/usr/lib/x86_64-linux-gnu/libpopt.so.0": "libpopt0",
    "/usr/lib/x86_64-linux-gnu/libpopt.so.0.0.1": "libpopt0",
}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ARCHIVE_MTIME = 1784726171  # the cutoff T, 2026-07-22T13:16:11Z


class BuildError(RuntimeError):
    """A pinned input or an image invariant does not hold; the build stops."""


# =============================================================================
# Helpers
# =============================================================================


def log(message: str) -> None:
    print(f"[d153 build {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {message}", file=sys.stderr, flush=True)


def call(args, cwd=None, env=None, check=True, **kwargs):
    args = [str(a) for a in args]
    log("$ " + " ".join(shlex.quote(a) for a in args))
    return subprocess.run(args, cwd=cwd, env=env, check=check, **kwargs)


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_json(path):
    path = Path(path)
    data = path.read_bytes()
    if path.suffix == ".gz":
        data = gzip.decompress(data)
    return json.loads(data)


def write_json(path, value, *, compress: bool = False) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(value, indent=1, sort_keys=True) + "\n").encode()
    if compress:
        data = gzip.compress(data, mtime=0)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return path


def tools_dir() -> Path:
    """The directory of this file: ``/opt/task-tools`` in the image,
    ``environment/tools`` on the operator host (same files)."""
    return HERE


def config_path(name: str) -> Path:
    """A build context file that the image copies beside this file
    (``/opt/task-tools/<name>``) and the repo keeps in ``environment/``."""
    return HERE / name if (HERE / name).is_file() else HERE.parent / name


def env_root() -> Path:
    """The build context: ``environment/`` on the host."""
    return HERE.parent


def load_sources(path=None) -> dict:
    path = Path(path) if path else config_path("sources.json")
    sources = json.loads(path.read_text())
    if sources.get("format") != 2:
        raise BuildError(f"{path}: sources format 2 expected")
    return sources


def load_bootstrap(path=None) -> dict:
    path = Path(path) if path else config_path("bootstrap.json")
    data = json.loads(path.read_text())
    if data.get("format") != 2:
        raise BuildError(f"{path}: bootstrap format 2 expected")
    return data


def locks_dir() -> Path:
    """``/opt/locks`` in the image (``/opt/task-tools/..``), ``environment/locks`` on the host."""
    return HERE.parent / "locks"


def build_env(**extra) -> dict:
    """The environment of build commands: the image's, with uv's and pip's
    caches in the scratch directory (the image sets UV_CACHE_DIR to a
    directory of its own, which must stay unchanged) and every index or
    constraint variable removed (inputs come from pinned URLs only)."""
    env = dict(os.environ)
    env.update({
        "UV_CACHE_DIR": str(SCRATCH / "uv-cache"),
        "UV_PYTHON_INSTALL_DIR": str(SCRATCH / "uv-python"),
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_NO_CONFIG": "1",
        "PIP_NO_CACHE_DIR": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "HOME": "/root",
    })
    for key in ("UV_INDEX_STRATEGY", "UV_EXTRA_INDEX_URL", "UV_INDEX_URL", "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL",
                "UV_BUILD_CONSTRAINT", "UV_CONSTRAINT", "PIP_CONSTRAINT"):
        env.pop(key, None)
    env.update({k: str(v) for k, v in extra.items()})
    return env


def download(url: str, target: Path, *, sha256: str | None = None, size: int | None = None,
             md5: str | None = None, status: int = 200, attempts: int = 4) -> Path:
    """Fetch ``url`` into ``target`` and check it (sha256, size, md5); a
    recorded non 200 status (a GitHub raw 404) is a response like another."""
    target = Path(target)
    if target.is_file() and (size is None or target.stat().st_size == size) and \
            (sha256 is None or sha256_file(target) == sha256) and md5 is None:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    got = None
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "d153-image-build"})
            try:
                with urllib.request.urlopen(request, timeout=300) as response, open(tmp, "wb") as out:
                    shutil.copyfileobj(response, out, 1 << 20)
                    got = response.status
            except urllib.error.HTTPError as error:
                tmp.write_bytes(error.read())
                got = error.code
            if got == status:
                break
        except OSError as error:
            if attempt == attempts - 1:
                raise BuildError(f"download of {url} failed: {error}") from None
        time.sleep(2 * (attempt + 1))
    if got != status:
        tmp.unlink(missing_ok=True)
        raise BuildError(f"{url}: status {got}, pinned {status}")
    if size is not None and tmp.stat().st_size != size:
        tmp.unlink()
        raise BuildError(f"{url}: size differs from the pin")
    if sha256 is not None and sha256_file(tmp) != sha256:
        tmp.unlink()
        raise BuildError(f"{url}: sha256 differs from the pin")
    if md5 is not None and hashlib.md5(tmp.read_bytes()).hexdigest() != md5:
        tmp.unlink()
        raise BuildError(f"{url}: md5 differs from the pin")
    os.replace(tmp, target)
    return target


def safe_extract(archive: Path, dest: Path, *, strip: int = 0) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as source:
        for member in source.getmembers():
            parts = Path(member.name).parts
            if len(parts) <= strip:
                continue
            member.name = str(Path(*parts[strip:]))
            source.extract(member, dest, filter="data")


def tree_files_digest(root: Path) -> str:
    """Content identity of a source tree, independent of how it was packed:
    sha256 over sorted (relative path, executable bit, sha256 or link)."""
    digest = hashlib.sha256()
    for path in sorted(Path(root).rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            entry = [rel, "link", os.readlink(path)]
        elif path.is_file():
            entry = [rel, "x" if path.stat().st_mode & 0o111 else "-", sha256_file(path)]
        else:
            continue
        digest.update((json.dumps(entry, separators=(",", ":")) + "\n").encode())
    return digest.hexdigest()


def tree_digest(root: Path) -> str:
    """The authority digest of a complete tree (tests/integrity.py tree_digest)."""
    value = hashlib.sha256()
    root = Path(root)
    for p in [root, *sorted(root.rglob("*"))]:
        st = p.lstat()
        entry = [str(p.relative_to(root)), st.st_mode & 0o7777, st.st_uid, st.st_gid]
        if p.is_symlink():
            entry += ["link", os.readlink(p)]
        elif p.is_dir():
            entry += ["dir"]
        elif p.is_file():
            entry += ["file", sha256_file(p)]
        else:
            raise BuildError("Unexpected special file in a fixed tree: " + str(p))
        value.update((json.dumps(entry, separators=(",", ":")) + "\n").encode())
    return value.hexdigest()


# =============================================================================
# Clean build context: no bytecode is copied into the image
# =============================================================================

# What environment/.dockerignore must hold (podman and docker honor it);
# apptainer-def applies the same patterns as a refusal, because Apptainer
# %files cannot exclude anything.
BYTECODE_PATTERNS = ("**/__pycache__", "**/*.pyc", "**/*.pyo")


def dockerignore_patterns(context: Path) -> list[str]:
    """The patterns of ``context/.dockerignore`` (comments and blank lines
    dropped); exceptions (``!``) are refused, this repo does not use them."""
    path = Path(context) / ".dockerignore"
    if not path.is_file():
        return []
    patterns = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("!"):
            raise BuildError(f"{path}: exception patterns are not supported: {line}")
        patterns.append(line)
    return patterns


def _ignore_regex(pattern: str):
    parts = pattern.strip("/").split("/")
    out = ""
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        if part == "**":
            out += ".*" if last else "(?:[^/]+/)*"
            continue
        out += "".join("[^/]*" if ch == "*" else "[^/]" if ch == "?" else re.escape(ch) for ch in part)
        out += "" if last else "/"
    return re.compile(out + r"\Z")


def ignored_paths(context: Path, sources, patterns) -> list[str]:
    """Context relative paths below the COPY ``sources`` that ``patterns``
    exclude (a directory that matches is reported once, not its files)."""
    context = Path(context)
    regexes = [_ignore_regex(p) for p in patterns]
    found = []

    def hit(rel: str) -> bool:
        return any(r.match(rel) for r in regexes)

    for src in sources:
        top = context / src.rstrip("/")
        if not top.exists() and not top.is_symlink():
            continue
        rel_top = top.relative_to(context).as_posix()
        if hit(rel_top):
            found.append(rel_top)
            continue
        if not top.is_dir() or top.is_symlink():
            continue
        for current, dirs, files in os.walk(top):
            base = Path(current).relative_to(context).as_posix()
            for name in sorted(dirs):
                if hit(f"{base}/{name}"):
                    found.append(f"{base}/{name}")
            dirs[:] = sorted(d for d in dirs if not hit(f"{base}/{d}"))
            found += [f"{base}/{name}" for name in sorted(files) if hit(f"{base}/{name}")]
    return sorted(set(found))


def bytecode_paths(roots) -> list[str]:
    """``__pycache__`` directories and ``.pyc`` or ``.pyo`` files below ``roots``
    (links are not followed)."""
    found = []
    for root in roots:
        root = Path(root)
        if not root.is_dir() or root.is_symlink():
            continue
        for current, dirs, files in os.walk(root):
            found += [os.path.join(current, d) for d in dirs if d == "__pycache__"]
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            found += [os.path.join(current, f) for f in files if f.endswith((".pyc", ".pyo"))]
    return sorted(found)


def bytecode_entries(roots) -> set[str]:
    """Every ``__pycache__`` directory and every ``.pyc`` or ``.pyo`` file
    below ``roots``, those inside ``__pycache__`` included (links are not
    followed): what a step adds to a tree that already holds bytecode, such
    as the image's own site directories, is the difference of two calls."""
    found: set[str] = set()
    for root in roots:
        root = Path(root)
        if not root.is_dir() or root.is_symlink():
            continue
        for current, dirs, files in os.walk(root):
            found.update(os.path.join(current, d) for d in dirs if d == "__pycache__")
            found.update(os.path.join(current, f) for f in files if f.endswith((".pyc", ".pyo")))
    return found


# =============================================================================
# ELF symbol versions (what a compiled module needs from the image's libraries)
# =============================================================================

SHT_GNU_VERDEF = 0x6FFFFFFD
SHT_GNU_VERNEED = 0x6FFFFFFE


def _elf_sections(data: bytes) -> list[tuple]:
    import struct

    if data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        raise BuildError("not a little endian ELF64 file")
    shoff, = struct.unpack_from("<Q", data, 0x28)
    shentsize, shnum = struct.unpack_from("<HH", data, 0x3A)
    return [struct.unpack_from("<IIQQQQIIQQ", data, shoff + i * shentsize) for i in range(shnum)]


def _cstr(data: bytes, offset: int) -> str:
    return data[offset:data.index(b"\0", offset)].decode()


def elf_versions(path) -> dict:
    """``{"needed": {library: [version, ...]}, "defined": [version, ...]}``
    from the ``.gnu.version_r`` and ``.gnu.version_d`` sections."""
    import struct

    data = Path(path).read_bytes()
    sections = _elf_sections(data)
    needed: dict[str, list[str]] = {}
    defined: list[str] = []
    for _name, kind, _flags, _addr, offset, _size, link, info, _align, _entsize in sections:
        if kind not in (SHT_GNU_VERNEED, SHT_GNU_VERDEF):
            continue
        strtab = sections[link][4]
        at = offset
        for _ in range(info):
            if kind == SHT_GNU_VERNEED:
                _ver, count, file_off, aux, nxt = struct.unpack_from("<HHIII", data, at)
                names, a = [], at + aux
                for _ in range(count):
                    _hash, _vflags, _other, name_off, anext = struct.unpack_from("<IHHII", data, a)
                    names.append(_cstr(data, strtab + name_off))
                    a += anext
                needed.setdefault(_cstr(data, strtab + file_off), []).extend(names)
            else:
                _ver, vflags, _ndx, count, _hash, aux, nxt = struct.unpack_from("<HHHHIII", data, at)
                if count and not vflags & 1:  # skip the file's own base name entry
                    name_off, = struct.unpack_from("<I", data, at + aux)
                    defined.append(_cstr(data, strtab + name_off))
            if not nxt:
                break
            at += nxt
    return {"needed": {k: sorted(set(v)) for k, v in sorted(needed.items())}, "defined": sorted(set(defined))}


# The image libraries a compiled module may need versions from.
SYSTEM_LIBRARY_DIRS = ("/lib/x86_64-linux-gnu", "/usr/lib/x86_64-linux-gnu", "/lib64")


def elf_compat_problems(path, library_dirs=SYSTEM_LIBRARY_DIRS) -> list[str]:
    """Versions ``path`` needs that the image's own copy of the library does
    not define (libraries not found in ``library_dirs`` are left to the
    import check: they come from a wheel, such as CUPTI)."""
    problems = []
    for library, versions in elf_versions(path)["needed"].items():
        found = next((Path(d) / library for d in library_dirs if (Path(d) / library).exists()), None)
        if found is None:
            continue
        have = set(elf_versions(Path(os.path.realpath(found)))["defined"])
        missing = [v for v in versions if v not in have and v != library]
        if missing:
            problems.append(f"{library}: {', '.join(missing)} not defined by {os.path.realpath(found)}")
    return problems


# =============================================================================
# Image file manifest (pristine, guard)
# =============================================================================


STAGE_BUILD_ENV = "D153_STAGE_BUILD"  # set by apptainer-def when it runs a subset of the steps
GUARD_REPORT_ENV = "D153_GUARD_REPORT_ONLY"  # stage builds only: report guard findings, do not stop
STAGED_PREFIX = "/.d153-files-"  # COPY sources staged by an Apptainer definition (apptainer-def)
# Image files that Apptainer covers during %post with a session copy of the
# host's file (measured with Apptainer 1.5.3: a %post write and the staged
# %post copy of a COPY both build without an error, but neither reaches the
# image, whose file stays empty). apptainer-def copies a COPY
# to one of them by %files, which writes the image's own file; no step reads
# or writes them (pristine and guard leave them out), so copying them first
# has the effect of the COPY at its position.
RUNTIME_BOUND_FILES = ("/etc/hosts",)


def _under(path: str, prefixes) -> bool:
    return any(path == p or path.startswith(p.rstrip("/") + "/") for p in prefixes)


def _excluded(path: str, excludes) -> bool:
    return _under(path, excludes) or path.startswith(STAGED_PREFIX)


def walk_image(root: str = "/", excludes=PRISTINE_EXCLUDES, *, hash_files: bool = True) -> dict:
    """``{path: [kind, mode, size, sha256 or link target]}`` for every entry
    of the root filesystem outside ``excludes``; does not follow links and
    stays on the root's file system entries (no /proc and friends)."""
    entries: dict[str, list] = {}
    root_dev = os.lstat(root).st_dev
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            listing = list(os.scandir(current))
        except (PermissionError, FileNotFoundError):
            continue
        for item in listing:
            path = item.path if current != "/" else "/" + item.name
            if _excluded(path, excludes):
                continue
            st = item.stat(follow_symlinks=False)
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISLNK(st.st_mode):
                entries[path] = ["link", mode, 0, os.readlink(path)]
            elif stat.S_ISDIR(st.st_mode) and st.st_dev != root_dev:
                entries[path] = ["mount", mode, 0, ""]  # a runtime bind, not image content
            elif stat.S_ISDIR(st.st_mode):
                entries[path] = ["dir", mode, 0, ""]
                stack.append(path)
            elif stat.S_ISREG(st.st_mode):
                entries[path] = ["file", mode, st.st_size, sha256_file(path) if hash_files else ""]
            else:
                entries[path] = ["special", mode, 0, ""]
    return entries


def compare_manifests(before: dict, after: dict, *, allowed=ALLOWED_CHANGES, protected_add=None,
                      expected_libraries=None) -> dict:
    """What the additions did to the base image: changed or removed base
    entries outside ``allowed`` are violations, so are additions below the
    protected directories; additions to other library directories are
    listed (they cannot change what the serve stack loads, which the M1
    loaded library check confirms), and one that ``expected_libraries``
    (``{path: package}``, default ``EXPECTED_LIBRARIES``) does not name is a
    violation too."""
    protected_add = tuple(protected_add if protected_add is not None else IMAGE_SITE_DIRS + IMAGE_LIBRARY_DIRS)
    expected_libraries = EXPECTED_LIBRARIES if expected_libraries is None else expected_libraries
    changed, removed, allowed_hits, added_protected, added_libs = [], [], 0, [], []
    for path, entry in before.items():
        now = after.get(path)
        if now == entry:
            continue
        if entry[0] == "dir" and now is not None and now[0] == "dir" and now[1] == entry[1]:
            continue
        if _under(path, allowed):
            allowed_hits += 1
            continue
        (removed if now is None else changed).append(path)
    added = sorted(set(after) - set(before))
    for path in added:
        if _under(path, protected_add):
            added_protected.append(path)
        elif re.search(r"/lib[^/]*\.so(\.[0-9]+)*$", path) and _under(
                path, ("/usr/lib/x86_64-linux-gnu", "/lib/x86_64-linux-gnu", "/usr/lib", "/lib", "/usr/local/lib")):
            added_libs.append(path)
    unexpected = [p for p in added_libs if p not in expected_libraries]
    return {"changed": sorted(changed), "removed": sorted(removed), "allowed_changes": allowed_hits,
            "added": len(added), "added_protected": added_protected, "added_libraries": added_libs,
            "expected_libraries": {p: expected_libraries[p] for p in added_libs if p in expected_libraries},
            "unexpected_libraries": unexpected,
            "ok": not changed and not removed and not added_protected and not unexpected}


def expected_library_additions(apt_record: Path | None = None) -> dict:
    """``EXPECTED_LIBRARIES`` whose package the apt step's record
    (``apt.json`` ``added``) names as added by this build."""
    path = Path(apt_record or IMAGE_RECORD / "apt.json")
    added = {name.split(":")[0] for name in read_json(path).get("added", {})} if path.is_file() else set()
    return {p: pkg for p, pkg in EXPECTED_LIBRARIES.items() if pkg in added}


def step_pristine(args) -> int:
    """Record the base image's files before any change (first step)."""
    started = time.monotonic()
    entries = walk_image()
    files = sum(1 for e in entries.values() if e[0] == "file")
    record = {"format": 1, "base": load_sources()["images"]["serve_base"]["ref"], "excludes": list(PRISTINE_EXCLUDES),
              "entries": entries}
    write_json(IMAGE_RECORD / "pristine.json.gz", record, compress=True)
    log(f"pristine: {len(entries)} entries, {files} files, {time.monotonic() - started:.0f}s")
    return 0


def step_guard(args) -> int:
    """The base image's files are unchanged by everything added on top."""
    pristine = read_json(IMAGE_RECORD / "pristine.json.gz")
    now = walk_image()
    report = compare_manifests(pristine["entries"], now, expected_libraries=expected_library_additions())
    report["checked"] = len(pristine["entries"])
    write_json(IMAGE_RECORD / "guard.json", report)
    log(f"guard: ok={report['ok']} changed={len(report['changed'])} removed={len(report['removed'])} "
        f"added={report['added']} added_protected={len(report['added_protected'])} "
        f"added_libraries={len(report['added_libraries'])} unexpected_libraries={len(report['unexpected_libraries'])}")
    for key in ("changed", "removed", "added_protected", "added_libraries"):
        for path in report[key][:50]:
            package = report["expected_libraries"].get(path) if key == "added_libraries" else None
            log(f"guard: {key} {path}" + (f" (expected: {package})" if package else ""))
    for path in report["unexpected_libraries"][:50]:
        log(f"guard: unexpected_libraries {path}")
    if not report["ok"] and os.environ.get(GUARD_REPORT_ENV) == "1" and os.environ.get(STAGE_BUILD_ENV) == "1":
        log("guard: report only in this stage build (" + GUARD_REPORT_ENV + "=1); the image build refuses this")
        return 0
    if not report["ok"]:
        raise BuildError("the additions changed files of the pinned serve base image: "
                         + json.dumps({k: report[k][:20]
                                       for k in ("changed", "removed", "added_protected", "unexpected_libraries")}))
    return 0


# =============================================================================
# System packages (apt) on top of the image, every image package held
# =============================================================================


APT_LISTS = Path("/var/lib/apt/lists")


def dpkg_versions() -> dict:
    out = subprocess.run(["dpkg-query", "-W", "-f", "${Package}:${Architecture}\t${Version}\t${db:Status-Abbrev}\n"],
                         capture_output=True, text=True, check=True).stdout
    versions = {}
    for line in out.splitlines():
        name, version, status = line.split("\t")
        if status.startswith("ii"):
            versions[name] = version
    return versions


def apt_sources(cfg: dict) -> str:
    lines = []
    for source in cfg["sources"]:
        options = " ".join(f"{k}={v}" for k, v in sorted(source.get("options", {}).items()))
        lines.append(f"deb [{options}] {source['uri']} {source['suite']} {' '.join(source['components'])}"
                     if options else f"deb {source['uri']} {source['suite']} {' '.join(source['components'])}")
    return "\n".join(lines) + "\n"


# apt-get update only warns when an index cannot be fetched ("Some index files
# failed to download. They have been ignored") and exits 0; the install then
# fails later with "Unable to locate package" (seen 2026-11-05 when the
# snapshot mirror answered 502 and 503). The apt step checks instead that
# every configured index is in the lists directory after the update and stops
# there, naming the mirror. The suffixes are the compressions apt may keep a
# list in.
APT_QUOTED = set("\\|{}[]<>\"^~_=!@#$%^&*")
APT_LIST_SUFFIXES = ("", ".gz", ".xz", ".lz4", ".zst", ".bz2", ".lzma")
APT_REPORT_LINES = 20


def apt_list_name(uri: str, *parts: str) -> str:
    """The file name apt-get update gives the index ``uri/parts`` in the lists
    directory (apt's URItoFileName): the URI without its scheme and
    credentials, the characters apt quotes as %xx, every '/' as '_'."""
    parsed = urllib.parse.urlsplit("/".join([uri.rstrip("/"), *parts]))
    host = parsed.hostname or ""
    if parsed.port is not None:
        host += f":{parsed.port}"
    text = host + parsed.path
    quoted = "".join(f"%{ord(c):02x}" if c in APT_QUOTED or ord(c) <= 0x20 or ord(c) >= 0x7F else c for c in text)
    return quoted.replace("/", "_")


def apt_architecture() -> str:
    return subprocess.run(["dpkg", "--print-architecture"], capture_output=True, text=True,
                          check=True).stdout.strip()


def apt_indexes(cfg: dict, arch: str) -> list[dict]:
    """Every index apt-get update must leave for the configured sources: each
    suite's release file (InRelease, or Release) and its Packages list per
    component for the native architecture, as {mirror, suite, index, names}."""
    out = []
    for source in cfg["sources"]:
        uri, suite = source["uri"], source["suite"]
        out.append({"mirror": uri, "suite": suite, "index": "InRelease",
                    "names": [apt_list_name(uri, "dists", suite, name) for name in ("InRelease", "Release")]})
        for component in source["components"]:
            out.append({"mirror": uri, "suite": suite, "index": f"{component}/binary-{arch}/Packages",
                        "names": [apt_list_name(uri, "dists", suite, component, f"binary-{arch}", "Packages")]})
    return out


def apt_errors(output: str) -> list[str]:
    """apt's own words for what it could not do: its Err lines with the
    status line under each, its E: lines and its W: lines that name a
    failed fetch."""
    lines, keep = [], False
    for line in output.splitlines():
        if line.startswith("Err:"):
            lines.append(line.strip())
            keep = True
        elif keep and line.startswith(" "):
            lines.append(line.strip())
        else:
            keep = False
            if line.startswith(("E:", "W: Failed to fetch", "W: Some index files failed")):
                lines.append(line.strip())
    return lines[:APT_REPORT_LINES]


def apt_update(options: list, env: dict, cfg: dict) -> None:
    """``apt-get update`` that stops the build, naming the mirror, when the
    update fails or leaves any configured index missing (the note above
    APT_QUOTED); Acquire::Retries in ``options`` still retries each fetch."""
    expected = apt_indexes(cfg, apt_architecture())
    APT_LISTS.mkdir(parents=True, exist_ok=True)
    # Lists of these sources left by anything before are not this update's.
    stale = {name + suffix for item in expected for name in item["names"] for suffix in APT_LIST_SUFFIXES}
    for path in APT_LISTS.iterdir():
        if path.name in stale and path.is_file():
            path.unlink()
    result = call(["apt-get", *options, "update"], env=env, check=False, stdout=subprocess.PIPE,
                  stderr=subprocess.STDOUT, text=True)
    output = result.stdout or ""
    sys.stderr.write(output)
    sys.stderr.flush()
    present = {path.name for path in APT_LISTS.iterdir() if path.is_file()}
    missing = [item for item in expected
               if not any(name + suffix in present for name in item["names"] for suffix in APT_LIST_SUFFIXES)]
    if not missing and result.returncode == 0:
        return
    mirrors = {}
    for item in missing:
        mirrors.setdefault(item["mirror"], []).append(f"{item['suite']} {item['index']}")
    said = apt_errors(output)
    detail = "; ".join(f"{mirror} is unreachable or incomplete: {len(found)} of its "
                       f"{sum(1 for i in expected if i['mirror'] == mirror)} indexes missing ({', '.join(found)})"
                       for mirror, found in sorted(mirrors.items()))
    raise BuildError("apt-get update " + (f"exited {result.returncode}" if result.returncode else "did not fetch")
                     + (f": {detail}" if detail else "")
                     + (f"; apt said: {' | '.join(said)}" if said else "")
                     + "; the build stops here instead of failing at the install with 'Unable to locate "
                       "package'. Build again once the mirror answers.")


def step_apt(args) -> int:
    cfg = load_bootstrap()["apt"]
    work = SCRATCH / "apt"
    (work / "parts").mkdir(parents=True, exist_ok=True)
    (work / "sources.list").write_text(apt_sources(cfg))
    before = dpkg_versions()
    held = sorted(name.split(":")[0] for name in before)
    # Only what the image lacks is requested: a named package that is
    # installed would be upgraded to the snapshot's version.
    present = [p for p in cfg["packages"] if p in held]
    wanted = [p for p in cfg["packages"] if p not in held]
    call(["apt-mark", "hold", *held], stdout=subprocess.DEVNULL)
    options = ["-o", f"Dir::Etc::SourceList={work / 'sources.list'}", "-o", f"Dir::Etc::SourceParts={work / 'parts'}",
               "-o", "APT::Sandbox::User=root", "-o", "Acquire::Check-Valid-Until=false",
               "-o", "Acquire::Retries=4", "-o", "APT::Get::Always-Include-Phased-Updates=false"]
    env = build_env(DEBIAN_FRONTEND="noninteractive")
    try:
        apt_update(options, env, cfg)
        if wanted:
            call(["apt-get", *options, "install", "-y", "--no-install-recommends", *wanted], env=env)
    finally:
        call(["apt-mark", "unhold", *held], stdout=subprocess.DEVNULL)
    after = dpkg_versions()
    moved = {name: (before[name], after.get(name)) for name in before if after.get(name) != before[name]}
    if moved:
        raise BuildError(f"apt changed packages of the serve base image: {moved}")
    added = {name: after[name] for name in sorted(set(after) - set(before))}
    for locale in cfg.get("locales", []):
        name, charset = locale.split(".")
        call(["localedef", "-i", name, "-f", charset, locale])
    call(["apt-get", *options, "clean"], env=env)
    shutil.rmtree(APT_LISTS, ignore_errors=True)
    (APT_LISTS / "partial").mkdir(parents=True, exist_ok=True)
    write_json(IMAGE_RECORD / "apt.json", {"snapshot": cfg["snapshot"], "requested": wanted, "present": present,
                                           "added": added})
    log(f"apt: {len(added)} packages added, none of the image's {len(before)} changed")
    return 0


# =============================================================================
# Python environments
# =============================================================================


def requirement_lines(path: Path) -> list[dict]:
    """Parse a hash locked requirements file of ``name @ url --hash=sha256:H``
    lines (comments and blank lines ignored). The file name, and so the
    version, is the URL's last segment percent decoded: the PyTorch index
    spells a local version's ``+`` as ``%2B`` (``torch-2.11.0%2Bcu130``),
    and the installed distribution says ``2.11.0+cu130``."""
    items = []
    for raw in Path(path).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9._-]+) @ (https://\S+) --hash=sha256:([0-9a-f]{64})", line)
        if not match:
            raise BuildError(f"{path}: not a pinned line: {line!r}")
        name, url, digest = match.groups()
        filename = urllib.parse.unquote(url.rsplit("/", 1)[1])
        items.append({"name": name, "url": url, "sha256": digest, "filename": filename,
                      "version": wheel_version(filename) or sdist_version(filename, name)})
    return items


def wheel_version(filename: str) -> str | None:
    if not filename.endswith(".whl"):
        return None
    return filename[:-4].split("-")[1]


def sdist_version(filename: str, name: str) -> str | None:
    stem = re.sub(r"\.(tar\.gz|zip)$", "", filename)
    prefix = re.sub(r"[-_.]+", "_", name).lower() + "-"
    norm = re.sub(r"[-_.]+", "_", stem.rsplit("-", 1)[0]).lower() + "-"
    return stem.rsplit("-", 1)[1] if norm == prefix else None


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def venv_distributions(python: str) -> dict:
    """``{normalized name: version}`` of the distributions an interpreter sees."""
    code = ("import importlib.metadata as m, json; "
            "print(json.dumps({d.metadata['Name']: d.version for d in m.distributions()}))")
    out = subprocess.run([python, "-I", "-B", "-c", code], capture_output=True, text=True, check=True,
                         env=build_env()).stdout
    return {normalize(k): v for k, v in json.loads(out).items()}


def install_locked(python: str, lock: Path, *, extra=(), only_binary: bool = True) -> list[dict]:
    """Install exactly the files a hash locked requirements file names."""
    items = requirement_lines(lock)
    argv = [UV, "pip", "install", "--python", python, "--no-deps", "--require-hashes", "--link-mode", "copy",
            "-r", lock, *extra]
    if only_binary and all(i["filename"].endswith(".whl") for i in items):
        argv.append("--only-binary=:all:")
    call(argv, env=build_env())
    return items


def check_installed(python: str, items: list[dict], *, extra_names=()) -> None:
    have = venv_distributions(python)
    want = {normalize(i["name"]): i["version"] for i in items}
    for name in extra_names:
        want[normalize(name)] = have.get(normalize(name), "?")
    missing = {n: v for n, v in want.items() if have.get(n) != v}
    extra = sorted(set(have) - set(want))
    if missing or extra:
        raise BuildError(f"{python}: installed distributions differ from the lock: missing {missing} extra {extra}")


def step_bootstrap(args) -> int:
    """``/opt/bootstrap/bin/uv`` from the pinned uv wheel (no interpreter of
    the image runs: the image's ``venv`` plus ``ensurepip`` would write
    bytecode into its own dist-packages)."""
    cfg = load_bootstrap()["bootstrap"]
    wheel_pin = next(w for w in cfg["wheels"] if w["name"] == "uv")
    wheel = download(wheel_pin["url"], SCRATCH / Path(wheel_pin["url"]).name, sha256=wheel_pin["sha256"])
    uv_from_wheel(wheel, cfg["uv_version"], BOOTSTRAP / "bin", names=("uv", "uvx"))
    return 0


def fetch_nel_source(cfg: dict, dest: Path) -> Path:
    archive = download(cfg["archive_url"], SCRATCH / "nel-src.tar.gz")
    if dest.exists():
        shutil.rmtree(dest)
    safe_extract(archive, dest, strip=1)
    got = tree_files_digest(dest)
    if got != cfg["tree_sha256"]:
        raise BuildError(f"NeMo Evaluator source tree {got} differs from the pinned commit's {cfg['tree_sha256']}")
    return dest


def step_nel(args) -> int:
    sources = load_sources()
    cfg = sources["nel"]
    src = fetch_nel_source(cfg, SCRATCH / "nel-src")
    # The wheel is built offline from the verified tree with the pinned
    # build backend (hatchling and its closure, by sha256).
    builder = SCRATCH / "nel-build-venv"
    call([UV, "venv", "--python", IMAGE_PYTHON, builder], env=build_env())
    breq = SCRATCH / "nel-build.txt"
    breq.write_text("".join(f"{w['name']} @ {w['url']} --hash=sha256:{w['sha256']}\n" for w in cfg["build_requires"]))
    install_locked(str(builder / "bin" / "python"), breq)
    wheels = SCRATCH / "nel-wheel"
    shutil.rmtree(wheels, ignore_errors=True)
    call([UV, "build", "--wheel", "--no-build-isolation", "--python", builder / "bin" / "python", "--out-dir", wheels,
          src], env=build_env(SOURCE_DATE_EPOCH=str(ARCHIVE_MTIME)))
    built = sorted(wheels.glob("nemo_evaluator-*.whl"))
    if len(built) != 1:
        raise BuildError(f"expected one NeMo Evaluator wheel, found {built}")
    venv = VENVS / "nel"
    call([UV, "venv", "--python", IMAGE_PYTHON, venv], env=build_env())
    python = str(venv / "bin" / "python")
    items = install_locked(python, locks_dir() / "nel-judge.txt")
    harbor = next(i for i in items if normalize(i["name"]) == "harbor")
    if harbor["sha256"] != sources["harbor"]["sha256"] or harbor["url"] != sources["harbor"]["url"]:
        raise BuildError("nel-judge.txt names another Harbor wheel than sources.json")
    # --no-installer-metadata: for a local wheel uv writes uv_cache.json with
    # the wheel file's ctime (the build time, not settable) into the
    # dist-info and lists it in RECORD, so /opt/venvs/nel, a Judge authority
    # tree, would differ in every build and change the protocol identity.
    # The flag drops uv_cache.json, direct_url.json, INSTALLER and REQUESTED
    # of this one distribution; nothing reads them.
    call([UV, "pip", "install", "--python", python, "--no-deps", "--no-index", "--link-mode", "copy",
          "--no-installer-metadata", built[0]], env=build_env())
    check_installed(python, items, extra_names=["nemo-evaluator"])
    # The files the hooks run inside, hashed against nel-pins.json, exactly
    # as register.install() does before every shard.
    check = ("import json, sys; sys.path.insert(0, %r); from d153nel import register; "
             "r = register.verify_pins(%r); print(json.dumps({k: v.get('files') if isinstance(v, dict) else v "
             "for k, v in r.items()}))" % (str(tools_dir()), str(tools_dir() / "d153nel" / "nel-pins.json")))
    report = subprocess.run([python, "-I", "-B", "-c", check], capture_output=True, text=True, check=True,
                            env=build_env()).stdout
    pins = json.loads((tools_dir() / "d153nel" / "nel-pins.json").read_text())
    if pins["harbor"]["wheel_sha256"] != harbor["sha256"]:
        raise BuildError("the Harbor wheel sha256 differs from nel-pins.json")
    write_json(IMAGE_RECORD / "nel.json", {"source_tree_sha256": cfg["tree_sha256"], "commit": cfg["commit"],
                                           "wheel": built[0].name, "wheel_sha256": sha256_file(built[0]),
                                           "pins": json.loads(report), "distributions": len(items) + 1})
    log(f"nel: {len(items) + 1} distributions, pins {report.strip()}")
    return 0


def image_distributions(python: str = IMAGE_PYTHON) -> list[dict]:
    """Every distribution the image's interpreter sees, with the sha256 of
    its installed RECORD (which names the sha256 of every installed file)."""
    code = r"""
import hashlib, importlib.metadata as m, json, os, sys
rows = []
for d in m.distributions():
    base = str(d._path) if hasattr(d, "_path") else ""
    record = os.path.join(base, "RECORD")
    digest = hashlib.sha256(open(record, "rb").read()).hexdigest() if os.path.isfile(record) else ""
    rows.append({"name": d.metadata["Name"], "version": d.version, "record_sha256": digest,
                 "site": os.path.dirname(base)})
print(json.dumps(rows))
"""
    out = subprocess.run([python, "-I", "-B", "-c", code], capture_output=True, text=True, check=True,
                         env=build_env()).stdout
    rows = json.loads(out)
    return sorted(rows, key=lambda r: (normalize(r["name"]), r["version"], r["site"]))


def judge_serve_lock_text(rows: list[dict], header: dict) -> str:
    lines = [
        "# d153 judge-serve lock (DESIGN_v3 1.3, 2.4): every Python distribution of the pinned",
        "# vLLM 0.26.0 image, read from that image by `build.py lock judge-serve`. Nothing here is",
        "# installed: the task image is FROM that image, and `build.py judge-serve` refuses a base",
        "# whose distributions differ. Line: name==version sha256:<sha256 of the installed RECORD> <site>",
    ]
    for key in sorted(header):
        lines.append(f"# {key}: {header[key]}")
    for row in rows:
        lines.append(f"{normalize(row['name'])}=={row['version']} sha256:{row['record_sha256'] or '-'} {row['site']}")
    return "\n".join(lines) + "\n"


def parse_judge_serve_lock(path: Path) -> list[dict]:
    rows = []
    for raw in Path(path).read_text().splitlines():
        if not raw.strip() or raw.startswith("#"):
            continue
        match = re.fullmatch(r"([a-z0-9-]+(?:[a-z0-9.-]*)?)==(\S+) sha256:([0-9a-f]{64}|-) (/\S+)", raw)
        if not match:
            raise BuildError(f"{path}: bad line {raw!r}")
        name, version, digest, site = match.groups()
        rows.append({"name": name, "version": version, "record_sha256": "" if digest == "-" else digest, "site": site})
    return rows


def step_judge_serve(args) -> int:
    lock = parse_judge_serve_lock(locks_dir() / "judge-serve.txt")
    image = [{**r, "name": normalize(r["name"])} for r in image_distributions()]
    key = lambda r: (r["name"], r["version"], r["record_sha256"], r["site"])  # noqa: E731
    if sorted(map(key, image)) != sorted(map(key, lock)):
        diff = sorted(set(map(key, image)) ^ set(map(key, lock)))
        raise BuildError(f"the base image's distributions differ from judge-serve.txt: {diff[:20]}")
    vllm = [r for r in lock if r["name"] == "vllm"]
    if [r["version"] for r in vllm] != [load_sources()["images"]["serve_base"]["vllm_version"]]:
        raise BuildError(f"judge-serve.txt names vllm {vllm}")
    bin_dir = VENVS / "judge-serve" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, target in (("python", IMAGE_PYTHON), ("python3", IMAGE_PYTHON), ("vllm", "/usr/local/bin/vllm")):
        link = bin_dir / name
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(target)
    log(f"judge-serve: {len(lock)} distributions equal the lock; {bin_dir}/python -> {IMAGE_PYTHON}")
    return 0


def step_flash_serve(args) -> int:
    venv = VENVS / "flash-serve"
    call([UV, "venv", "--python", IMAGE_PYTHON, venv], env=build_env())
    python = str(venv / "bin" / "python")
    items = install_locked(python, locks_dir() / "flash-serve.txt", only_binary=False)
    check_installed(python, items)
    sglang = [i for i in items if normalize(i["name"]) == "sglang"]
    want = load_bootstrap()["flash_serve"]["sglang"]
    if [i["version"] for i in sglang] != [want]:
        raise BuildError(f"flash-serve.txt names sglang {sglang}, pinned {want}")
    log(f"flash-serve: {len(items)} distributions (sglang {want})")
    return 0


# =============================================================================
# d153 payloads: layers, verify mirror, library, mount points
# =============================================================================


def step_layers(args) -> int:
    sources = load_sources()
    pins = sources["layers"]
    doc_path = LAYERS_DIR / "layers.json"
    if sha256_file(doc_path) != pins["layers_json_sha256"]:
        raise BuildError("layers.json differs from sources.json")
    lock = locks_dir() / "oh-runtime.lock"
    doc = read_json(doc_path)
    if sha256_file(lock) != doc["lock_sha256"] or sha256_file(lock) != pins["oh_runtime_lock_sha256"]:
        raise BuildError("oh-runtime.lock differs from layers.json or sources.json")
    seen = {}
    for layer in doc["layers"]:
        for item in layer["artifacts"]:
            seen.setdefault(item["name"], item)
    for name, item in sorted(seen.items()):
        target = LAYERS_DIR / name
        if name == "l_agent.tar.gz":
            built = SCRATCH / "l_agent.tar.gz"
            if item["sha256"] != pins["l_agent_sha256"]:
                raise BuildError("layers.json names another l_agent.tar.gz than sources.json")
            if not built.is_file() or built.stat().st_size != item["size"] or sha256_file(built) != item["sha256"]:
                raise BuildError("the build stage's l_agent.tar.gz differs from layers.json")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(built), target)
        else:
            download(item["url"], target, sha256=item["sha256"], size=item["size"])
    os.chmod(LAYERS_DIR, 0o755)
    log(f"layers: {len(seen)} artifacts in {LAYERS_DIR}")
    return 0


def import_d153nel(name: str):
    sys.path.insert(0, str(tools_dir()))
    import importlib

    return importlib.import_module(f"d153nel.{name}")


def step_mirror(args) -> int:
    sources = load_sources()
    lock_path = locks_dir() / "verify-mirror.lock"
    if sha256_file(lock_path) != sources["mirror"]["lock_sha256"]:
        raise BuildError("verify-mirror.lock differs from sources.json")
    pymirror = import_d153nel("pymirror")
    lock = pymirror.check_lock(json.loads(lock_path.read_bytes()))
    total = 0
    for name, item in sorted(lock["files"].items()):
        download(item["url"], MIRROR_DIR / "files" / name, sha256=item["sha256"], size=item["size"])
        total += item["size"]
    for url, item in sorted(lock["ghraw"].items()):
        rel = pymirror.ghraw_relpath(url)
        download(f"https://{rel}", MIRROR_DIR / "ghraw" / rel, sha256=item["sha256"], size=item["size"],
                 status=item["status"])
    for rel, item in sorted(lock["python_downloads"].items()):
        download(item["url"], MIRROR_DIR / "python" / rel, sha256=item["sha256"], size=item["size"])
    shutil.copyfile(lock_path, MIRROR_DIR / pymirror.LOCK_NAME)
    if (len(lock["files"]), total) != (sources["mirror"]["files"], sources["mirror"]["bytes"]):
        raise BuildError("verify mirror file count or bytes differ from sources.json")
    log(f"mirror: {len(lock['files'])} files ({total} B), {len(lock['ghraw'])} GitHub raw responses")
    return 0


def judge_env_pins(sources: dict) -> dict:
    """``{relative path: sha256}`` of the Judge's protocol environment files,
    from the pins in ``sources.json``."""
    return {
        "runtime/layers.json": sources["layers"]["layers_json_sha256"],
        "locks/verify-mirror.lock": sources["mirror"]["lock_sha256"],
        "locks/judge-serve.txt": sources["locks"]["judge-serve.txt"],
        "locks/nel-judge.txt": sources["locks"]["nel-judge.txt"],
    }


def check_judge_env(sources: dict, root: Path | None = None) -> None:
    """The protocol environment files are regular files that equal their pins."""
    root = Path(root or JUDGE_ENV_ROOT)
    pins = judge_env_pins(sources)
    if set(pins) != set(JUDGE_ENV_FILES):
        raise BuildError("the Judge environment file list and its pins differ")
    for rel in JUDGE_ENV_FILES:
        path = root / rel
        if path.is_symlink() or not path.is_file():
            raise BuildError(f"{path} must be a regular file (the protocol identity refuses links)")
        if sha256_file(path) != pins[rel]:
            raise BuildError(f"{path} differs from its pin in sources.json")


def judge_run_record_mount_point(path: Path | None = None, mode: int | None = None) -> Path:
    """Create the Judge's run record bind target (``JUDGE_RUN_RECORD``):
    a real, empty directory of ``JUDGE_RUN_RECORD_MODE``. Only an empty
    directory is accepted (the image never carries a record), never a link
    or a file in its place. The Judge itself refuses this directory unless
    the operator's bind is mounted on it."""
    return empty_mount_point(path or JUDGE_RUN_RECORD, JUDGE_RUN_RECORD_MODE if mode is None else mode,
                             "the Judge's run record mount point", "the image carries no run record")


def v3_gates_mount_point(path: Path | None = None, mode: int | None = None) -> Path:
    """Create the launch guard's bind target (``V3_GATES_MOUNT``): an empty
    real directory. The image never carries a gate record; only the
    operator's Judge bind fills it."""
    return empty_mount_point(path or V3_GATES_MOUNT, V3_GATES_MODE if mode is None else mode,
                             "the version 3 launch guard's mount point", "the image carries no gate record")


def empty_mount_point(path: Path, mode: int, what: str, why: str) -> Path:
    """A real, empty directory of ``mode`` at ``path``, never a link or a file."""
    path = Path(path)
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise BuildError(f"{path} must be a real directory ({what})")
    path.mkdir(parents=True, exist_ok=True)
    if any(path.iterdir()):
        raise BuildError(f"{path} must stay an empty mount point ({why})")
    os.chmod(path, mode)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != mode:
        raise BuildError(f"{path} did not keep mode {mode:o}")
    return path


def step_d153(args) -> int:
    check_judge_env(load_sources())
    tools = tools_dir()
    nel_root = D153 / "nel"
    nel_root.mkdir(parents=True, exist_ok=True)
    link = nel_root / "d153nel"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(tools / "d153nel")
    # Staged GLM-5.3-Flash weights are bound here read only by the operator
    # (pinned revision, every file checked by preflight); never baked.
    FLASH_MOUNT.mkdir(parents=True, exist_ok=True)
    if any(FLASH_MOUNT.iterdir()):
        raise BuildError(f"{FLASH_MOUNT} must stay an empty mount point")
    os.chmod(FLASH_MOUNT, 0o755)
    os.chmod(FLASH_MOUNT.parent, 0o755)
    judge_run_record_mount_point()
    v3_gates_mount_point()
    policy = json.loads(config_path("data-policy.json").read_text())
    staged = [m for m in policy.get("models", []) if m.get("staged", {}).get("path") == str(FLASH_MOUNT)]
    if len(staged) != 1:
        raise BuildError("data-policy.json does not name the staged GLM-5.3-Flash mount point")
    for name in ("validate-candidate", "convert-lightning"):
        (tools / name).chmod(0o755)
        target = Path("/usr/local/bin") / name
        if target.is_symlink() or target.exists():
            target.unlink()
        target.symlink_to(tools / name)
    baked = bytecode_paths(COPY_ROOTS)
    if baked:
        raise BuildError(f"bytecode was copied into the image (clean the build context): {baked[:20]}")
    replay = check_web_replay_dir(WEB_REPLAY)
    write_json(IMAGE_RECORD / "web-replay.json", replay)
    log(f"d153: {link} -> {tools / 'd153nel'}, empty mount points {FLASH_MOUNT}, {JUDGE_RUN_RECORD} and "
        f"{V3_GATES_MOUNT}, "
        f"{len(JUDGE_ENV_FILES)} protocol environment files in {JUDGE_ENV_ROOT}, web replay "
        + (f"{len(replay['files'])} files" if replay["present"] else "absent (" + replay["allowed_by"] + ")"))
    return 0


def check_web_replay_dir(root: Path) -> dict:
    """The recorded web replays (environment/web-replay) in the image: a
    non empty tree of regular files and directories with its index
    (``WEB_REPLAY_INDEX``), every file listed with its sha256, the index
    checked by d153nel's pymirror when it knows the format. Absent only in a
    stage build that asked for it."""
    root = Path(root)
    if not root.is_dir() or root.is_symlink() or not any(root.iterdir()):
        if os.environ.get(ALLOW_MISSING_WEB_REPLAY_ENV) == "1" and os.environ.get(STAGE_BUILD_ENV) == "1":
            return {"present": False, "allowed_by": ALLOW_MISSING_WEB_REPLAY_ENV, "files": {}}
        raise BuildError(f"{root}: the recorded web replays are missing (environment/{WEB_REPLAY_CONTEXT}); "
                         "only a stage build may omit them")
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise BuildError(f"{path}: the web replay tree holds only regular files and directories")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = sha256_file(path)
    if WEB_REPLAY_INDEX not in files:
        raise BuildError(f"{root}: the web replay index {WEB_REPLAY_INDEX} is missing")
    checked = None
    try:
        pymirror = import_d153nel("pymirror")
    except ImportError:
        pymirror = None
    if pymirror is not None and hasattr(pymirror, "load_web_replay_index"):
        try:
            index = pymirror.load_web_replay_index(root)
        except (ValueError, RuntimeError) as error:  # pymirror.MirrorError is a RuntimeError
            raise BuildError(f"{root}: {error}") from None
        for iid, entry in sorted(index["instances"].items()):
            if files.get(entry["file"]) != entry["sha256"] or (root / entry["file"]).stat().st_size != entry["size"]:
                raise BuildError(f"{root}: the recording of {iid} differs from its index entry")
        checked = sorted(index["instances"])
    return {"present": True, "files": files, "index_checked": checked}


# =============================================================================
# Work's stacks (GPU stage) and assets (unchanged recipes of v1 on this base)
# =============================================================================


def step_cuda(args) -> int:
    """The CUDA toolkit Work's builds use (DeepEP and other extensions),
    from NVIDIA's redistributable archives pinned by sha256, unpacked into
    one prefix outside the serve stack's library paths."""
    cfg = load_bootstrap()["cuda_work"]
    CUDA_WORK.mkdir(parents=True, exist_ok=True)
    for item in cfg["archives"]:
        archive = download(item["url"], SCRATCH / "cuda" / Path(item["url"]).name, sha256=item["sha256"],
                           size=item.get("size"))
        with tarfile.open(archive) as source:
            for member in source.getmembers():
                parts = Path(member.name).parts
                if len(parts) < 2:
                    continue
                member.name = str(Path(*parts[1:]))
                source.extract(member, CUDA_WORK, filter="tar")
    lib = CUDA_WORK / "lib"
    if lib.is_dir() and not (CUDA_WORK / "lib64").exists():
        (CUDA_WORK / "lib64").symlink_to("lib")
    nvcc = subprocess.run([CUDA_WORK / "bin" / "nvcc", "--version"], capture_output=True, text=True, check=True).stdout
    if f"release {cfg['release']}" not in nvcc:
        raise BuildError(f"Work CUDA toolkit is not release {cfg['release']}: {nvcc}")
    log(f"cuda: {len(cfg['archives'])} archives in {CUDA_WORK}")
    return 0


def git_checkout(repo, ref, dest):
    call(["git", "init", dest])
    call(["git", "-C", dest, "fetch", "--depth=1", "https://github.com/" + repo + ".git", ref])
    call(["git", "-C", dest, "checkout", "--detach", "FETCH_HEAD"])
    actual = subprocess.check_output(["git", "-C", dest, "rev-parse", "HEAD"], text=True).strip()
    if actual != ref:
        raise BuildError("Immutable source identity mismatch.")
    call(["git", "-C", dest, "submodule", "update", "--init", "--recursive"])


MAX_JOBS_ENV = "D153_MAX_JOBS"  # stage builds only (apptainer-def --max-jobs): fewer parallel compile jobs


def work_env(**extra) -> dict:
    """Build variables of Work's stacks (v1's image ENV, here per command):
    the Work CUDA toolkit, the arch list and job count, the build constraints.
    A stage build on a small allocation may lower the job count; it changes
    how many compilers run at once, not what they compile."""
    jobs = os.environ.get(MAX_JOBS_ENV, "") if os.environ.get(STAGE_BUILD_ENV) == "1" else ""
    jobs = jobs if jobs.isdigit() and int(jobs) > 0 else "16"
    asked = str(extra.pop("MAX_JOBS", ""))  # a build's own lower job count (an rl-ext recipe), never a higher one
    if asked.isdigit() and int(asked) > 0:
        jobs = str(min(int(jobs), int(asked)))
    return build_env(
        MAX_JOBS=jobs, UV_LINK_MODE="copy", TORCH_CUDA_ARCH_LIST="9.0;10.0;12.0+PTX",
        UV_BUILD_CONSTRAINT=str(locks_dir() / "build-constraints.txt"), CUDA_HOME=str(CUDA_WORK),
        CUDA_PATH=str(CUDA_WORK), PATH=f"{CUDA_WORK}/bin:" + os.environ.get("PATH", "/usr/bin:/bin"),
        LD_LIBRARY_PATH=f"{CUDA_WORK}/lib64", **extra)


# uv configuration files outside a project; any of them would change what a
# project sync does, so the build refuses to sync while one exists.
UV_CONFIG_FILES = ("/etc/uv/uv.toml", "/etc/xdg/uv/uv.toml", "/root/.config/uv/uv.toml")
# Variables that would point uv at other configuration files than these; the
# project sync drops them, so the files above are the only ones uv could read.
UV_CONFIG_LOCATION_VARS = ("UV_CONFIG_FILE", "XDG_CONFIG_HOME", "XDG_CONFIG_DIRS")


def project_sync(project, name, python, extras=(), no_project=False, skip=(), env_extra=None, uv=None):
    """``uv sync --frozen`` of a project's own lock into ``/opt/venvs/<name>``;
    ``skip`` names lock packages this sync leaves alone (uv's
    ``--no-install-package``: the package only, not its dependencies);
    ``uv`` is the uv executable when the project requires another version
    than the bootstrap uv (Gym: ``gym_uv``).
    The project's own ``[tool.uv]`` settings are part of the v1 recipe (the
    Bridge's no build isolation packages above all: Transformer Engine,
    Mamba and friends build against the venv's torch), so this command reads
    project configuration, unlike the other uv calls (``UV_NO_CONFIG``);
    a system or user uv.toml is refused instead."""
    stray = [path for path in UV_CONFIG_FILES if os.path.exists(path)]  # an unreadable parent counts as absent
    if stray:
        raise BuildError(f"uv configuration outside the project would change the sync: {stray}")
    env = work_env(UV_PROJECT_ENVIRONMENT=str(VENVS / name), **(env_extra or {}))
    for key in ("UV_NO_CONFIG", *UV_CONFIG_LOCATION_VARS):
        env.pop(key, None)
    command = [uv or UV, "sync", "--frozen", "--no-dev", "--no-editable", "--inexact", "--python", python]
    if no_project:
        command.append("--no-install-project")
    for extra in extras:
        command += ["--extra", extra]
    for package in skip:
        command += ["--no-install-package", package]
    call(command, cwd=project, env=env)


BRIDGE = Path("/opt/bridge")
TRAIN_EXTRAS = ("recipes", "parquet", "ssm", "te")  # the v1 recipe's Bridge extras


def nemotron_build_tree() -> Path:
    """The pinned Nemotron source unpacked once into the build scratch."""
    nemotron = SCRATCH / "nemotron-build"
    if not (nemotron / "pyproject.toml").is_file():
        safe_extract(Path("/opt/nemotron-source.tar.gz"), nemotron, strip=1)
    return nemotron


# Megatron-Bridge 90a98fc3 ("fix(training): propagate loss mask to MTP forward for `gpt_step`",
# upstream #6175 of 2026-09-23, after the pin of 2026-08-10) on the pinned checkout, its one
# line and nothing else. At the pin the forward step calls the model without the loss mask,
# so megatron-core's process_mtp_loss falls back to a mask of ones: the 2 MTP layers (loss
# scale 0.3, per token loss) train on every packed token (system prompt, task, tool outputs,
# padding) while the main loss trains only the masked assistant tokens. With the line both
# losses use the data's mask, as the upstream fix and its test state.
BRIDGE_MTP_LOSS_MASK = {
    "path": "src/megatron/bridge/training/gpt_step.py",
    "upstream": "90a98fc3948c61f5ffffe362f3d9192bb9c958ed",
    "pinned_sha256": "18947f56d9cfe3198abea265bf828db4d89c54c0072c2f1768cb04368b2a81d9",
    "patched_sha256": "4a3397c1012d950690b5c472866676abca418757c1b10efc332027c6b31e9918",
    "anchor": b'        "labels": labels,\n    }\n',
    "replacement": b'        "labels": labels,\n        "loss_mask": loss_mask,\n    }\n',
}


def patch_bridge_mtp_loss_mask(bridge: Path, patch: dict = BRIDGE_MTP_LOSS_MASK) -> dict:
    """The upstream MTP loss mask line on a Bridge tree, idempotent: a file at
    the pin's sha256 is patched, one already patched is kept, any other is
    refused."""
    path = Path(bridge) / patch["path"]
    record = {"path": patch["path"], "upstream": patch["upstream"], "sha256": patch["patched_sha256"]}
    digest = sha256_file(path)
    if digest == patch["patched_sha256"]:
        return record
    data = path.read_bytes()
    if digest != patch["pinned_sha256"] or data.count(patch["anchor"]) != 1:
        raise BuildError(f"{path}: neither the pinned nor the patched Bridge file ({digest})")
    path.write_bytes(data.replace(patch["anchor"], patch["replacement"]))
    if sha256_file(path) != patch["patched_sha256"]:
        raise BuildError(f"{path}: the MTP loss mask patch gave {sha256_file(path)}")
    return record


def check_installed_bridge_patch(site: Path, patch: dict = BRIDGE_MTP_LOSS_MASK) -> dict:
    """The train venv's installed copy (a non editable sync) is the patched file."""
    path = Path(site) / patch["path"].removeprefix("src/")
    if not path.is_file() or sha256_file(path) != patch["patched_sha256"]:
        raise BuildError(f"{path}: the installed Bridge lacks the MTP loss mask patch")
    return {"path": patch["path"], "upstream": patch["upstream"], "sha256": patch["patched_sha256"]}


def bridge_checkout(source: dict) -> Path:
    """Megatron-Bridge at the v1 pin with its Megatron-LM submodule pin and
    the upstream MTP loss mask line (``BRIDGE_MTP_LOSS_MASK``)."""
    if not (BRIDGE / ".git").exists():
        git_checkout(*source["bridge"], BRIDGE)
    megatron = BRIDGE / "3rdparty/Megatron-LM"
    actual = subprocess.check_output(["git", "-C", megatron, "rev-parse", "HEAD"], text=True).strip()
    if actual != source["megatron"][1]:
        raise BuildError("Bridge submodule does not match the confirmed Megatron-LM pin.")
    patch_bridge_mtp_loss_mask(BRIDGE)
    return BRIDGE


def lock_package(lock_path: Path, name: str) -> dict:
    """One ``[[package]]`` entry of a uv.lock (tomllib, standard library)."""
    import tomllib

    lock = tomllib.loads(Path(lock_path).read_text())
    found = [p for p in lock.get("package", []) if normalize(p["name"]) == normalize(name)]
    if len(found) != 1:
        raise BuildError(f"{lock_path}: {len(found)} entries for {name}")
    return found[0]


def check_nre_pin(cfg: dict, lock_path: Path) -> dict:
    """The rebuilt release equals the Bridge lock's resolution: same version,
    and the release wheel is the lock's x86_64 CPython 3.12 file."""
    entry = lock_package(lock_path, cfg["name"])
    wheels = {w["url"]: w["hash"] for w in entry.get("wheels", [])}
    if entry["version"] != cfg["version"]:
        raise BuildError(f"the Bridge lock names {cfg['name']} {entry['version']}, bootstrap.json {cfg['version']}")
    if wheels.get(cfg["wheel"]["url"]) != "sha256:" + cfg["wheel"]["sha256"]:
        raise BuildError(f"bootstrap.json's {cfg['name']} release wheel is not the Bridge lock's x86_64 wheel")
    if entry.get("sdist"):
        raise BuildError(f"the Bridge lock now has a source distribution of {cfg['name']}; revisit the rebuild")
    return entry


def _record_hash(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def repack_wheel(release: Path, replacements: dict, tag: str, out_dir: Path) -> Path:
    """The release wheel with ``replacements`` (member name to bytes), its
    WHEEL tag set to ``tag`` and RECORD updated; every other member, its
    order, time and mode stay those of the release."""
    import zipfile

    out_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(release) as source:
        infos = source.infolist()
        record_name = next(i.filename for i in infos if i.filename.endswith(".dist-info/RECORD"))
        dist_info = record_name.rsplit("/", 1)[0]
        name, version = dist_info[:-len(".dist-info")].rsplit("-", 1)
        unknown = set(replacements) - {i.filename for i in infos}
        if unknown:
            raise BuildError(f"{release.name} has no members {sorted(unknown)}")
        payload = {}
        for info in infos:
            data = replacements.get(info.filename, source.read(info.filename))
            if info.filename == f"{dist_info}/WHEEL":
                lines = [line for line in data.decode().splitlines() if not line.startswith("Tag: ")]
                data = ("\n".join(lines) + f"\nTag: {tag}\n").encode()
            payload[info.filename] = data
        rows = []
        for line in payload[record_name].decode().splitlines():
            path = line.rsplit(",", 2)[0]
            if path == record_name or path not in payload:
                rows.append(line)
            else:
                rows.append(f"{path},{_record_hash(payload[path])},{len(payload[path])}")
        payload[record_name] = ("\n".join(rows) + "\n").encode()
        target = out_dir / f"{name}-{version}-{tag}.whl"
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as sink:
            for info in infos:
                new = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                new.external_attr = info.external_attr
                new.compress_type = zipfile.ZIP_DEFLATED
                sink.writestr(new, payload[info.filename])
    return target


def wheel_member_diff(one: Path, two: Path) -> list[str]:
    """Members whose bytes differ (or that only one wheel has)."""
    import zipfile

    with zipfile.ZipFile(one) as a, zipfile.ZipFile(two) as b:
        names = sorted(set(a.namelist()) | set(b.namelist()))
        return [n for n in names if n not in a.namelist() or n not in b.namelist() or a.read(n) != b.read(n)]


# setuptools build of the CUPTI module with the release's own extension
# definition (the release tag's build.py: Pybind11Extension, sorted sources,
# -O3, C++17, libraries ['cupti']); run by the pinned build venv.
NRE_BUILD_EXT = r"""
import glob, json, os, sys
from setuptools import Distribution
from pybind11.setup_helpers import Pybind11Extension, build_ext
a = json.loads(sys.argv[1])
os.chdir(a["src"])
ext = Pybind11Extension(a["module"], sorted(glob.glob(a["sources"])), include_dirs=a["include"],
                        library_dirs=[a["libdir"]], libraries=a["libraries"],
                        extra_compile_args=a["extra_compile_args"], language="c++", cxx_std=a["cxx_std"])
dist = Distribution({"name": a["module"], "ext_modules": [ext], "cmdclass": {"build_ext": build_ext},
                     "script_args": ["build_ext", "--build-lib", a["out"], "--build-temp", a["tmp"]]})
dist.parse_command_line()
dist.run_commands()
"""


def site_packages(python: str) -> Path:
    out = subprocess.run([python, "-I", "-B", "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                         capture_output=True, text=True, check=True, env=build_env()).stdout.strip()
    return Path(out)


def rebuild_nre(cfg: dict, train_python: str) -> tuple[Path, dict]:
    """nvidia-resiliency-ext for this image's glibc 2.35: every file of the
    release wheel the Bridge lock pins, byte for byte, except its compiled
    CUPTI module, which is built here from the release tag's own sources
    (tree digest pinned) against the CUPTI headers of the train venv.
    The release module needs GLIBCXX_3.4.32 (GCC 13); the image's
    libstdc++ ends at GLIBCXX_3.4.30, so the release file cannot load."""
    work = SCRATCH / "nre"
    work.mkdir(parents=True, exist_ok=True)
    release = download(cfg["wheel"]["url"], work / Path(cfg["wheel"]["url"]).name, sha256=cfg["wheel"]["sha256"])
    src_cfg = cfg["source"]
    archive = download(src_cfg["archive_url"], work / "src.tar.gz")
    src = work / "src"
    if src.exists():
        shutil.rmtree(src)
    safe_extract(archive, src, strip=1)
    got = tree_files_digest(src)
    if got != src_cfg["tree_sha256"]:
        raise BuildError(f"{cfg['name']} source tree {got} differs from the release tag's {src_cfg['tree_sha256']}")
    builder = work / "build-venv"
    call([UV, "venv", "--python", IMAGE_PYTHON, builder], env=build_env())
    breq = work / "build.txt"
    breq.write_text("".join(f"{w['name']} @ {w['url']} --hash=sha256:{w['sha256']}\n" for w in cfg["build_requires"]))
    install_locked(str(builder / "bin" / "python"), breq)
    ext = cfg["extension"]
    site = site_packages(train_python)
    include = site / ext["cupti_include"]
    cupti = site / ext["cupti_library"]
    if not (include / "cupti.h").is_file() or not cupti.is_file():
        raise BuildError(f"the train venv lacks the CUPTI headers or library ({include}, {cupti})")
    # The CUDA wheels ship no crt/ headers, which the CUPTI headers include;
    # they come from the image's own CUDA 13.0 toolkit (read only).
    fallback = Path(ext["cuda_include_fallback"])
    if not (fallback / "crt" / "host_defines.h").is_file():
        raise BuildError(f"{fallback} lacks crt/host_defines.h")
    libdir = work / "cupti-link"
    libdir.mkdir(exist_ok=True)
    link = libdir / "libcupti.so"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(cupti)
    out, tmp = work / "ext-out", work / "ext-tmp"
    shutil.rmtree(out, ignore_errors=True)
    shutil.rmtree(tmp, ignore_errors=True)
    spec = {"src": str(src), "module": ext["module"], "sources": ext["sources"],
            "include": [str(include), str(fallback)], "libdir": str(libdir), "libraries": ext["libraries"],
            "extra_compile_args": ext["extra_compile_args"], "cxx_std": ext["cxx_std"], "out": str(out),
            "tmp": str(tmp)}
    (work / "build_ext.py").write_text(NRE_BUILD_EXT)
    call([builder / "bin" / "python", "-I", "-B", work / "build_ext.py", json.dumps(spec)], env=build_env())
    built = sorted(out.glob(ext["module"] + ".*.so"))
    if len(built) != 1 or built[0].name != ext["member"]:
        raise BuildError(f"expected {ext['member']}, built {[p.name for p in built]}")
    problems = elf_compat_problems(built[0])
    if problems:
        raise BuildError(f"the rebuilt {ext['member']} needs symbols this image lacks: {problems}")
    versions = elf_versions(built[0])
    if ext["cupti_soname"] not in versions["needed"]:
        raise BuildError(f"the rebuilt module does not need {ext['cupti_soname']}: {sorted(versions['needed'])}")
    wheel = repack_wheel(release, {ext["member"]: built[0].read_bytes()}, cfg["tag"], work / "wheel")
    dist_info = f"{normalize(cfg['name']).replace('-', '_')}-{cfg['version']}.dist-info"
    changed = sorted(set(wheel_member_diff(release, wheel))
                     - {ext["member"], f"{dist_info}/WHEEL", f"{dist_info}/RECORD"})
    if changed:
        raise BuildError(f"the repacked wheel differs from the release beyond the CUPTI module: {changed}")
    release_needs = cfg["release_module_needs"]
    report = {"release_wheel": release.name, "release_sha256": cfg["wheel"]["sha256"], "wheel": wheel.name,
              "wheel_sha256": sha256_file(wheel), "module": ext["member"], "module_sha256": sha256_file(built[0]),
              "module_needs": versions["needed"], "release_module_needs": release_needs,
              "source_tree_sha256": src_cfg["tree_sha256"], "commit": src_cfg["commit"]}
    return wheel, report


def step_train(args) -> int:
    """Work's SFT venv ``/opt/venvs/train`` (v1 recipe on this base): the
    CUDA and Torch foundation, Megatron-Bridge's frozen lock with the v1
    extras, the helper closure and the Nemotron package. Two kinds of lock
    entries are not installed by this sync: the CUDA extension builds
    (built by ``train-ext`` and ``work`` against the then complete venv,
    the same order as uv's own sync gives no build isolation packages) and
    nvidia-resiliency-ext, whose 0.6.0 release is rebuilt for glibc 2.35
    (``rebuild_nre``)."""
    source = load_sources()
    inputs = load_bootstrap()
    cfg = inputs["train"]
    nre = cfg["nvidia_resiliency_ext"]
    nemotron = nemotron_build_tree()
    bridge = bridge_checkout(source)
    check_nre_pin(nre, bridge / "uv.lock")
    call([UV, "venv", "--python", IMAGE_PYTHON, TRAIN], env=work_env())
    tpy = str(TRAIN / "bin" / "python")
    call([UV, "pip", "install", "--python", tpy, "--index-strategy", "unsafe-best-match",
          "--extra-index-url", "https://download.pytorch.org/whl/cu130", "--no-deps",
          "-r", locks_dir() / "cuda-foundation.txt", "setuptools==77.0.3", "wheel==0.45.1", "ninja==1.13.0",
          "pybind11==2.13.6", "Cython==3.1.6", "nvidia-mathdx==25.6.0"], env=work_env())
    project_sync(bridge, "train", IMAGE_PYTHON, extras=TRAIN_EXTRAS, skip=[*cfg["deferred_builds"], nre["name"]])
    wheel, report = rebuild_nre(nre, tpy)
    call([UV, "pip", "install", "--python", tpy, "--no-deps", "--no-index", "--link-mode", "copy", wheel],
         env=work_env())
    call([UV, "pip", "install", "--python", tpy, "--no-deps", nemotron, "-r", locks_dir() / "train-addons.txt"],
         env=work_env())
    have = venv_distributions(tpy)
    if have.get(normalize(nre["name"])) != nre["version"]:
        raise BuildError(f"train venv has {nre['name']} {have.get(normalize(nre['name']))}, pinned {nre['version']}")
    early = sorted(n for n in cfg["deferred_builds"] if normalize(n) in have)
    if early:
        raise BuildError(f"deferred CUDA builds installed by the first phase: {early}")
    # The module loads on this image: torch maps the venv's CUPTI first, as
    # in training (no GPU is needed to load either).
    call([tpy, "-I", "-B", "-c", "import torch, " + nre["extension"]["module"]
          + ", nvidia_resiliency_ext.inprocess, nvidia_resiliency_ext.attribution.straggler"], env=build_env())
    report["distributions"] = len(have)
    report["deferred_builds"] = list(cfg["deferred_builds"])
    report["cudnn"] = check_foundation_pin(have, CUDNN_DISTRIBUTION)
    report["dataset_helpers"] = install_dataset_makefile(site_packages(tpy), bridge / "3rdparty/Megatron-LM")
    report["bridge_patch"] = check_installed_bridge_patch(site_packages(tpy))
    report["sft_overlay"] = install_sft_overlay(tpy)
    write_json(IMAGE_RECORD / "train.json", report)
    log(f"train: {len(have)} distributions; {nre['name']} {nre['version']} rebuilt for glibc 2.35 "
        f"(module needs {report['module_needs']}); deferred: {', '.join(cfg['deferred_builds'])}; "
        f"{CUDNN_DISTRIBUTION} {report['cudnn']}; dataset Makefile and the recipe overlay in place")
    return 0


def foundation_pins(path: Path | None = None) -> dict:
    """``{normalized name: version}`` of the CUDA lock (``cuda-foundation.txt``):
    ``name==version`` lines and ``name @ url --hash=sha256:H`` lines (the
    version of the latter from the file name)."""
    pins = {}
    for raw in Path(path or locks_dir() / "cuda-foundation.txt").read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        exact = re.fullmatch(r"([A-Za-z0-9._-]+)==(\S+)", line)
        pinned = re.fullmatch(r"([A-Za-z0-9._-]+) @ (https://\S+) --hash=sha256:([0-9a-f]{64})", line)
        if exact:
            name, version = exact.groups()
        elif pinned:
            name, url = pinned.group(1), pinned.group(2)
            filename = url.rsplit("/", 1)[1]
            version = wheel_version(filename) or sdist_version(filename, name)
        else:
            raise BuildError(f"cuda-foundation.txt: not a pinned line: {line!r}")
        if normalize(name) in pins:
            raise BuildError(f"cuda-foundation.txt pins {name} twice")
        pins[normalize(name)] = version
    return pins


def check_foundation_pin(have: dict, name: str, path: Path | None = None) -> str:
    """The venv holds the CUDA lock's version of ``name``; returns it."""
    want = foundation_pins(path)[normalize(name)]
    if have.get(normalize(name)) != want:
        raise BuildError(f"the train venv has {name} {have.get(normalize(name))}, the CUDA lock pins {want}")
    return want


def extension_suffix(env: dict | None = None) -> str:
    """The module suffix the dataset Makefile asks ``python3-config`` for (the
    image's own CPython 3.12, as in Work's PATH)."""
    out = subprocess.run(["python3-config", "--extension-suffix"], capture_output=True, text=True,
                         env=env or build_env())
    if out.returncode or not out.stdout.strip():
        raise BuildError(f"python3-config --extension-suffix failed: {out.stderr.strip()}")
    return out.stdout.strip()


def install_dataset_makefile(site: Path, megatron_src: Path, *, pin: str = MEGATRON_DATASETS_MAKEFILE_SHA256,
                             suffix: str | None = None, env: dict | None = None) -> dict:
    """megatron-core's dataset Makefile into the installed package, its
    compiled helpers newer than their source, and ``make -q`` content: the
    ``make -C`` of every training start then has nothing to do (the image is
    read only, and the image's python3 has no pybind11 to rebuild with).
    Idempotent; ``train-ext`` and ``work`` run it again after their syncs."""
    source = Path(megatron_src) / MEGATRON_DATASETS / "Makefile"
    if not source.is_file() or sha256_file(source) != pin:
        raise BuildError(f"{source}: not the pinned Megatron-LM dataset Makefile")
    target = Path(site) / MEGATRON_DATASETS
    suffix = suffix or extension_suffix(env)
    module, helpers = target / f"helpers_cpp{suffix}", target / "helpers.cpp"
    if not module.is_file() or not helpers.is_file():
        raise BuildError(f"{target}: the installed megatron-core lacks helpers.cpp or {module.name}")
    shutil.copyfile(source, target / "Makefile")
    os.chmod(target / "Makefile", 0o644)
    # The install writes both files within the same second in either order;
    # whole seconds survive any image file system.
    newer = int(helpers.stat().st_mtime) + 1
    if module.stat().st_mtime < newer:
        os.utime(module, (newer, newer))
    env = env or build_env()
    for path_prefix in ("", str(TRAIN / "bin") + ":"):
        check = subprocess.run(["make", "-q", "-C", str(target)], capture_output=True, text=True,
                               env={**env, "PATH": path_prefix + env.get("PATH", "/usr/bin:/bin")})
        if check.returncode != 0:
            raise BuildError(f"make -q -C {target} returned {check.returncode} (a training start would try to "
                             f"rebuild the dataset helpers): {check.stdout.strip()} {check.stderr.strip()}")
    return {"makefile_sha256": pin, "module": module.name}


def install_sft_overlay(train_python: str, overlay: Path = SFT_OVERLAY) -> dict:
    """The recipe overlay on the train venv's path (a .pth file naming its
    root), imported once by the venv's interpreter to prove it."""
    if not (overlay / "lightning_sft" / "__init__.py").is_file():
        raise BuildError(f"{overlay}: the recipe overlay lightning_sft is missing")
    pth = site_packages(train_python) / SFT_OVERLAY_PTH
    pth.write_text(str(overlay) + "\n")
    os.chmod(pth, 0o644)
    call([train_python, "-I", "-B", "-c", "import " + ", ".join(SFT_OVERLAY_MODULES)], env=build_env())
    return {"pth": pth.name, "root": str(overlay), "modules": list(SFT_OVERLAY_MODULES)}


def cudnn_include(site: Path) -> Path:
    """The include directory of the venv's cuDNN wheel (the cuDNN torch
    loads), which holds cudnn.h."""
    found = sorted({p.parent for p in Path(site).glob("nvidia/*/include/cudnn.h")})
    if len(found) != 1:
        raise BuildError(f"expected one cudnn.h in {site}/nvidia, found {[str(p) for p in found]}")
    return found[0]


def train_second_phase(source: dict, cfg: dict, build_now) -> list[str]:
    """Deferred CUDA extension builds of the train venv: the same frozen
    sync, leaving alone what the first phase put in place on purpose (the
    rebuilt release, the helper closure's nemo-run) and the deferred builds
    a later step makes. Nothing but ``build_now`` may change. The compilers
    see the cuDNN headers of the venv's own cuDNN wheel (``CPATH``), as the
    Bridge's reference image sees its system cuDNN: torch's ATen headers,
    which the extensions include, include cudnn.h."""
    tpy = str(TRAIN / "bin" / "python")
    later = [n for n in cfg["deferred_builds"] if n not in build_now]
    before = venv_distributions(tpy)
    project_sync(bridge_checkout(source), "train", IMAGE_PYTHON, extras=TRAIN_EXTRAS,
                 skip=[cfg["nvidia_resiliency_ext"]["name"], *cfg["first_phase_overrides"], *later],
                 env_extra={"CPATH": str(cudnn_include(site_packages(tpy)))})
    after = venv_distributions(tpy)
    changed = sorted(n for n in before if after.get(n) != before[n])
    added = sorted(set(after) - set(before))
    want = sorted(normalize(n) for n in build_now)
    if changed or added != want:
        raise BuildError(f"the train sync changed {changed} and added {added}; expected only {want}")
    return added


def step_train_ext(args) -> int:
    """The train venv's Transformer Engine PyTorch extension, built against
    the complete venv with the Work CUDA toolkit (``cuda``): Megatron Core
    imports it, so the M1 stage builds include it. The remaining CUDA
    extension builds stay with ``work``."""
    cfg = load_bootstrap()["train"]
    source = load_sources()
    added = train_second_phase(source, cfg, cfg["train_ext_builds"])
    install_dataset_makefile(site_packages(str(TRAIN / "bin" / "python")),
                             bridge_checkout(source) / "3rdparty/Megatron-LM")
    record = read_json(IMAGE_RECORD / "train.json") if (IMAGE_RECORD / "train.json").is_file() else {}
    record["train_ext_builds"] = added
    write_json(IMAGE_RECORD / "train.json", record)
    log(f"train-ext: built {', '.join(added)}")
    return 0


# GNU patch (the Bridge's own recipe), not git apply: see step_work.
DEEPEP_PATCH_COMMAND = ["patch", "-p1", "-i"]


def deepep_env(rdma: Path, nvshmem: Path) -> dict:
    """The DeepEP install's build variables: RDMA core and NVSHMEM, and the
    Work toolkit's CUDA driver stubs on the linker's search path."""
    return work_env(RDMA_CORE_HOME=str(rdma), NVSHMEM_DIR=str(nvshmem),
                    LIBRARY_PATH=str(CUDA_WORK / "lib64" / "stubs"))


def uv_from_wheel(wheel: Path, version: str, bindir: Path, names=("uv",)) -> Path:
    """Extract uv's executables of a sha256 checked uv wheel into ``bindir``
    and check the version it reports; returns the ``uv`` executable."""
    import zipfile

    bindir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel) as archive:
        for name in names:
            target = bindir / name
            target.write_bytes(archive.read(f"uv-{version}.data/scripts/{name}"))
            target.chmod(0o755)
    reported = subprocess.run([bindir / "uv", "--version"], capture_output=True, text=True, check=True).stdout.split()
    if len(reported) < 2 or reported[1] != version:
        raise BuildError(f"uv in {bindir} reports {' '.join(reported)}, pinned {version}")
    return bindir / "uv"


def gym_uv(pin: dict) -> Path:
    """Gym's own uv (``bootstrap.json`` ``gym_uv``): Gym's pyproject
    requires a newer uv than the bootstrap one (``[tool.uv]
    required-version``) and its Dockerfile pins this version. Build scratch
    only; it never enters the image."""
    wheel = download(pin["url"], SCRATCH / Path(pin["url"]).name, sha256=pin["sha256"], size=pin["size"])
    return uv_from_wheel(wheel, pin["version"], SCRATCH / "uv-gym" / "bin")


def stage_sandbox_python(pin: dict) -> Path:
    """The standalone CPython 3.11 archive of Work's rollout sandboxes (``bootstrap.json`` ``sandbox_python``):
    the archive itself under ``/opt/d153/sandbox-python``, checked by size and sha256 and never unpacked here;
    the Work copy of d153nel/backend.py unpacks it in a sandbox whose image has no python3.11 (decision 38)."""
    target = D153 / "sandbox-python" / Path(pin["path"]).name
    if Path(pin["path"]).parent != Path("/opt/d153/sandbox-python"):
        raise BuildError(f"bootstrap.json sandbox_python path {pin['path']} is not under /opt/d153/sandbox-python")
    download(pin["url"], target, sha256=pin["sha256"], size=pin["size"])
    os.chmod(target, 0o644)
    log(f"work: sandbox CPython {pin['version']} archive {target} ({pin['size']} bytes)")
    return target


def step_work(args) -> int:
    """Work's stacks: the v1 recipes minus what DESIGN_v3 1.3 drops (the
    native runtime route, the OpenCode payload, the v1 grader), with CUDA
    from /opt/cuda-work: the train venv's CUDA extension builds and DeepEP,
    the data, gym and serve venvs. GPU stage: built in the full image build
    (M2), not in the M1 stage builds."""
    source = load_sources()
    inputs = load_bootstrap()
    work = SCRATCH / "work"
    work.mkdir(parents=True, exist_ok=True)
    gym_python = inputs["gym_python"]
    python_tar = download(gym_python["url"], work / "cpython.tar.gz", sha256=gym_python["sha256"],
                          size=gym_python["size"])
    safe_extract(python_tar, Path(gym_python["prefix"]), strip=1)
    version = subprocess.run([Path(gym_python["prefix"]) / "bin" / "python3.13", "-I", "-B", "-c",
                              "import platform; print(platform.python_version())"],
                             capture_output=True, text=True, check=True).stdout.strip()
    if version != gym_python["version"]:
        raise BuildError(f"Gym CPython {version}, pinned {gym_python['version']}")
    stage_sandbox_python(inputs["sandbox_python"])
    nemotron = nemotron_build_tree()
    project_sync(nemotron, "data", IMAGE_PYTHON, extras=["xenna"])
    bridge = bridge_checkout(source)
    train = TRAIN
    tpy = str(train / "bin" / "python")
    cfg = inputs["train"]
    train_second_phase(source, cfg, [n for n in cfg["deferred_builds"] if n not in cfg["train_ext_builds"]])
    # The fixed Lightning recipes enable DeepEP. Preserve that backend and
    # its immutable Bridge Docker recipe pin, rather than changing SFT.
    call([UV, "pip", "install", "--python", tpy, "--no-deps", "nvidia-nvshmem-cu13==3.6.5",
          "nvidia-cuda-cccl==13.3.4.3.1"], env=work_env())
    deepep = Path("/opt/DeepEP")
    git_checkout("deepseek-ai/DeepEP", "34152ae28f80bcc3ee38d7a12cb2ad87cfd4ea72", deepep)
    # GNU patch, as the Bridge's own docker/Dockerfile.ci applies this patch to
    # the same DeepEP commit: its hunk applies at an offset with fuzz 1, which
    # git apply refuses (measured in the full build, 2026-10-05).
    call(DEEPEP_PATCH_COMMAND + [bridge / "docker/patches/deepep.patch"], cwd=deepep)
    rdma = Path("/opt/rdma-core")
    rdma.mkdir(exist_ok=True)
    (rdma / "include").symlink_to("/usr/include")
    (rdma / "lib").symlink_to("/usr/lib/x86_64-linux-gnu")
    nvshmem = train / "lib/python3.12/site-packages/nvidia/nvshmem"
    link = nvshmem / "lib/libnvshmem_host.so"
    if not link.exists():
        link.symlink_to("libnvshmem_host.so.3")
    # Both DeepEP extensions link -lcuda; the image has libcuda.so only as the
    # Work toolkit's link stub (the reference NGC image points LIBRARY_PATH at
    # its stubs the same way). Link time only: nothing runs on a device here.
    call([UV, "pip", "install", "--python", tpy, "--no-deps", "--no-build-isolation", deepep],
         env=deepep_env(rdma, nvshmem))
    gym = SCRATCH / "gym-build"
    git_checkout(*source["gym"], gym)
    project_sync(gym, "gym", "/opt/python313/bin/python3.13", no_project=True, uv=gym_uv(inputs["gym_uv"]))
    call([UV, "pip", "install", "--python", VENVS / "gym" / "bin" / "python", "unidiff==0.7.5"], env=work_env())
    Path("/opt/notices").mkdir(exist_ok=True)
    shutil.copy2(gym / "LICENSE", "/opt/notices/Gym-LICENSE")
    have = venv_distributions(tpy)
    record = read_json(IMAGE_RECORD / "train.json") if (IMAGE_RECORD / "train.json").is_file() else {}
    record["work_builds"] = sorted(normalize(n) for n in cfg["deferred_builds"]
                                   if n not in cfg["train_ext_builds"] and normalize(n) in have)
    record["deep_ep"] = have.get("deep-ep")
    record["cudnn"] = check_foundation_pin(have, CUDNN_DISTRIBUTION)
    record["dataset_helpers"] = install_dataset_makefile(site_packages(tpy), bridge / "3rdparty/Megatron-LM")
    record["bridge_patch"] = check_installed_bridge_patch(site_packages(tpy))
    write_json(IMAGE_RECORD / "train.json", record)
    serve = VENVS / "serve"
    call([UV, "venv", "--python", IMAGE_PYTHON, serve], env=work_env())
    call([UV, "pip", "install", "--python", serve / "bin" / "python", "--index-strategy", "unsafe-best-match",
          "--extra-index-url", "https://download.pytorch.org/whl/cu130", "--extra-index-url",
          "https://flashinfer.ai/whl/", "--no-deps", "-r", locks_dir() / "serve-runtime.txt"], env=work_env())
    return 0


# =============================================================================
# Version 3: Work's RL stack (V3_PLAN.md, WP-v3-2)
# =============================================================================
#
# Decision (V3_PLAN.md, "Work image"): the RL stack is a venv on this image's
# own base, not a second base image. Work and the Judge share one image
# (task.toml environment_mode "shared") whose base is the Judge's pinned vLLM
# serve stack, guarded file by file; the operator's Miles image is Ubuntu
# 24.04 (glibc 2.39), this base Ubuntu 22.04 (glibc 2.35, libstdc++ to
# GLIBCXX_3.4.30), both CUDA 13.0 with torch 2.11.0 from the cu130 index. So
# the Miles image's distributions come in by name and version (rl-facts, lock
# rl), and only what cannot load on glibc 2.35 is rebuilt from the same
# version (rl-ext); the operator's GPU checks then run on the task SIF.

RL_CONTEXT = "rl"                       # environment/rl, copied to RL_INPUTS
RL_INPUTS = D153 / "rl"                 # the image copy of environment/rl
RL_PINS = "rl-pins.json"
RL_VENV = VENVS / "rl"
AES_VENV = VENVS / "aes"
RL_LOCK = "rl.txt"
RL_BUILDS = "rl-builds.json"
AES_LOCK = "aes.txt"
LOCK_STATUS_RE = re.compile(r"^# status: (\S+)", re.M)
AES_PTH = "d153-autoenvscaling.pth"     # the rl venv: AutoEnvScaling's tree, for the Miles rollout function
D153RL_PTH = "d153-rl-adapters.pth"     # the aes venv: /opt/task-tools/rl (d153rl, the harbor_env d153 class)
PI_LAYER_DIR = D153 / "pi-layer"
RL_TOKENIZER_FILES = ("tokenizer.json", "tokenizer_config.json", "special_tokens_map.json", "chat_template.jinja",
                      "config.json", "generation_config.json")


def rl_inputs() -> Path:
    """``environment/rl`` on the host, its copy ``/opt/d153/rl`` in the image."""
    return RL_INPUTS if HERE == TOOLS else HERE.parent / RL_CONTEXT


def load_rl_pins(path=None) -> dict:
    path = Path(path) if path else rl_inputs() / RL_PINS
    pins = json.loads(path.read_text())
    if pins.get("format") != 1:
        raise BuildError(f"{path}: rl pins format 1 expected")
    return pins


def load_pi_pins(pins: dict | None = None, path=None) -> dict:
    pins = pins or load_rl_pins()
    path = Path(path) if path else rl_inputs() / pins["pi_layer"]
    data = json.loads(path.read_text())
    if data.get("format") != 1:
        raise BuildError(f"{path}: Pi layer pins format 1 expected")
    return data


def rl_patch_path(entry: dict, aes_tree: Path | None = None) -> Path:
    """A patch file of the pins: ``patches/...`` below ``environment/rl``, or
    ``autoenvscaling:<path>`` inside the AutoEnvScaling tree."""
    name = entry["file"]
    if name.startswith("autoenvscaling:"):
        if aes_tree is None:
            raise BuildError(f"{name}: needs the AutoEnvScaling tree")
        return Path(aes_tree) / name.split(":", 1)[1]
    return rl_inputs() / name


def check_patch(entry: dict, aes_tree: Path | None = None) -> Path:
    path = rl_patch_path(entry, aes_tree)
    if not path.is_file() or sha256_file(path) != entry["sha256"]:
        raise BuildError(f"{path}: missing or not the pinned patch {entry['sha256']}")
    return path


def apply_patches(tree: Path, entries, aes_tree: Path | None = None) -> list[dict]:
    """``git apply`` each pinned patch to ``tree`` (checked first, all or none)."""
    paths = [check_patch(e, aes_tree) for e in entries]
    for path in paths:
        call(["git", "apply", "--check", path], cwd=tree)
        call(["git", "apply", path], cwd=tree)
    return [{"file": e["file"], "sha256": e["sha256"]} for e in entries]


def lock_status(path: Path) -> str:
    """``complete`` or why the lock cannot be installed: ``pending`` (no facts
    yet), ``unresolved`` (``lock rl`` left distributions without a file), or
    a missing header."""
    if not Path(path).is_file():
        return "missing"
    found = LOCK_STATUS_RE.findall(Path(path).read_text())
    return found[0] if len(found) == 1 else "no-status-line"


def require_complete_lock(path: Path, how: str) -> None:
    status = lock_status(path)
    if status != "complete":
        raise BuildError(f"{path} is {status}, not complete: {how}")


RL_LOCK_HOW = ("run `build.py rl-facts --out facts.json` with python3 inside the operator's Miles SIF, then "
               "`build.py lock rl --facts facts.json` on the operator host (V3_PLAN.md, Work image, build plan)")


def extract_aes(pins: dict, dest: Path) -> Path:
    """The vendored AutoEnvScaling tree at its pinned digest, then the d153
    patch, checked against the patched digest."""
    cfg = pins["autoenvscaling"]
    archive = rl_inputs() / cfg["archive"]
    if sha256_file(archive) != cfg["sha256"]:
        raise BuildError(f"{archive}: not the pinned AutoEnvScaling archive")
    if dest.exists():
        shutil.rmtree(dest)
    safe_extract(archive, dest, strip=1)
    if tree_files_digest(dest) != cfg["tree_sha256"]:
        raise BuildError(f"{dest}: the AutoEnvScaling tree differs from its pin")
    apply_patches(dest, cfg["patches"])
    if tree_files_digest(dest) != cfg["patched_tree_sha256"]:
        raise BuildError(f"{dest}: the patched AutoEnvScaling tree differs from its pin")
    return dest


def restore_vendored_checkout(source: dict, dest: Path) -> Path:
    """A checkout of ``source["commit"]`` from the vendored archive and raw
    commit object (``source["vendored"]``): the archive's tree must be the
    commit's tree and the object must hash to the commit, so HEAD is the
    pinned commit (a shallow repository: the parents stay out)."""
    cfg = source["vendored"]
    archive, commit_file = rl_inputs() / cfg["archive"], rl_inputs() / cfg["commit_object"]
    for path, digest in ((archive, cfg["sha256"]), (commit_file, cfg["commit_object_sha256"])):
        if not path.is_file():
            raise BuildError(f"{path} is missing: copy {cfg.get('kept_at', 'setup/vendor')}/{path.name} of the "
                             "repository into environment/rl and rebuild (V3_PLAN.md, Work image)")
        if sha256_file(path) != digest:
            raise BuildError(f"{path}: not the vendored file {digest}")
    if dest.exists():
        shutil.rmtree(dest)
    safe_extract(archive, dest, strip=1)
    call(["git", "init", "-q", dest])
    call(["git", "-C", dest, "add", "-A", "-f"])
    tree = subprocess.check_output(["git", "-C", dest, "write-tree"], text=True).strip()
    if tree != cfg["tree"]:
        raise BuildError(f"{archive}: tree {tree}, the commit's is {cfg['tree']}")
    commit = subprocess.check_output(["git", "-C", dest, "hash-object", "-t", "commit", "-w", commit_file],
                                     text=True).strip()
    if commit != source["commit"]:
        raise BuildError(f"{commit_file}: hashes to {commit}, pinned {source['commit']}")
    (dest / ".git" / "shallow").write_text(commit + "\n")
    call(["git", "-C", dest, "update-ref", "HEAD", commit])
    return dest


def source_checkout(source: dict, dest: Path) -> Path:
    """``git_checkout`` of a pinned source; a source with a vendored copy
    falls back to it when the fetch fails (Megatron-LM 4716f75 is reachable
    on its host only through a backup branch)."""
    try:
        git_checkout(source["repo"], source["commit"], dest)
    except (BuildError, subprocess.CalledProcessError) as error:
        if not source.get("vendored"):
            raise
        log(f"{source['repo']} {source['commit'][:12]}: the fetch failed ({error}); restoring the vendored copy")
        restore_vendored_checkout(source, dest)
    return dest


def git_diff_record(tree: Path) -> dict:
    diff = subprocess.run(["git", "-C", tree, "diff", "HEAD"], capture_output=True, check=True).stdout
    head = subprocess.check_output(["git", "-C", tree, "rev-parse", "HEAD"], text=True).strip()
    return {"head": head, "diff_sha256": sha256_bytes(diff), "diff_bytes": len(diff)}


def source_install_argv(python: str, source: dict) -> list:
    target = Path(source["path"]) / source.get("install", ".")
    argv = [UV, "pip", "install", "--python", python, "--no-deps", "--no-build-isolation", "--link-mode", "copy"]
    return argv + (["-e", target] if source.get("editable") else [target])


# setuptools-rust finds its toolchain as these commands on PATH; the image has none.
RUST_TOOLS = ("rustc", "cargo")


def setuptools_rust_targets(project: Path) -> dict:
    """``{target: optional}`` of the Rust extensions and binaries a
    ``pyproject.toml`` declares for setuptools-rust (none when it has no
    such table or no file)."""
    import tomllib

    if not Path(project).is_file():
        return {}
    table = tomllib.loads(Path(project).read_text()).get("tool", {}).get("setuptools-rust", {})
    return {str(m.get("target")): bool(m.get("optional", False))
            for kind in ("ext-modules", "bins") for m in table.get(kind, [])}


def rust_skip_before_install(name: str, source: dict, env: dict) -> list[str]:
    """The Rust modules a pinned source leaves unbuilt, checked before its
    install: every Rust extension its patched ``pyproject.toml`` declares is
    ``optional`` and named in ``rust_extensions_skipped``, and no Rust
    toolchain is on the PATH its build backend sees (uv puts the venv's bin
    first). setuptools-rust skips an optional extension when it finds no
    compiler, but also when an optional build fails, so a toolchain on the
    path would let a broken build pass silently; this way the only reason
    for the skip is the absent toolchain. Returns the modules (sorted)."""
    named = sorted((source.get("rust_extensions_skipped") or {}).get("modules", []))
    declared = setuptools_rust_targets(Path(source["path"]) / source.get("install", ".") / "pyproject.toml")
    if sorted(declared) != named:
        raise BuildError(f"{name}: its pyproject.toml declares the Rust extensions {sorted(declared)}, rl-pins.json "
                         f"names {named} as skipped (a Rust extension is either named there or not declared)")
    required = sorted(t for t, optional in declared.items() if not optional)
    if required:
        raise BuildError(f"{name}: the Rust extensions {required} are not optional, and the image has no Rust toolchain")
    if named:
        path = f"{RL_VENV / 'bin'}:{env.get('PATH', '')}"
        found = {tool: shutil.which(tool, path=path) for tool in RUST_TOOLS}
        found = {tool: where for tool, where in found.items() if where}
        if found:
            raise BuildError(f"{name}: {found} on the build's PATH; setuptools-rust would build {named} and skip "
                             "them silently on failure, while rl-pins.json pins them as not built")
    return named


def rust_modules_built(source: dict, modules, site: Path) -> list[str]:
    """Compiled files of ``modules`` in the source tree or the site; the
    rl step requires none for the modules a source leaves unbuilt."""
    base = Path(source["path"]) / source.get("install", ".")
    found = []
    for module in modules:
        *package, leaf = module.split(".")
        for root in (base, Path(site)):
            folder = root.joinpath(*package)
            if folder.is_dir():
                found += sorted(str(p) for p in folder.glob(leaf + "*") if p.name.endswith((".so", ".pyd")))
    return found


def site_libraries(site: Path):
    """Every ELF shared object below ``site`` (``*.so`` and ``*.so.N``)."""
    for path in sorted(Path(site).rglob("*")):
        if path.is_file() and not path.is_symlink() and re.search(r"\.so(\.[0-9]+)*$", path.name):
            with open(path, "rb") as stream:
                if stream.read(4) == b"\x7fELF":
                    yield path


def rl_elf_problems(site: Path, library_dirs=SYSTEM_LIBRARY_DIRS) -> dict:
    """``{relative path: [problem, ...]}`` of the compiled modules below
    ``site`` that need a symbol version this image's own glibc, libstdc++ or
    libgcc does not define (``elf_compat_problems``)."""
    found = {}
    for path in site_libraries(site):
        try:
            problems = elf_compat_problems(path, library_dirs)
        except (BuildError, ValueError, IndexError) as error:
            problems = [f"unreadable ELF: {error}"]
        if problems:
            found[str(path.relative_to(site))] = problems
    return found


def require_elf_clean(site: Path, what: str) -> None:
    problems = rl_elf_problems(site)
    if problems:
        shown = {k: v for k, v in list(problems.items())[:20]}
        raise BuildError(f"{what}: {len(problems)} compiled modules need more than this image's glibc; move their "
                         f"distributions to the source builds (lock rl): {json.dumps(shown)}")


def stage_rl_tokenizer(pins: dict) -> Path:
    cfg = pins["tokenizer"]
    dest = Path(cfg["path"])
    if sorted(cfg["files"]) != sorted(RL_TOKENIZER_FILES):
        raise BuildError("rl-pins.json tokenizer files are not the six small Lightning files")
    for name, digest in sorted(cfg["files"].items()):
        url = f"https://huggingface.co/{cfg['repo']}/resolve/{cfg['revision']}/{name}"
        download(url, dest / name, sha256=digest)
        os.chmod(dest / name, 0o644)
    os.chmod(dest, 0o755)
    return dest


def step_rl(args) -> int:
    """``/opt/venvs/rl`` (see the section comment): the complete wheel lock,
    the four pinned sources with their patches, AutoEnvScaling on the path,
    the Megatron dataset helpers, the self test's tokenizer files; every
    compiled module loads on this glibc."""
    pins = load_rl_pins()
    lock = locks_dir() / RL_LOCK
    require_complete_lock(lock, RL_LOCK_HOW)
    items = requirement_lines(lock)
    sources = pins["sources"]
    built_here = {normalize(s["distribution"]) for s in sources.values()}
    clash = sorted(normalize(i["name"]) for i in items if normalize(i["name"]) in built_here)
    if clash:
        raise BuildError(f"{lock} names distributions that the pinned sources build: {clash}")
    if not all(i["filename"].endswith(".whl") for i in items):
        raise BuildError(f"{lock} holds source distributions; they belong to {RL_BUILDS}")
    torch = [i["version"] for i in items if normalize(i["name"]) == "torch"]
    if torch != [pins["torch"]]:
        raise BuildError(f"{lock} pins torch {torch}, rl-pins.json {pins['torch']}")
    call([UV, "venv", "--python", pins["python"], RL_VENV], env=build_env())
    python = str(RL_VENV / "bin" / "python")
    install_locked(python, lock)
    root = Path(pins["source_root"])
    root.mkdir(parents=True, exist_ok=True)
    aes = extract_aes(pins, Path(pins["autoenvscaling"]["path"]))
    record = {"lock_sha256": sha256_file(lock), "wheels": len(items), "sources": {},
              "autoenvscaling": {"commit": pins["autoenvscaling"]["commit"],
                                 "patched_tree_sha256": pins["autoenvscaling"]["patched_tree_sha256"]}}
    for name, source in sources.items():
        path = Path(source["path"])
        if not (path / ".git").exists():
            source_checkout(source, path)
        applied = apply_patches(path, source.get("patches", []), aes)
        record["sources"][name] = {"repo": source["repo"], **git_diff_record(path), "patches": applied}
        if record["sources"][name]["head"] != source["commit"]:
            raise BuildError(f"{path} is at {record['sources'][name]['head']}, pinned {source['commit']}")
        if bool(applied) != bool(record["sources"][name]["diff_bytes"]):
            raise BuildError(f"{path}: the patches and the tree's diff disagree")
    env = work_env()
    rust = {name: rust_skip_before_install(name, source, env) for name, source in sources.items()}
    for source in sources.values():
        call(source_install_argv(python, source), env=env)
    site = site_packages(python)
    for name, modules in rust.items():
        if not modules:
            continue
        built = rust_modules_built(sources[name], modules, site)
        if built:
            raise BuildError(f"{name}: {built} were built although rl-pins.json pins {modules} as not built")
        record["sources"][name]["rust_extensions_skipped"] = modules
        log(f"rl: {name}: Rust extensions {', '.join(modules)} not built (optional, no rustc or cargo on the "
            "build's PATH)")
    (site / AES_PTH).write_text(str(aes) + "\n")
    rl_dataset_helpers(Path(sources["megatron-lm"]["path"]), python)
    stage_rl_tokenizer(pins)
    have = venv_distributions(python)
    want = {normalize(i["name"]): i["version"] for i in items}
    wrong = {n: (have.get(n), v) for n, v in want.items() if have.get(n) != v}
    if wrong:
        raise BuildError(f"the rl venv differs from {lock}: {wrong}")
    expect = pins["expect"]["transformers_major_minor"]
    if ".".join(have.get("transformers", "").split(".")[:2]) != expect:
        raise BuildError(f"the rl venv has transformers {have.get('transformers')}, rl-pins.json expects {expect}")
    require_elf_clean(site, "rl")
    record["distributions"] = len(have)
    write_json(IMAGE_RECORD / "rl.json", record)
    log(f"rl: {len(items)} wheels, {len(sources)} pinned sources, AutoEnvScaling {pins['autoenvscaling']['commit'][:12]}"
        f" on the path, {len(have)} distributions")
    return 0


def rl_dataset_helpers(megatron: Path, python: str) -> None:
    """Megatron's ``make -C megatron/core/datasets`` at every training start
    must find nothing to do (the image is read only): build the helpers with
    the rl venv's python3 (pybind11) first on the path, then ``make -q``."""
    target = megatron / MEGATRON_DATASETS
    env = build_env(PATH=f"{Path(python).parent}:" + os.environ.get("PATH", "/usr/bin:/bin"))
    call(["make", "-C", target], env=env)
    check = subprocess.run(["make", "-q", "-C", str(target)], capture_output=True, text=True, env=env)
    if check.returncode != 0:
        raise BuildError(f"make -q -C {target} returned {check.returncode} after the build")


def load_rl_builds(path: Path | None = None) -> dict:
    path = Path(path or locks_dir() / RL_BUILDS)
    data = json.loads(path.read_text())
    if data.get("format") != 1:
        raise BuildError(f"{path}: rl builds format 1 expected")
    return data


RL_INCLUDE_OVERLAY = "rl-include-overlay"  # below SCRATCH: rl_ext_include_overlay of rl-pins.json
RL_RUNTIME_OVERLAY = RL_VENV / "include-overlay"  # the same overlay kept for nvcc runs in the rl venv
NVCC_OVERLAY_PTH = "d153-nvcc-overlay.pth"        # the rl venv: RL_RUNTIME_OVERLAY first in NVCC_PREPEND_FLAGS


def nvcc_overlay_pth_line(overlay: Path) -> str:
    """The one line of ``NVCC_OVERLAY_PTH``: each start of the rl venv's
    interpreter puts ``-I<overlay>`` first in ``NVCC_PREPEND_FLAGS`` (once,
    whatever the variable already holds), so a first use JIT build of the
    rl venv (``torch.utils.cpp_extension``, FlashInfer), whose nvcc runs as
    a child of that interpreter, reads the patched header as rl-ext's builds
    do. The other venvs carry torch 2.13, which spells the line itself, and
    never read this file; an image wide variable would put 2.11.0's header
    ahead of theirs."""
    flag = f"-I{overlay}"
    return ("import os; _f = os.environ.get('NVCC_PREPEND_FLAGS', ''); "
            f"os.environ['NVCC_PREPEND_FLAGS'] = _f if {flag!r} in _f.split() else ({flag!r} + ' ' + _f).strip()\n")


def install_runtime_overlay(made: Path, dest: Path, site: Path) -> dict:
    """Keep the include overlay ``made`` by rl-ext below the build scratch
    at ``dest`` in the image, with ``NVCC_OVERLAY_PTH`` in ``site`` naming
    it. MEASURED 2026-11-06 on the B200 machine: the kit's first use JIT
    probe (``torch.utils.cpp_extension.load_inline`` with ATen) stopped on
    the unpatched header in the task SIF built at 9013781, and compiled with
    ``NVCC_PREPEND_FLAGS -I<overlay>``. Returns the installed files and the
    .pth line."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(made, dest)
    line = nvcc_overlay_pth_line(dest)
    (site / NVCC_OVERLAY_PTH).write_text(line)
    files = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
    return {"dir": str(dest), "files": files, "pth": NVCC_OVERLAY_PTH, "pth_sha256": sha256_file(site / NVCC_OVERLAY_PTH)}


def rl_build_env(entry: dict, site: Path) -> dict:
    """An entry's own build variables (``{site}``, ``{cuda_work}`` and
    ``{venv}`` filled in), for that build's command only."""
    values = {"site": str(site), "cuda_work": str(CUDA_WORK), "venv": str(RL_VENV)}
    return {k: str(v).format(**values) for k, v in (entry.get("env") or {}).items()}


def make_include_overlay(cfg: dict, site: Path, dest: Path) -> dict:
    """The rl-ext include overlay (``rl-pins.json``
    ``rl_ext_include_overlay``): copies of installed headers, each checked
    against its pinned sha256, with the pinned patches applied. rl-ext puts
    it ahead of every include directory of every build with
    ``NVCC_PREPEND_FLAGS -I<overlay>``, so nvcc reads the patched header
    while the installed file stays as its wheel has it. Returns the files
    (with their digests after the patches) and the patches."""
    if dest.exists():
        shutil.rmtree(dest)
    made = []
    for rel, item in sorted(cfg["files"].items()):
        source = Path(str(item["from"]).format(site=site))
        if not source.is_file() or sha256_file(source) != item["sha256"]:
            raise BuildError(f"include overlay: {source} is missing or not the pinned file {item['sha256']}")
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    patches = apply_patches(dest, cfg.get("patches", []))
    for rel in sorted(cfg["files"]):
        made.append({"file": rel, "sha256": sha256_file(dest / rel)})
    return {"files": made, "patches": patches}


def rl_build_links(entry: dict, site: Path) -> list[str]:
    """An entry's ``links`` (``{path: target}``, placeholders as in
    ``rl_build_env``), made before its build where the path is absent; a
    path that exists, a link included, is left as it is, and a target that
    does not exist stops the build. DeepEP's build reads RDMA core's headers
    and libraries below ``RDMA_CORE_HOME`` and links ``-lnvshmem_host``,
    which the NVSHMEM wheel ships only as ``libnvshmem_host.so.3`` (the v2
    ``work`` step made the same links). Returns the links made."""
    values = {"site": str(site), "cuda_work": str(CUDA_WORK), "venv": str(RL_VENV)}
    made = []
    for path, target in (entry.get("links") or {}).items():
        link, target = Path(str(path).format(**values)), str(target).format(**values)
        if link.exists() or link.is_symlink():
            continue
        if not (link.parent / target).exists():
            raise BuildError(f"{entry['name']}: the link {link} would point at {target}, which does not exist")
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
        made.append(f"{link} -> {target}")
    return made


def rl_build_copies(entry: dict, site: Path) -> list[str]:
    """An entry's ``copies`` (``{path: source}``, placeholders as in
    ``rl_build_env``), made after its build where the path is absent: the
    source, a file the build installed, copied byte for byte. The Miles
    image copies FlashAttention 3's ``flash_attn_interface.py`` into the
    ``flash_attn_3`` package, outside any RECORD, where Transformer Engine
    imports it once ``flash-attn-3`` is installed. A path that exists is
    left as it is, and a missing source stops the build. Returns the copies
    made."""
    values = {"site": str(site), "cuda_work": str(CUDA_WORK), "venv": str(RL_VENV)}
    made = []
    for path, source in (entry.get("copies") or {}).items():
        dest, source = Path(str(path).format(**values)), Path(str(source).format(**values))
        if dest.exists() or dest.is_symlink():
            continue
        if not source.is_file():
            raise BuildError(f"{entry['name']}: the copy {dest} would come from {source}, which the build did not install")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        made.append(f"{dest} from {source} sha256 {sha256_file(dest)}")
    return made


def fetch_rl_build_source(entry: dict, work: Path) -> Path:
    """An rl-ext build's source: an sdist by URL and sha256, or a GitHub
    commit, optionally a subdirectory of it (FlashAttention 3 builds from
    ``hopper``), with the entry's pinned ``patches`` applied to a fresh
    checkout (``git apply``, all checked first; apex's CUDA version check).
    uv builds an sdist as downloaded, so a patch needs a git source."""
    source = entry["source"]
    patches = entry.get("patches") or []
    if source["kind"] == "sdist":
        if patches:
            raise BuildError(f"{entry['name']}: patches apply to a git source only")
        return download(source["url"], work / source["url"].rsplit("/", 1)[1], sha256=source["sha256"])
    if source["kind"] == "git":
        dest = work / normalize(entry["name"])
        if not (dest / ".git").exists():
            git_checkout(source["repo"], source["commit"], dest)
            apply_patches(dest, patches)
        sub = source.get("subdirectory")
        if not sub:
            return dest
        target = (dest / sub).resolve()
        if dest.resolve() not in target.parents or not target.is_dir():
            raise BuildError(f"{entry['name']}: subdirectory {sub!r} is not a directory of the checkout")
        return target
    raise BuildError(f"{entry['name']}: unknown source kind {source['kind']!r}")


def step_rl_ext(args) -> int:
    """The source builds of ``locks/rl-builds.json``, each at the Miles
    image's version, against the complete rl venv with the Work CUDA
    toolkit; then every compiled module again."""
    builds = load_rl_builds()
    if builds.get("status") != "complete":
        raise BuildError(f"{locks_dir() / RL_BUILDS} is {builds.get('status')}, not complete: {RL_LOCK_HOW}")
    python = str(RL_VENV / "bin" / "python")
    site = site_packages(python)
    work = SCRATCH / "rl-builds"
    work.mkdir(parents=True, exist_ok=True)
    # The compilers see the cuDNN headers of the venv's own cuDNN wheel, as
    # the v2 train venv's extension builds did (train_second_phase): torch's
    # ATen cuDNN headers, which Transformer Engine's extension includes,
    # include cudnn.h, and the CUDA redistributables do not ship it.
    common = {"CPATH": str(cudnn_include(site))}
    # nvcc 13.3 with this base's gcc 11.4 rejects one line of torch 2.11.0's
    # ATen/core/List_inl.h as nvcc's front end rewrites it; every build's
    # nvcc reads a patched copy from the overlay first (rl-pins.json
    # rl_ext_include_overlay), and the installed header stays unchanged.
    overlay_cfg = load_rl_pins().get("rl_ext_include_overlay")
    overlay = make_include_overlay(overlay_cfg, site, SCRATCH / RL_INCLUDE_OVERLAY) if overlay_cfg else None
    if overlay:
        common["NVCC_PREPEND_FLAGS"] = f"-I{SCRATCH / RL_INCLUDE_OVERLAY}"
    done = []
    for entry in builds["builds"]:
        source = fetch_rl_build_source(entry, work)
        links = rl_build_links(entry, site)
        env = work_env(**{**common, **rl_build_env(entry, site)})
        call([UV, "pip", "install", "--python", python, "--no-deps", "--no-build-isolation", "--link-mode", "copy",
              source], env=env)
        have = venv_distributions(python).get(normalize(entry["name"]))
        if have != entry["version"]:
            raise BuildError(f"{entry['name']}: built {have}, the Miles image has {entry['version']}")
        copies = rl_build_copies(entry, site)
        done.append({"name": normalize(entry["name"]), "version": entry["version"], "source": entry["source"],
                     **({"patches": entry["patches"]} if entry.get("patches") else {}),
                     **({"links": links} if links else {}), **({"copies": copies} if copies else {})})
    require_elf_clean(site, "rl-ext")
    record = read_json(IMAGE_RECORD / "rl.json") if (IMAGE_RECORD / "rl.json").is_file() else {}
    record["builds"] = done
    if overlay:
        overlay["runtime"] = install_runtime_overlay(SCRATCH / RL_INCLUDE_OVERLAY, RL_RUNTIME_OVERLAY, site)
        record["include_overlay"] = overlay
    write_json(IMAGE_RECORD / "rl.json", record)
    log(f"rl-ext: built {', '.join(d['name'] for d in done) or 'nothing'}")
    return 0


AES_IMPORT_CHECK = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "import harbor, autoenvscaling\n"
    "from importlib.metadata import version\n"
    "from autoenvscaling.sandbox import harbor_e2b\n"
    "from autoenvscaling.training.miles import launcher\n"
    "from autoenvscaling.validation import rubric\n"
    "from d153rl import harbor_env\n"
    "import autoenvscaling.validation.harbor_runner, autoenvscaling.calibration.solver\n"
    "import autoenvscaling.evals.pi_agent, autoenvscaling.evals.terminal_bench\n"
    "root = Path(sys.argv[1])\n"
    "assert Path(autoenvscaling.__file__).resolve() == root / 'autoenvscaling' / '__init__.py', autoenvscaling.__file__\n"
    "assert launcher.REPO_ROOT == root, launcher.REPO_ROOT\n"
    "assert rubric.resolve_rubric('terminal-bench') == root / 'rubrics' / 'terminal-bench.toml'\n"
    "assert harbor_e2b.harbor_environment('d153') == {'import_path': harbor_env.IMPORT_PATH}\n"
    "assert harbor_env.D153BrokerEnvironment.type() == 'd153'\n"
    "print(json.dumps({'harbor': version('harbor'), 'autoenvscaling': version('autoenvscaling')}))\n"
)
# hatchling's PEP 660 hook, run in the tree with the builder venv: the
# editable wheel (a .pth naming the tree, the console scripts and the
# rubrics hatchling force-includes), written to argv[1].
AES_EDITABLE_BUILD = (
    "import sys\n"
    "import hatchling.build\n"
    "print(hatchling.build.build_editable(sys.argv[1]))\n"
)
AES_SCRIPTS = ("aes", "autoenvscaling")


def check_aes_editable_wheel(wheel: Path, tree: Path) -> dict:
    """The editable wheel of ``tree``: one ``.pth`` whose only line is the
    tree, AutoEnvScaling's two console scripts, and no package code of its
    own (only the rubrics hatchling force-includes), so ``autoenvscaling``
    imports from the tree and its repository paths resolve there."""
    import zipfile

    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        pths = [n for n in names if n.endswith(".pth")]
        lines = archive.read(pths[0]).decode().split() if len(pths) == 1 else []
        entry = next((n for n in names if n.endswith(".dist-info/entry_points.txt")), None)
        scripts = archive.read(entry).decode() if entry else ""
    if lines != [str(tree)]:
        raise BuildError(f"{wheel.name}: expected one .pth naming {tree}, found {pths} {lines}")
    code = [n for n in names if n.startswith("autoenvscaling/") and not n.startswith("autoenvscaling/rubrics/")]
    if code:
        raise BuildError(f"{wheel.name} carries package files {code[:5]}; they would shadow the tree")
    missing = [s for s in AES_SCRIPTS if not re.search(rf"^{s} = autoenvscaling\.cli:main$", scripts, re.M)]
    if missing:
        raise BuildError(f"{wheel.name}: console scripts {missing} missing")
    return {"pth": pths[0], "members": len(names)}


def aes_editable_wheel(builder_python: str, tree: Path, out_dir: Path) -> Path:
    """Build AutoEnvScaling's editable wheel in ``tree`` itself (the .pth
    must name the installed tree) and prove the build left the tree as the
    pin has it."""
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True)
    before = tree_files_digest(tree)
    call([builder_python, "-I", "-B", "-c", AES_EDITABLE_BUILD, out_dir], cwd=tree,
         env=build_env(SOURCE_DATE_EPOCH=str(ARCHIVE_MTIME)))
    if tree_files_digest(tree) != before:
        raise BuildError(f"the editable build wrote into {tree}")
    built = sorted(out_dir.glob("autoenvscaling-*.whl"))
    if len(built) != 1:
        raise BuildError(f"expected one AutoEnvScaling editable wheel, found {built}")
    check_aes_editable_wheel(built[0], tree)
    return built[0]


def step_aes(args) -> int:
    """``/opt/venvs/aes``: Harbor 0.23.0 and AutoEnvScaling's closure from
    ``locks/aes.txt``, AutoEnvScaling itself as an editable install of the
    patched tree in ``/opt/rl`` (hatchling's editable wheel, built offline
    with the NeMo Evaluator hatchling closure and editables, all by sha256),
    so its repository paths are the tree's as in the rl venv; the d153
    adapters on the path; ``/opt/venvs/rl/bin/harbor`` links here."""
    pins = load_rl_pins()
    cfg = pins["aes_venv"]
    lock = locks_dir() / cfg["lock"]
    require_complete_lock(lock, "run `build.py lock aes` on the operator host")
    tree = Path(pins["autoenvscaling"]["path"])
    if tree_files_digest(tree) != pins["autoenvscaling"]["patched_tree_sha256"]:
        raise BuildError(f"{tree}: not the patched AutoEnvScaling tree (run the rl step first)")
    builder = SCRATCH / "aes-build-venv"
    call([UV, "venv", "--python", pins["python"], builder], env=build_env())
    breq = SCRATCH / "aes-build.txt"
    breq.write_text("".join(f"{w['name']} @ {w['url']} --hash=sha256:{w['sha256']}\n"
                            for w in load_sources()["nel"]["build_requires"] + cfg["editable_build_requires"]))
    install_locked(str(builder / "bin" / "python"), breq)
    wheel = aes_editable_wheel(str(builder / "bin" / "python"), tree, SCRATCH / "aes-wheel")
    call([UV, "venv", "--python", pins["python"], AES_VENV], env=build_env())
    python = str(AES_VENV / "bin" / "python")
    items = install_locked(python, lock)
    harbor = [i for i in items if normalize(i["name"]) == "harbor"]
    if [(i["url"], i["sha256"]) for i in harbor] != [(cfg["harbor"]["url"], cfg["harbor"]["sha256"])]:
        raise BuildError(f"{lock} names another Harbor than rl-pins.json")
    call([UV, "pip", "install", "--python", python, "--no-deps", "--no-index", "--link-mode", "copy",
          "--no-installer-metadata", wheel], env=build_env())
    check_installed(python, items, extra_names=["autoenvscaling"])
    for script in AES_SCRIPTS:
        if not (AES_VENV / "bin" / script).is_file():
            raise BuildError(f"{AES_VENV}/bin/{script} missing after the editable install")
    (site_packages(python) / D153RL_PTH).write_text(str(tools_dir() / "rl") + "\n")
    for name in cfg["links"]:
        link = RL_VENV / "bin" / name
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(AES_VENV / "bin" / name)
    report = subprocess.run([python, "-I", "-B", "-c", AES_IMPORT_CHECK, str(tree)], capture_output=True, text=True,
                            env=build_env(), cwd=SCRATCH)
    if report.returncode != 0:
        raise BuildError(f"the aes venv import check failed: {report.stderr[-2000:]}")
    versions = json.loads(report.stdout.strip().splitlines()[-1])
    if versions["harbor"] != cfg["harbor"]["version"]:
        raise BuildError(f"the aes venv runs Harbor {versions['harbor']}, pinned {cfg['harbor']['version']}")
    if tree_files_digest(tree) != pins["autoenvscaling"]["patched_tree_sha256"]:
        raise BuildError(f"{tree} changed during the aes step")
    write_json(IMAGE_RECORD / "aes.json", {"lock_sha256": sha256_file(lock), "editable_wheel": wheel.name,
                                           "editable_wheel_sha256": sha256_file(wheel), "tree": str(tree),
                                           "versions": versions,
                                           "links": [str(RL_VENV / "bin" / n) for n in cfg["links"]]})
    log(f"aes: {len(items) + 1} distributions, Harbor {versions['harbor']}, AutoEnvScaling editable from {tree}, "
        f"links {cfg['links']} in {RL_VENV}/bin")
    return 0


# == The Pi runtime layer ==


def sri_matches(data: bytes, integrity: str) -> bool:
    """npm's integrity string (``sha512-<base64>``, several separated by
    spaces): true when one sha512 or sha256 entry matches ``data``."""
    for item in integrity.split():
        algo, _, value = item.partition("-")
        if algo in ("sha512", "sha256") and base64.b64encode(hashlib.new(algo, data).digest()).decode() == value:
            return True
    return False


def npm_entry_fits(entry: dict, platform: dict) -> bool:
    """A shrinkwrap entry installs on this platform (npm's ``os``/``cpu``
    rules; ``libc`` is left open so both glibc and musl builds ship)."""
    for key in ("os", "cpu"):
        allowed = entry.get(key)
        if not allowed:
            continue
        if any(a.startswith("!") for a in allowed):
            if f"!{platform[key]}" in allowed:
                return False
        elif platform[key] not in allowed:
            return False
    return True


def pi_closure(shrinkwrap: dict, pi: dict) -> list[dict]:
    """The packages of the Pi package's shrinkwrap that the layer installs:
    ``{"path", "url", "integrity"}`` per entry, platform filtered, dev entries
    dropped, every URL on the pinned registry and every entry pinned by an
    integrity (the shrinkwrap's own or ``integrity_overrides``)."""
    if shrinkwrap.get("lockfileVersion") not in (2, 3):
        raise BuildError("the Pi shrinkwrap is not lockfile version 2 or 3")
    out = []
    for path, entry in sorted(shrinkwrap["packages"].items()):
        if not path or entry.get("dev") or entry.get("link"):
            continue
        if not path.startswith("node_modules/") or ".." in path.split("/"):
            raise BuildError(f"unexpected shrinkwrap path {path!r}")
        if not npm_entry_fits(entry, pi["platform"]):
            continue
        url = entry.get("resolved", "")
        integrity = entry.get("integrity") or pi["integrity_overrides"].get(path)
        if not url.startswith(pi["registry"]) or not integrity:
            raise BuildError(f"{path}: not pinned by the registry and an integrity ({url!r}, {integrity!r})")
        out.append({"path": path, "url": url, "integrity": integrity, "bin": entry.get("bin") or {}})
    unused = set(pi["integrity_overrides"]) - {e["path"] for e in out}
    if unused:
        raise BuildError(f"integrity_overrides name entries the closure does not install: {sorted(unused)}")
    return out


def extract_npm_tarball(archive: Path, dest: Path) -> None:
    """An npm package tarball into ``dest`` (its single top directory, often
    ``package/``, stripped)."""
    with tarfile.open(archive) as source:
        tops = {Path(m.name).parts[0] for m in source.getmembers() if Path(m.name).parts}
    if len(tops) != 1:
        raise BuildError(f"{archive}: {len(tops)} top level entries")
    safe_extract(archive, dest, strip=1)


def pack_layer(root: Path, archive: Path, mtime: int) -> dict:
    """``root`` as a reproducible tar.gz: sorted entries, owner 0, fixed
    mtime, modes kept (755 for directories and executables, else 644),
    links kept; arcnames relative to ``root``."""
    entries = sorted(p for p in root.rglob("*"))
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path in entries:
            info = tar.gettarinfo(str(path), arcname=path.relative_to(root).as_posix())
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = mtime
            if info.isdir():
                info.mode = 0o755
            elif info.isreg():
                info.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            if info.isreg():
                with open(path, "rb") as stream:
                    tar.addfile(info, stream)
            else:
                tar.addfile(info)
    data = gzip.compress(raw.getvalue(), mtime=0)
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(data)
    return {"sha256": sha256_bytes(data), "size": len(data), "entries": len(entries)}


def assemble_pi_layer(pi: dict, work: Path, fetch=download) -> tuple[Path, dict]:
    """The layer tree below ``work/root`` (the layer root at its absolute
    path made relative): Node.js, then the Pi package under the Node prefix's
    global ``lib/node_modules`` with its shrinkwrap closure nested below it,
    as a global install with that shrinkwrap lays them out, and the bin link."""
    node, pkg = pi["node"], pi["pi"]
    root = work / "root"
    if root.exists():
        shutil.rmtree(root)
    prefix = root / pi["layer"]["root"].lstrip("/")
    node_tar = fetch(node["url"], work / "dl" / Path(node["url"]).name, sha256=node["sha256"], size=node["size"])
    safe_extract(node_tar, prefix, strip=1)
    pkg_tar = fetch(pkg["url"], work / "dl" / Path(pkg["url"]).name, sha256=pkg["sha256"], size=pkg["size"])
    if not sri_matches(Path(pkg_tar).read_bytes(), pkg["integrity"]):
        raise BuildError(f"{pkg['url']}: integrity differs from the pin")
    package_dir = prefix / "lib" / "node_modules" / pkg["package"]
    extract_npm_tarball(Path(pkg_tar), package_dir)
    shrink = package_dir / "npm-shrinkwrap.json"
    if sha256_file(shrink) != pkg["shrinkwrap_sha256"]:
        raise BuildError("the Pi package's shrinkwrap differs from its pin")
    closure = pi_closure(json.loads(shrink.read_text()), pi)
    for entry in closure:
        target = work / "dl" / (hashlib.sha256(entry["url"].encode()).hexdigest()[:16] + ".tgz")
        fetch(entry["url"], target)
        if not sri_matches(target.read_bytes(), entry["integrity"]):
            raise BuildError(f"{entry['url']}: integrity differs from the shrinkwrap")
        extract_npm_tarball(target, package_dir / entry["path"])
    manifest = json.loads((package_dir / "package.json").read_text())
    if manifest.get("version") != pkg["version"] or manifest.get("name") != pkg["package"]:
        raise BuildError(f"the Pi package is {manifest.get('name')} {manifest.get('version')}")
    script = package_dir / manifest["bin"][pkg["bin"]]
    script.chmod(0o755)
    link = prefix / "bin" / pkg["bin"]
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(os.path.relpath(script, link.parent))
    return root, {"packages": len(closure), "bin": str(link.relative_to(root))}


def step_pi(args) -> int:
    """The Pi runtime layer (``rl/pi-layer.json``): assembled, run once from
    the build scratch (``node --version``, ``pi --version``, no network),
    packed reproducibly into ``/opt/d153/pi-layer``. The node runtime stays
    inside the archive; nothing is installed on the image's path."""
    pi = load_pi_pins()
    work = SCRATCH / "pi"
    root, info = assemble_pi_layer(pi, work)
    prefix = root / pi["layer"]["root"].lstrip("/")
    home = work / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = {"PATH": f"{prefix / 'bin'}:/usr/bin:/bin", "HOME": str(home), "NO_UPDATE_NOTIFIER": "1"}
    got_node = subprocess.run([prefix / "bin" / "node", "--version"], capture_output=True, text=True, env=env,
                              check=True).stdout.strip()
    got_pi = subprocess.run([prefix / "bin" / pi["pi"]["bin"], "--version"], capture_output=True, text=True, env=env,
                            check=True).stdout.strip().splitlines()[-1].strip()
    if (got_node, got_pi) != (pi["node"]["version"], pi["pi"]["version"]):
        raise BuildError(f"the layer runs node {got_node} and pi {got_pi}")
    packed = pack_layer(root, PI_LAYER_DIR / pi["layer"]["archive"], int(pi["layer"]["mtime"]))
    record = {"format": 1, "archive": pi["layer"]["archive"], **packed, "root": pi["layer"]["root"],
              "node": got_node, "pi": got_pi, "packages": info["packages"], "bin": info["bin"],
              "apply": "unpack at the file system root of the sandbox (tar -xzf <archive> -C /)"}
    write_json(PI_LAYER_DIR / "pi-layer.json", record)
    os.chmod(PI_LAYER_DIR, 0o755)
    write_json(IMAGE_RECORD / "pi-layer.json", record)
    log(f"pi: node {got_node}, pi {got_pi}, {info['packages']} packages, {packed['size']} bytes")
    return 0


def step_rl_check(args) -> int:
    """The RL stack's CPU self test (``/opt/task-tools/rl/selftest.sh``)."""
    pins = load_rl_pins()
    out = subprocess.run(["bash", pins["selftest"]], capture_output=True, text=True, env=build_env())
    (IMAGE_RECORD / "rl-selftest.txt").write_text(out.stdout + out.stderr)
    for line in out.stdout.splitlines():
        if line.startswith("selftest "):
            log(line)
    if out.returncode != 0:
        raise BuildError(f"the RL self test failed ({out.returncode} checks): {out.stdout[-3000:]}")
    return 0


# == Host side: facts of the Miles image and the locks made from them ==

ELF_FAMILIES = ("GLIBC", "GLIBCXX", "CXXABI")


def version_tuple(value: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"[0-9]+", value))


def elf_needs_max(paths) -> dict:
    """The highest version of each glibc, libstdc++ and C++ ABI family that
    the ELF files need, e.g. ``{"GLIBC": "2.38", "GLIBCXX": "3.4.32"}``."""
    best: dict[str, str] = {}
    for path in paths:
        for versions in elf_versions(path)["needed"].values():
            for item in versions:
                family, _, number = item.partition("_")
                if family in ELF_FAMILIES and number and re.fullmatch(r"[0-9.]+", number):
                    if family not in best or version_tuple(number) > version_tuple(best[family]):
                        best[family] = number
    return best


def elf_fits(needs: dict, expect: dict) -> bool:
    limits = {"GLIBC": expect["glibc"], "GLIBCXX": expect["glibcxx"], "CXXABI": expect["cxxabi"]}
    return all(version_tuple(v) <= version_tuple(limits[k]) for k, v in needs.items())


FACTS_FORMAT = 2
FACTS_SITE = "/usr/local/lib/python3.12/dist-packages"  # the Miles image's pip site (rl-pins facts_site)
# The CUDA driver stub of a toolkit (the Work toolkit in the task image, the
# image's own elsewhere): the ext survey links libcuda.so.1 and the NVML
# library to it when no driver is mounted, so a module that links the driver
# loads on a CPU node too (CUDA calls into the stub fail; loading does not).
CUDA_STUB_DIRS = ("/opt/cuda-work/lib64/stubs", "/usr/local/cuda/lib64/stubs",
                  "/usr/local/cuda/targets/x86_64-linux/lib/stubs")
CUDA_STUBS = {"libcuda.so.1": "libcuda.so", "libnvidia-ml.so.1": "libnvidia-ml.so"}
EXT_ITEM_TIMEOUT = 300  # seconds one dlopen or import may take before it counts as hung
UNTRACKED_SHOWN = 400


def record_rows(text: str) -> list[tuple[str, str]]:
    """``(path, hash)`` of each RECORD row (the hash may be empty)."""
    import csv

    return [(row[0], row[1]) for row in csv.reader(io.StringIO(text or "")) if len(row) >= 2]


def record_digest(rows) -> tuple[str, int]:
    """sha256 over the sorted ``path,hash`` rows of a RECORD that name the
    distribution's own files in the site: ``*.dist-info``, ``.pyc``, files
    outside the site (scripts, headers, data) and unhashed rows are left out,
    and a wheel's ``<name>.data/purelib/`` or ``platlib/`` prefix is dropped,
    so an installed distribution's RECORD and its wheel's give one value."""
    keep = []
    for path, digest in rows:
        if not digest or path.startswith(("../", "/")) or path.endswith(".pyc"):
            continue
        first = path.split("/", 1)[0]
        if first.endswith(".dist-info"):
            continue
        if first.endswith(".data"):
            parts = path.split("/", 2)
            if len(parts) != 3 or parts[1] not in ("purelib", "platlib"):
                continue
            path = parts[2]
        keep.append(f"{path},{digest}")
    keep.sort()
    return sha256_bytes("\n".join(keep).encode()), len(keep)


def file_record_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return "sha256=" + base64.urlsafe_b64encode(digest.digest()).rstrip(b"=").decode()


def record_drift(site: Path, rows) -> dict:
    """The distribution's files in ``site`` that differ from its RECORD
    (changed after the install, as the Miles Dockerfile patches Transformer
    Engine) or are gone."""
    changed, missing = [], []
    for path, digest in rows:
        if not digest.startswith("sha256=") or path.startswith(("../", "/")) or path.endswith(".pyc") \
                or path.split("/", 1)[0].endswith(".dist-info"):
            continue
        file = Path(site) / path
        if not file.is_file():
            missing.append(path)
        elif file_record_hash(file) != digest:
            changed.append(path)
    return {"changed": sorted(changed), "missing": sorted(missing)}


def ext_top_module(rel: Path) -> str | None:
    """The top-level module an ELF file below a site belongs to: its package
    directory, or the extension module itself at the top level; None for
    auditwheel's ``*.libs`` directories and plain libraries."""
    parts = Path(rel).parts
    if len(parts) > 1:
        return parts[0] if parts[0].isidentifier() else None
    name = parts[0]
    if re.search(r"\.(cpython-[0-9]+[^.]*|abi3)\.so$", name) or re.fullmatch(r"[A-Za-z_]\w*\.so", name):
        module = name.split(".", 1)[0]
        return module if module.isidentifier() else None
    return None


def cuda_stub_dir(work: Path, stub_dirs=CUDA_STUB_DIRS) -> Path | None:
    """A directory with ``libcuda.so.1`` and ``libnvidia-ml.so.1`` linked to
    the first toolkit stub directory found, for the end of LD_LIBRARY_PATH
    (a mounted driver earlier on the path still wins)."""
    stubs = next((Path(d) for d in stub_dirs if (Path(d) / "libcuda.so").is_file()), None)
    if stubs is None:
        return None
    links = Path(work) / "cuda-stubs"
    links.mkdir(parents=True, exist_ok=True)
    for name, target in CUDA_STUBS.items():
        if (stubs / target).is_file() and not (links / name).exists():
            (links / name).symlink_to(stubs / target)
    return links


# The worker reports on its own copy of stdout and points file descriptor 1
# and sys.stdout at stderr first: a library that prints while it loads (an
# empty line from one of the Miles site's modules stopped a survey with a
# JSON error, 2026-11-04) cannot interleave with the reports. A worker that
# replaces a crashed one starts bare, as in the survey that recorded the Miles
# image's reference failures (locks/rl-builds.json), so the same items load in
# the same company: one that imported torch first made sgl_kernel's sm90
# library abort beside the sm100 one, and its own replacement then lacked the
# CUTLASS DSL runtime the earlier worker had loaded, so two tokenspeed_mla
# kernels failed (reviewer probe job 418182, 2026-11-05).
EXT_SURVEY_WORKER = r"""
import ctypes, importlib, json, os, sys
items = json.load(open(sys.argv[1]))
if sys.argv[2] not in sys.path:  # the interpreter's own site already is; a site checked from outside is not
    sys.path.append(sys.argv[2])
sys.stdout.flush()
report = os.fdopen(os.dup(1), "w")
os.dup2(2, 1)
sys.stdout = sys.stderr
def say(**fields):
    report.write(json.dumps(fields) + "\n")
    report.flush()
for kind, target in items:
    say(start=[kind, target])
    try:
        if kind == "dlopen":
            ctypes.CDLL(target, mode=os.RTLD_NOW)
        else:
            importlib.import_module(target)
        say(ok=[kind, target])
    except BaseException as error:
        say(fail=[kind, target, (type(error).__name__ + ": " + str(error))[:400]])
"""


def _read_line(fd: int, buffer: bytearray, timeout: float) -> bytes | None:
    """One line from ``fd`` (b"" at the end), None after ``timeout`` seconds without one."""
    import select

    while b"\n" not in buffer:
        ready, _, _ = select.select([fd], [], [], timeout)
        if not ready:
            return None
        chunk = os.read(fd, 1 << 16)
        if not chunk:
            line, buffer[:] = bytes(buffer), b""
            return line
        buffer.extend(chunk)
    line, _, rest = bytes(buffer).partition(b"\n")
    buffer[:] = rest
    return line + b"\n"


def ext_survey(python: str, site: Path, work: Path, *, timeout: float = EXT_ITEM_TIMEOUT,
               stub_dirs=CUDA_STUB_DIRS) -> dict:
    """Load every ELF file below ``site`` with ``dlopen(RTLD_NOW)`` (every
    needed library found, every symbol bound) and import every top-level
    module that has one, with ``python`` and torch imported first, in a
    worker that is restarted after a crash or a hang (that item fails).
    Returns the failures by site relative path and by module name."""
    site, work = Path(site), Path(work)
    work.mkdir(parents=True, exist_ok=True)
    libs = list(site_libraries(site))
    modules = sorted({m for m in (ext_top_module(p.relative_to(site)) for p in libs) if m})
    items = ([["import", "torch"]] if "torch" in modules else []) + [["dlopen", str(p)] for p in libs]
    items += [["import", m] for m in modules if m != "torch"]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", HF_HUB_OFFLINE="1",
               TRANSFORMERS_OFFLINE="1")
    stubs = cuda_stub_dir(work, stub_dirs)
    if stubs is not None:
        env["LD_LIBRARY_PATH"] = ":".join(p for p in (env.get("LD_LIBRARY_PATH", ""), str(stubs)) if p)
    failures: dict[str, dict] = {"dlopen": {}, "import": {}}

    def key(kind, target):
        return str(Path(target).relative_to(site)) if kind == "dlopen" else target

    pending, restarts = items, 0
    while pending:
        listing = work / "ext-items.json"
        listing.write_text(json.dumps(pending))
        proc = subprocess.Popen([python, "-I", "-B", "-c", EXT_SURVEY_WORKER, str(listing), str(site)],
                                stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=env, cwd=work)
        buffer, current, finished, reason = bytearray(), None, 0, None
        while True:
            line = _read_line(proc.stdout.fileno(), buffer, timeout)
            if line is None:
                proc.kill()
                reason = f"no result within {int(timeout)} s"
                break
            if not line:
                reason = f"the worker ended with status {proc.wait()}"
                break
            try:
                message = json.loads(line)
            except ValueError:
                message = None
            if not isinstance(message, dict):
                continue  # not a report (the worker sends only JSON objects, one per line)
            if "start" in message:
                current = message["start"]
                continue
            finished, current = finished + 1, None
            if "fail" in message:
                kind, target, error = message["fail"]
                failures[kind][key(kind, target)] = error
        proc.wait()
        proc.stdout.close()
        if current is not None:
            failures[current[0]][key(*current)] = f"crashed or hung: {reason}"
            finished += 1
            restarts += 1
        elif finished < len(pending):
            raise BuildError(f"the ext survey worker stopped before any item ({reason})")
        pending = pending[finished:]
    return {"python": python, "site": str(site), "libraries": len(libs), "modules": len(modules),
            "cuda_stubs": stubs is not None, "restarts": restarts,
            "failures": {k: dict(sorted(v.items())) for k, v in failures.items()}}


def rl_facts(args) -> int:
    """Facts of the image this interpreter runs in (the operator kit's Miles
    SIF): OS, glibc, CUDA, the kit's manifest, and every distribution with
    its installer, wheel tags, direct URL record, RECORD digest, files that
    differ from its RECORD and what its compiled modules need; the files of
    the pip site no RECORD names; the ext survey of that site. Standard
    library only; writes JSON for ``lock rl``."""
    import importlib.metadata as metadata
    import platform
    import tempfile

    site_root = Path(getattr(args, "site", None) or FACTS_SITE)
    rows, recorded = [], set()
    for dist in metadata.distributions():
        base = Path(str(getattr(dist, "_path", "")))
        site = base.parent
        wheel = dist.read_text("WHEEL") or ""
        direct = dist.read_text("direct_url.json")
        record = record_rows(dist.read_text("RECORD") or "")
        if site == site_root:
            recorded.update(os.path.normpath(path) for path, _ in record)
        files = [site / str(f) for f in (dist.files or [])]
        elf = []
        for path in files:
            if re.search(r"\.so(\.[0-9]+)*$", path.name) and path.is_file() and not path.is_symlink():
                with open(path, "rb") as stream:
                    if stream.read(4) == b"\x7fELF":
                        elf.append(path)
        try:
            needs, unreadable = elf_needs_max(elf), []
        except (BuildError, ValueError, IndexError, OSError) as error:
            needs, unreadable = {}, [f"{type(error).__name__}: {error}"]
        digest, count = record_digest(record) if record else (None, 0)
        rows.append({"name": dist.metadata["Name"], "version": dist.version, "site": str(site),
                     "installer": (dist.read_text("INSTALLER") or "").strip(),
                     "wheel_tags": [line.split(":", 1)[1].strip() for line in wheel.splitlines()
                                    if line.startswith("Tag:")],
                     "direct_url": json.loads(direct) if direct else None,
                     "record_sha256": digest, "record_files": count,
                     "drift": record_drift(site, record) if record and site == site_root else None,
                     "elf_files": len(elf), "elf_needs": needs, "elf_unreadable": unreadable})
    untracked = []
    if site_root.is_dir():
        for path in sorted(site_root.rglob("*")):
            rel = path.relative_to(site_root)
            if path.is_dir() or "__pycache__" in rel.parts or rel.parts[0].endswith((".dist-info", ".egg-info")):
                continue
            if os.path.normpath(str(rel)) not in recorded:
                untracked.append(str(rel))
    os_release = {}
    if Path("/etc/os-release").is_file():
        for line in Path("/etc/os-release").read_text().splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                os_release[key] = value.strip('"')
    cuda = Path("/usr/local/cuda/version.json")
    kit = Path("/opt/lightning-rl/manifest.json")
    try:
        glibc = os.confstr("CS_GNU_LIBC_VERSION")
    except (ValueError, OSError, AttributeError):  # not a glibc system
        glibc = " ".join(platform.libc_ver()).strip() or None
    survey = None
    if getattr(args, "ext_survey", True) and site_root.is_dir():
        with tempfile.TemporaryDirectory(prefix="d153-ext-") as work:
            survey = ext_survey(sys.executable, site_root, Path(work))
    facts = {"format": FACTS_FORMAT, "site": str(site_root), "python": platform.python_version(), "glibc": glibc,
             "os_release": {k: os_release.get(k) for k in ("ID", "VERSION_ID", "PRETTY_NAME")},
             "cuda": json.loads(cuda.read_text()) if cuda.is_file() else None,
             "kit_manifest": json.loads(kit.read_text()) if kit.is_file() else None,
             "untracked": {"count": len(untracked), "shown": untracked[:UNTRACKED_SHOWN]},
             "ext_survey": survey,
             "distributions": sorted(rows, key=lambda r: (normalize(r["name"]), r["site"]))}
    Path(args.out).write_text(json.dumps(facts, indent=1, sort_keys=True) + "\n")
    log(f"rl-facts: {len(rows)} distributions, glibc {facts['glibc']}, python {facts['python']}, "
        f"{len(untracked)} untracked files, ext survey "
        f"{'skipped' if survey is None else sum(len(v) for v in survey['failures'].values())} failures")
    return 0


def simple_index_files(index: str, name: str) -> list[dict]:
    """Files of a PEP 503 simple index page (the cu130 PyTorch index):
    ``{"filename", "url", "sha256"}`` from the links' sha256 fragments."""
    import urllib.parse

    url = f"{index.rstrip('/')}/{normalize(name)}/"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "d153-lock"}), timeout=60) as r:
        page = r.read().decode()
    files = []
    for href, digest in re.findall(r'href="([^"#]+)#sha256=([0-9a-f]{64})"', page):
        full = urllib.parse.urljoin(url, href)
        files.append({"filename": urllib.parse.unquote(full.rsplit("/", 1)[1]), "url": full, "sha256": digest})
    return files


class RangeUnsupported(BuildError):
    """The server answered a range request with the whole file."""


class HttpRangeFile(io.RawIOBase):
    """A seekable, read only view of a remote file through HTTP range
    requests, so ``zipfile`` reads a wheel's RECORD without the whole wheel.
    The first request (the last 64 KiB) learns the size and the final URL
    after redirects; that tail serves the central directory. Some hosts
    refuse that suffix range (MEASURED 2026-11-04: PyPI's file host answers
    416 when the wheel is smaller than the suffix, GitHub's release asset
    host 501 to any suffix): then one byte gives the size and the tail is
    asked for by offsets; a host that refuses those too counts as no ranges,
    and the caller reads the whole file."""

    def __init__(self, url: str, *, opener=None, timeout: int = 120):
        import urllib.error

        super().__init__()
        self._open = opener or urllib.request.urlopen
        self.url, self.pos, self.timeout = url, 0, timeout
        try:
            data, total, final = self._range("bytes=-65536")
        except urllib.error.HTTPError as error:
            if error.code not in (416, 501):
                raise
            try:
                _, total, self.url = self._range("bytes=0-0")
                data, total, final = self._range(f"bytes={max(0, total - 65536)}-{total - 1}")
            except urllib.error.HTTPError as again:
                raise RangeUnsupported(f"{url}: status {error.code} to the tail range request and "
                                       f"{again.code} to ranges by offset") from None
        self.size, self.url = total, final
        self._tail_start, self._tail = total - len(data), data

    def _range(self, value: str):
        request = urllib.request.Request(self.url, headers={"User-Agent": "d153-lock", "Range": value})
        with self._open(request, timeout=self.timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            if status != 206:
                raise RangeUnsupported(f"{self.url}: status {status} to a range request")
            match = re.match(r"bytes (\d+)-(\d+)/(\d+)$", response.headers.get("Content-Range", ""))
            if not match:
                raise BuildError(f"{self.url}: no Content-Range in the answer")
            return response.read(), int(match.group(3)), response.geturl()

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=io.SEEK_SET):
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self.pos, io.SEEK_END: self.size}[whence]
        self.pos = max(0, base + offset)
        return self.pos

    def readinto(self, buffer):
        want = min(len(buffer), self.size - self.pos)
        if want <= 0:
            return 0
        if self.pos >= self._tail_start:
            at = self.pos - self._tail_start
            chunk = self._tail[at:at + want]
        else:
            chunk, _, _ = self._range(f"bytes={self.pos}-{self.pos + want - 1}")
        buffer[:len(chunk)] = chunk
        self.pos += len(chunk)
        return len(chunk)


def remote_wheel_record(url: str, *, opener=None) -> list[tuple[str, str]]:
    """The RECORD rows of the wheel at ``url`` (range requests, or the whole
    file when the server has no ranges)."""
    import tempfile
    import zipfile

    with tempfile.TemporaryFile() as spool:
        try:
            stream = io.BufferedReader(HttpRangeFile(url, opener=opener), 1 << 16)
        except RangeUnsupported:
            request = urllib.request.Request(url, headers={"User-Agent": "d153-lock"})
            with (opener or urllib.request.urlopen)(request, timeout=600) as response:
                shutil.copyfileobj(response, spool, 1 << 20)
            spool.seek(0)
            stream = spool
        with zipfile.ZipFile(stream) as archive:
            names = [n for n in archive.namelist() if n.count("/") == 1 and n.endswith(".dist-info/RECORD")]
            if len(names) != 1:
                raise BuildError(f"{url}: {len(names)} top-level dist-info RECORD files")
            return record_rows(archive.read(names[0]).decode())


def remote_sha256(url: str, *, opener=None) -> str:
    digest = hashlib.sha256()
    request = urllib.request.Request(url, headers={"User-Agent": "d153-lock"})
    try:
        with (opener or urllib.request.urlopen)(request, timeout=600) as response:
            for block in iter(lambda: response.read(1 << 20), b""):
                digest.update(block)
    except OSError as error:
        raise BuildError(f"download of {url} failed: {error}") from None
    return digest.hexdigest()


def archive_sha256(direct: dict) -> str | None:
    """The sha256 pip recorded for an archive install, if any."""
    info = direct.get("archive_info") or {}
    if (info.get("hashes") or {}).get("sha256"):
        return info["hashes"]["sha256"]
    algorithm, _, value = (info.get("hash") or "").partition("=")
    return value if algorithm == "sha256" and value else None


def release_tuple(version: str) -> tuple:
    match = re.match(r"([0-9]+(?:\.[0-9]+)*)", version)
    return tuple(int(x) for x in match.group(1).split(".")) if match else ()


def parse_requirement(text: str) -> tuple[str, list[tuple[str, str]]]:
    """``name`` and ``[(operator, version), ...]`` of a plain requirement such
    as ``setuptools<80.0.0`` or ``setuptools >= 49.4.0`` (no extras or
    markers: the build requirements of rl-pins.json)."""
    match = re.fullmatch(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(.*?)\s*", text)
    if not match:
        raise BuildError(f"cannot read the requirement {text!r}")
    specs = []
    for part in filter(None, (p.strip() for p in match.group(2).split(","))):
        spec = re.fullmatch(r"(==|!=|>=|<=|~=|>|<)\s*([0-9][0-9A-Za-z.+*]*)", part)
        if not spec:
            raise BuildError(f"cannot read the version spec {part!r} of {text!r}")
        specs.append((spec.group(1), spec.group(2)))
    return normalize(match.group(1)), specs


def version_satisfies(version: str, specs) -> bool:
    have = release_tuple(version)
    for op, want in specs:
        if want.endswith(".*"):
            prefix = release_tuple(want[:-2])
            hit = have[:len(prefix)] == prefix
            if (op == "==" and not hit) or (op == "!=" and hit):
                return False
            continue
        target = release_tuple(want)
        width = max(len(have), len(target))
        a, b = have + (0,) * (width - len(have)), target + (0,) * (width - len(target))
        ok = {"==": a == b, "!=": a != b, ">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b,
              "~=": a >= b and a[:max(len(target) - 1, 1)] == b[:max(len(target) - 1, 1)]}[op]
        if not ok:
            return False
    return True


def rl_facts_problems(facts: dict, pins: dict) -> list[str]:
    """Why ``facts`` are not the pinned Miles image under the operator kit
    (an empty list when they are)."""
    ref = pins["reference_image"]
    problems = []
    if facts.get("format") != FACTS_FORMAT:
        problems.append(f"facts format {facts.get('format')}, lock rl reads {FACTS_FORMAT} (rerun rl-facts)")
    if facts.get("site") not in (None, ref["facts_site"]):
        problems.append(f"the facts describe the site {facts.get('site')}, not {ref['facts_site']}")
    kit = facts.get("kit_manifest") or {}
    if not kit:
        problems.append("no kit manifest (/opt/lightning-rl/manifest.json): run rl-facts in the operator kit's SIF")
    else:
        if kit.get("ok") is not True:
            problems.append(f"the kit manifest is not ok: {kit.get('problems')}")
        if kit.get("base_image") != ref["ref"]:
            problems.append(f"the kit was built on {kit.get('base_image')}, not {ref['ref']}")
    if not str(facts.get("python") or "").startswith(pins["expect"]["python"] + "."):
        problems.append(f"python {facts.get('python')}, the Miles image has {pins['expect']['python']}")
    osr = facts.get("os_release") or {}
    want_os = ref["os_release"]
    if (osr.get("ID"), osr.get("VERSION_ID")) != (want_os["ID"], want_os["VERSION_ID"]):
        problems.append(f"os {osr.get('ID')} {osr.get('VERSION_ID')}, the Miles image is "
                        f"{want_os['ID']} {want_os['VERSION_ID']}")
    names = {normalize(r["name"]) for r in facts.get("distributions", []) if r.get("site") == ref["facts_site"]}
    for name in ref["kit_adds"]:
        if normalize(name) not in names:
            problems.append(f"{name} is not in the facts' site (the kit's SIF adds it)")
    if not isinstance(facts.get("ext_survey"), dict):
        problems.append("no ext survey in the facts (rerun rl-facts without --no-ext-survey)")
    return problems


def rl_lock_plan(facts: dict, pins: dict, *, pypi=None, simple=None, wheel_record=None, fetch_sha256=None) -> dict:
    """What ``lock rl`` writes, from the Miles image's facts: wheel lines,
    source builds, unresolved names, distributions left out and skipped
    system packages.

    Each distribution of the image's pip site (``facts_site``) except the
    pinned sources and ``lock.left_out``: one whose files the image changed
    after installing it stays unresolved unless ``lock.accepted_modifications``
    names it; ``wheel_overrides`` picks a file by URL; a VCS install becomes a
    source build from its commit (and subdirectory); a local directory
    install or a local file needs ``build_recipes.<name>.source`` (or, for a
    file, a ``lock.local_wheel_sources`` prefix); an index install takes the
    index's file with the image's own wheel tags (the cu130 index for the
    torch family, PyPI uploaded before ``lock.exclude_newer`` for the rest).
    Every wheel taken must have the image's RECORD (a fork or another
    index's build of the same version does not); a distribution whose
    compiled files need more than glibc 2.35, or that the image compiled
    itself, is rebuilt from ``build_recipes.<name>.source`` or its PyPI sdist.
    Last, every build requirement of the sources and the builds must be in
    the lock at a version its spec allows."""
    pypi = pypi or pypi_files
    simple = simple or simple_index_files
    wheel_record = wheel_record or remote_wheel_record
    fetch_sha256 = fetch_sha256 or remote_sha256
    tags = target_tags()
    lock_cfg = pins["lock"]
    cutoff = lock_cfg["exclude_newer"]
    site = pins["reference_image"]["facts_site"]
    built_here = {normalize(s["distribution"]) for s in pins["sources"].values()}
    recipes = {normalize(k): v for k, v in pins.get("build_recipes", {}).items()}
    overrides = {normalize(k): v for k, v in pins.get("wheel_overrides", {}).items()}
    left_cfg = {normalize(k): v for k, v in lock_cfg.get("left_out", {}).items()}
    accepted = {normalize(k): v for k, v in lock_cfg.get("accepted_modifications", {}).items()}
    local_sources = lock_cfg.get("local_wheel_sources", {})
    torch_family = {normalize(n) for n in pins["torch_index_packages"]}
    locked: dict[str, tuple[str, str]] = {}
    builds, unresolved, system, left = [], [], [], []

    def record_problem(row: dict, url: str) -> str | None:
        if not row.get("record_sha256"):
            return "the Miles image has no RECORD for it"
        try:
            got, count = record_digest(wheel_record(url))
        except (OSError, ValueError, BuildError) as error:
            return f"its RECORD could not be read ({error})"
        if got != row["record_sha256"]:
            return f"its RECORD ({count} files) differs from the image's ({row.get('record_files')} files)"
        return None

    for row in facts["distributions"]:
        name, version = normalize(row["name"]), row["version"]
        if row["site"] != site:
            system.append({"name": name, "version": version, "site": row["site"]})
            continue
        if name in built_here:
            continue
        if name in left_cfg:
            left.append({"name": name, "version": version, "why": left_cfg[name]})
            continue
        recipe = recipes.get(name) or {}
        env = recipe.get("env", {})

        def unresolve(why, name=name, version=version):
            unresolved.append({"name": name, "version": version, "why": why})

        def build(source, origin, name=name, version=version, env=env, recipe=recipe):
            entry = {"name": name, "version": version, "source": source, "env": env, "origin": origin}
            if recipe.get("build_requires"):
                entry["build_requires"] = recipe["build_requires"]
            if recipe.get("links"):
                entry["links"] = recipe["links"]
            if recipe.get("copies"):
                entry["copies"] = recipe["copies"]
            if recipe.get("patches"):
                if source.get("kind") != "git":
                    raise BuildError(f"build_recipes.{name}.patches: a patch applies to a git source only")
                entry["patches"] = [{"file": e["file"], "sha256": e["sha256"]} for e in recipe["patches"]]
                for patch in entry["patches"]:
                    check_patch(patch)
            builds.append(entry)

        def build_or_unresolve(why, sdists=(), recipe=recipe, name=name):
            if recipe.get("source"):
                build(recipe["source"], "build_recipes source")
            elif len(sdists) == 1:
                build({"kind": "sdist", "url": sdists[0]["url"], "sha256": sdists[0]["sha256"]}, "PyPI sdist")
            else:
                unresolve(f"{why}; give build_recipes.{name}.source, a wheel_overrides entry or a lock.left_out reason")

        drift = row.get("drift") or {}
        changed = list(drift.get("changed") or []) + list(drift.get("missing") or [])
        if changed and name not in accepted:
            unresolve(f"{len(changed)} files differ from its RECORD in the Miles image (changed after the install: "
                      f"{changed[:3]}); name it in lock.accepted_modifications with a reason, or pin a patched source")
            continue
        direct = row.get("direct_url") or {}
        if name in overrides:
            item = overrides[name]
            if item["version"] != version:
                unresolve(f"override is {item['version']}")
                continue
            problem = None if item.get("accept_record_difference") else record_problem(row, item["url"])
            if problem:
                unresolve(f"wheel_overrides file {item['url']}: {problem} (accept_record_difference with a reason "
                          "takes it anyway)")
            else:
                locked[name] = (version, f"{name} @ {item['url']} --hash=sha256:{item['sha256']}")
            continue
        if direct.get("vcs_info"):
            if recipe.get("source"):
                build(recipe["source"], "build_recipes source")
                continue
            commit = direct["vcs_info"].get("commit_id", "")
            repo = re.sub(r"^(?:git\+)?https://github\.com/|\.git$", "", direct.get("url", ""))
            if re.fullmatch(r"[0-9a-f]{40}", commit) and re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
                source = {"kind": "git", "repo": repo, "commit": commit}
                if direct.get("subdirectory"):
                    source["subdirectory"] = direct["subdirectory"]
                build(source, "VCS install")
            else:
                unresolve("VCS install without a GitHub commit")
            continue
        if direct.get("dir_info") is not None:
            build_or_unresolve(f"installed from a local directory ({direct.get('url')})")
            continue
        local_build = any(t.endswith("linux_x86_64") and "manylinux" not in t for t in row.get("wheel_tags", []))
        # Conservative: what the image's own files need decides, even when a
        # wheel with an older platform tag exists (a tag can understate it).
        needs_more = bool(row.get("elf_unreadable")) or not elf_fits(row.get("elf_needs") or {}, pins["expect"])
        needs_build = local_build or needs_more
        if direct.get("archive_info") is not None:  # a file built elsewhere: only what its compiled files need counts
            url = direct.get("url", "")
            mapped = next((base + url[len(prefix):] for prefix, base in sorted(local_sources.items())
                           if url.startswith(prefix)), url if url.startswith("https://") else None)
            if mapped is None:
                build_or_unresolve(f"installed from {url}, which no lock.local_wheel_sources prefix maps")
                continue
            want = archive_sha256(direct)
            if not mapped.endswith(".whl"):
                build({"kind": "sdist", "url": mapped, "sha256": want or fetch_sha256(mapped)}, "archive install")
                continue
            if needs_more:
                build_or_unresolve(f"the image's file {mapped.rsplit('/', 1)[1]} needs more than glibc 2.35")
                continue
            problem = record_problem(row, mapped)
            if problem:
                unresolve(f"{mapped}: {problem}")
                continue
            got = fetch_sha256(mapped)
            if want and got != want:
                unresolve(f"{mapped}: sha256 {got} is not the archive hash {want} the image recorded")
                continue
            locked[name] = (version, f"{name} @ {mapped} --hash=sha256:{got}")
            continue
        try:
            if name in torch_family:
                files = [f for f in simple(pins["torch_index"], name) if wheel_version(f["filename"]) == version]
            else:
                files = [f for f in pypi(name, version) if parse_time(f["upload_time"]) <= parse_time(cutoff)]
        except (OSError, ValueError, KeyError) as error:
            unresolve(f"index lookup failed: {error}")
            continue
        wheels = [f for f in files if f["filename"].endswith(".whl")]
        sdists = [f for f in files if f["filename"].endswith((".tar.gz", ".zip"))]
        if local_build:  # compiled in the image from a source distribution: no index file to compare
            build_or_unresolve("built in the Miles image and no single sdist", sdists)
            continue
        image_tags = set(row.get("wheel_tags") or [])
        if not wheels and sdists and image_tags and all(t.endswith("-none-any") for t in image_tags):
            # pure Python with only sdists on the index: pip built the image's wheel from one
            build_or_unresolve("pure Python with sdists but no wheel of this version on the index, and not one sdist",
                               sdists)
            continue
        exact = [f for f in wheels if image_tags and wheel_tag_set(f["filename"]) == image_tags]
        if len(exact) != 1:
            unresolve(f"the index has {len(exact)} files with the image's wheel tags {sorted(image_tags)} (a fork, "
                      "a local build or another index installed it; pin that file in wheel_overrides)")
            continue
        problem = record_problem(row, exact[0]["url"])
        if problem:
            unresolve(f"{exact[0]['filename']} from the index: {problem} (a fork or another index's build of the "
                      "same version; pin the image's file in wheel_overrides)")
            continue
        if needs_build:
            build_or_unresolve("its compiled files need more than glibc 2.35 and no single sdist", sdists)
            continue
        chosen = exact[0] if best_file(exact, tags) is not None else best_file(wheels, tags)
        if chosen is None:
            build_or_unresolve("no wheel for CPython 3.12 on glibc 2.35 and no single sdist", sdists)
            continue
        locked[name] = (version, f"{name} @ {chosen['url']} --hash=sha256:{chosen['sha256']}")
    for name, item in sorted(lock_cfg.get("extra_wheels", {}).items()):
        name = normalize(name)
        if name in locked or any(b["name"] == name for b in builds):
            unresolved.append({"name": name, "version": item["version"],
                               "why": "lock.extra_wheels names a distribution the Miles image already has"})
            continue
        locked[name] = (item["version"], f"{name} @ {item['url']} --hash=sha256:{item['sha256']}")
    groups = {k: v for k, v in lock_cfg.get("build_requirements", {}).items()
              if isinstance(v, list) and (k != "rl-ext" or builds)}
    for entry in builds:
        if entry.get("build_requires"):
            groups[f"rl-ext {entry['name']}"] = entry["build_requires"]
    built = {b["name"]: b["version"] for b in builds}
    for group, requirements in sorted(groups.items()):
        for requirement in requirements:
            rname, specs = parse_requirement(requirement)
            have = locked[rname][0] if rname in locked else None
            if have is None:
                why = (f"build requirement {requirement} of {group} is built in rl-ext, after the sources"
                       if rname in built else f"build requirement {requirement} of {group} is not in the lock; "
                       "add it to lock.extra_wheels")
                unresolved.append({"name": rname, "version": built.get(rname, ""), "why": why})
            elif not version_satisfies(have, specs):
                unresolved.append({"name": rname, "version": have,
                                   "why": f"build requirement {requirement} of {group}: the lock has {have}"})
    return {"lines": sorted(line for _, line in locked.values()), "builds": sorted(builds, key=lambda b: b["name"]),
            "unresolved": sorted(unresolved, key=lambda u: (u["name"], u["why"])), "system": system,
            "left_out": sorted(left, key=lambda e: e["name"])}


def write_rl_lock(plan: dict, facts_sha256: str, out_dir: Path, facts: dict | None = None) -> tuple[Path, Path]:
    facts = facts or {}
    status = "complete" if not plan["unresolved"] else "unresolved"
    kit = facts.get("kit_manifest")
    kit_sha256 = sha256_bytes(json.dumps(kit, sort_keys=True).encode()) if kit else None
    untracked = facts.get("untracked") or {"count": 0, "shown": []}
    survey = facts.get("ext_survey") or {}
    reference = survey.get("failures") or {"dlopen": {}, "import": {}}
    header = lock_header("d153 Work RL venv lock (V3_PLAN.md, WP-v3-2): /opt/venvs/rl", {
        "status": status,
        "from": f"build.py rl-facts of the operator's Miles image, facts sha256 {facts_sha256}",
        "kit manifest sha256": kit_sha256 or "none",
        "target": f"CPython 3.12 x86_64 glibc {PLATFORM_GLIBC[0]}.{PLATFORM_GLIBC[1]}",
        "source builds": f"{len(plan['builds'])} in {RL_BUILDS}",
        "unresolved": " ".join(sorted({u["name"] for u in plan["unresolved"]})) or "none",
        "left out": " ".join(e["name"] for e in plan.get("left_out", [])) or "none",
        "skipped system": " ".join(sorted({s["name"] for s in plan["system"]})) or "none",
        "untracked files in the Miles image's site": f"{untracked['count']} (listed in {RL_BUILDS})",
        "ext survey failures in the Miles image": f"{len(reference.get('dlopen', {}))} dlopen, "
                                                  f"{len(reference.get('import', {}))} import (rl-ext-check skips "
                                                  "exactly these)",
    })
    lock = Path(out_dir) / RL_LOCK
    lock.write_text("\n".join(header + plan["lines"]) + "\n")
    builds = Path(out_dir) / RL_BUILDS
    write_json(builds, {"format": 1, "status": status, "facts_sha256": facts_sha256,
                        "kit_manifest_sha256": kit_sha256, "builds": plan["builds"],
                        "unresolved": plan["unresolved"], "left_out": plan.get("left_out", []),
                        "skipped_system": plan["system"], "untracked": untracked,
                        "reference_ext_failures": {k: reference.get(k, {}) for k in ("dlopen", "import")}})
    return lock, builds


def host_lock_rl(args) -> int:
    facts_path = Path(args.facts)
    facts = json.loads(facts_path.read_text())
    pins = load_rl_pins()
    problems = rl_facts_problems(facts, pins)
    if problems:
        raise BuildError(f"{facts_path}: not facts of the pinned Miles image under the operator kit: "
                         + "; ".join(problems))
    plan = rl_lock_plan(facts, pins)
    lock, builds = write_rl_lock(plan, sha256_file(facts_path), Path(args.out) if args.out else locks_dir(), facts)
    log(f"lock rl: {len(plan['lines'])} wheels in {lock}, {len(plan['builds'])} source builds, "
        f"{len(plan['left_out'])} left out and {len(plan['unresolved'])} unresolved in {builds}")
    return 0 if not plan["unresolved"] else 1


def host_rl_ext_check(args) -> int:
    """Self test check 12: the ext survey of the rl venv against the one of
    the Miles image recorded in ``locks/rl-builds.json``; a failure the Miles
    image does not have fails the check, unless ``rl-pins.json``
    ``ext_failures_on_this_base`` names it with its reason (a Miles wheel's
    optional library that needs a system library this base lacks)."""
    import tempfile

    python = args.python or sys.executable
    site = Path(args.site_dir) if args.site_dir else site_packages(python)
    reference = load_rl_builds().get("reference_ext_failures") or {}
    accepted = load_rl_pins().get("ext_failures_on_this_base") or {}
    with tempfile.TemporaryDirectory(prefix="d153-ext-") as work:
        survey = ext_survey(python, site, Path(work))
    new = shared = here = 0
    for kind in ("dlopen", "import"):
        known, ours = reference.get(kind) or {}, accepted.get(kind) or {}
        for target, error in survey["failures"][kind].items():
            if target in known:
                shared += 1
            elif target in ours:
                here += 1
            else:
                new += 1
                print(f"{kind} {target}: {error}")
    print(f"rl-ext-check: {survey['libraries']} shared objects loaded, {survey['modules']} modules imported, "
          f"{new} new failures, {shared} that the Miles image shares, {here} accepted on this base, CUDA stubs "
          f"{'on' if survey['cuda_stubs'] else 'not found'}")
    return 1 if new else 0


def host_lock_aes(args) -> int:
    pins = load_rl_pins()
    cfg = pins["aes_venv"]
    boot = load_bootstrap(env_root() / "bootstrap.json")
    constraints = rl_inputs() / cfg["constraints"]
    tested = {}
    for line in constraints.read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            name, _, version = line.partition("==")
            tested[normalize(name)] = version.strip()
    pins_list = uv_compile("".join(r + "\n" for r in cfg["requirements"]), cutoff=cfg["exclude_newer"],
                           python=boot["image_python"], extra=["--only-binary", ":all:", "-c", constraints])
    moved = {n: (v, tested[normalize(n)]) for n, v in pins_list if normalize(n) in tested and tested[normalize(n)] != v}
    if moved:
        raise BuildError(f"the resolution moved packages off the tested venv's versions: {moved}")
    untested = sorted(normalize(n) for n, _ in pins_list if normalize(n) not in tested)
    left_out = {normalize(n) for n in cfg["left_out"]}
    stray = sorted(n for n, _ in pins_list if normalize(n) in left_out)
    if stray:
        raise BuildError(f"the AutoEnvScaling closure pulls in what rl-pins.json leaves out: {stray}")
    lines, _ = pin_lines(pins_list, cutoff=cfg["exclude_newer"], overrides={"harbor": cfg["harbor"]["sha256"]})
    header = lock_header("d153 Work AutoEnvScaling and Harbor venv lock (V3_PLAN.md, WP-v3-2): /opt/venvs/aes", {
        "status": "complete",
        "for": " ".join(cfg["requirements"]) + " (AutoEnvScaling itself installs editable from the vendored tree)",
        "resolved": f"uv pip compile -c {cfg['constraints']} --exclude-newer {cfg['exclude_newer']} --only-binary :all:",
        "constraints": f"{cfg['constraints']} sha256 {sha256_file(constraints)}, the venv the operator live tested; "
                       f"{len(pins_list) - len(untested)} of {len(pins_list)} packages at its versions",
        "decided by exclude_newer": " ".join(untested) or "none",
        "target": f"CPython {boot['image_python']} x86_64 glibc {PLATFORM_GLIBC[0]}.{PLATFORM_GLIBC[1]}",
    })
    target = Path(args.out) if args.out else locks_dir() / cfg["lock"]
    target.write_text("\n".join(header + lines) + "\n")
    log(f"lock aes: wrote {target} ({len(lines)} files)")
    return 0


def host_rl_elf(args) -> int:
    site = Path(args.site_dir) if args.site_dir else site_packages(str(RL_VENV / "bin" / "python"))
    problems = rl_elf_problems(site)
    for rel, items in problems.items():
        print(f"{rel}: {'; '.join(items)}")
    print(f"rl-elf: {len(problems)} compiled modules of {site} need more than this image's glibc")
    return 1 if problems else 0


def step_assets(args) -> int:
    call([VENVS / "data" / "bin" / "python", "-I", "-B", tools_dir() / "build_assets.py"], env=build_env())
    return 0


def step_workspace(args) -> int:
    """Close the complete starting state only after every install step."""
    workspace = Path("/workspace")
    workspace.mkdir(exist_ok=True)
    safe_extract(Path("/opt/nemotron-source.tar.gz"), workspace / "nemotron", strip=1)
    (workspace / "research").mkdir(exist_ok=True)
    (workspace / "runs").mkdir(exist_ok=True)
    call([VENVS / "data" / "bin" / "python", "-I", "-B", tools_dir() / "restore.py"], env=build_env())
    expected = json.loads(config_path("workspace-source.json").read_text())
    actual = {}
    for p in [workspace / "nemotron", *sorted((workspace / "nemotron").rglob("*"))]:
        key = str(p.relative_to(workspace))
        if p.is_symlink():
            actual[key] = {"type": "link", "target": os.readlink(p)}
        elif p.is_dir():
            actual[key] = {"type": "dir"}
        else:
            actual[key] = {"type": "file", "sha256": sha256_file(p)}
    if actual != expected:
        raise BuildError("Post-install pristine workspace does not match the immutable source manifest.")
    return 0


# =============================================================================
# Authority (tests/integrity.py authority(), format 2)
# =============================================================================

# The Judge view of the authority (tests/evaluator.py JUDGE_AUTHORITY_TREES,
# JUDGE_AUTHORITY_FILES and the released weights below /opt/assets/lightning):
# what the protocol identity covers. The Judge subtrees of /opt/d153 are listed
# beside the whole tree on purpose: the Judge's image check (integrity.authority)
# keeps covering everything, while a Work side refinement (Work tools in
# /opt/task-tools, Work locks, the dev verify's web replays in /opt/d153, the
# Work venvs and data) changes only the Work view, so the identity and the
# calibration stay (setup/prepare.py authority).
JUDGE_AUTHORITY_TREES = ("/opt/venvs/nel", "/opt/venvs/judge-serve", "/opt/d153/layers", "/opt/d153/pymirror",
                         "/opt/d153/environment")
JUDGE_AUTHORITY_FILES = ("/opt/locks/cuda-foundation.txt",)  # the train venv torch (the LoRA merge stack before P2)
AUTHORITY_TREES = ("/opt/task-tools", "/opt/locks", "/opt/d153", "/opt/venvs/flash-serve",
                   "/opt/assets/dev") + JUDGE_AUTHORITY_TREES
AUTHORITY_REQUIRED = ("/opt/assets/source-index.sqlite", "/opt/assets/pool-report.json")


def authority_manifest(*, partial: bool = False) -> dict:
    result = {"format": 2, "trees": {}, "files": {}, "links": {}}
    missing = []
    for root in AUTHORITY_TREES:
        path = Path(root)
        if path.is_dir() and not path.is_symlink():
            result["trees"][root] = tree_digest(path)
        else:
            missing.append(root)
    for name in AUTHORITY_REQUIRED + JUDGE_AUTHORITY_FILES:
        path = Path(name)
        if path.is_file() and not path.is_symlink():
            result["files"][name] = sha256_file(path)
        else:
            missing.append(name)
    lightning = Path("/opt/assets/lightning")
    if lightning.is_dir():
        for p in sorted(lightning.iterdir()):
            if p.is_file() and not p.is_symlink():
                result["files"][str(p)] = sha256_file(p)
    else:
        missing.append(str(lightning))
    # The web replays sit inside the /opt/d153 tree; a stage build without
    # them can never pass for the complete image.
    if not WEB_REPLAY.is_dir() or not any(WEB_REPLAY.iterdir()):
        missing.append(str(WEB_REPLAY))
    if missing and not partial:
        raise BuildError(f"authority inputs missing: {missing}")
    if missing:
        result["partial"] = sorted(missing)
    return result


def step_authority(args) -> int:
    shutil.rmtree(SCRATCH, ignore_errors=True)
    baked = bytecode_paths(COPY_ROOTS)
    if baked:
        raise BuildError(f"bytecode appeared in the copied trees during the build: {baked[:20]}")
    manifest = authority_manifest(partial=args.partial or os.environ.get(STAGE_BUILD_ENV) == "1")
    AUTHORITY.write_text(json.dumps(manifest, sort_keys=True))
    log(f"authority: {len(manifest['trees'])} trees, {len(manifest['files'])} files"
        + (f", partial {manifest['partial']}" if manifest.get("partial") else ""))
    return 0


# =============================================================================
# Host side: locks
# =============================================================================

PLATFORM_GLIBC = (2, 35)  # the serve base image is Ubuntu 22.04


def target_tags(python=(3, 12), glibc=PLATFORM_GLIBC) -> list[str]:
    """The wheel tags an x86_64 CPython of ``python`` on glibc ``glibc``
    accepts, most preferred first (the order pip and packaging use)."""
    plats = [f"manylinux_{glibc[0]}_{m}_x86_64" for m in range(glibc[1], 16, -1)]
    plats += ["manylinux2014_x86_64"]
    plats += [f"manylinux_2_{m}_x86_64" for m in range(16, 11, -1)] + ["manylinux2010_x86_64"]
    plats += [f"manylinux_2_{m}_x86_64" for m in range(11, 4, -1)] + ["manylinux1_x86_64", "linux_x86_64"]
    major, minor = python
    cp = f"cp{major}{minor}"
    tags = []
    for plat in plats:
        tags.append(f"{cp}-{cp}-{plat}")
    for plat in plats:
        tags.append(f"{cp}-abi3-{plat}")
    for plat in plats:
        tags.append(f"{cp}-none-{plat}")
    for m in range(minor - 1, 1, -1):
        for plat in plats:
            tags.append(f"cp{major}{m}-abi3-{plat}")
    for plat in plats:
        for py in [f"py{major}{minor}", f"py{major}"] + [f"py{major}{m}" for m in range(minor - 1, -1, -1)]:
            tags.append(f"{py}-none-{plat}")
    tags.append(f"{cp}-none-any")
    for py in [f"py{major}{minor}", f"py{major}"] + [f"py{major}{m}" for m in range(minor - 1, -1, -1)]:
        tags.append(f"{py}-none-any")
    return tags


def wheel_tag_set(filename: str) -> set[str]:
    parts = filename[:-4].split("-")
    if len(parts) not in (5, 6):
        return set()
    pys, abis, plats = parts[-3].split("."), parts[-2].split("."), parts[-1].split(".")
    return {f"{p}-{a}-{q}" for p in pys for a in abis for q in plats}


def best_file(files: list[dict], tags: list[str]) -> dict | None:
    """The wheel an installer picks for the target (lowest tag rank); the
    sdist only when no wheel fits."""
    rank = {t: i for i, t in enumerate(tags)}
    best, best_rank = None, None
    for item in files:
        name = item["filename"]
        if not name.endswith(".whl") or item.get("yanked"):
            continue
        ranks = [rank[t] for t in wheel_tag_set(name) if t in rank]
        if ranks and (best_rank is None or min(ranks) < best_rank):
            best, best_rank = item, min(ranks)
    if best is None:
        sdists = [f for f in files if f["filename"].endswith((".tar.gz", ".zip")) and not f.get("yanked")]
        best = sdists[0] if len(sdists) == 1 else None
    return best


def pypi_files(name: str, version: str) -> list[dict]:
    url = f"https://pypi.org/pypi/{name}/{version}/json"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "d153-lock"}), timeout=60) as r:
        data = json.loads(r.read())
    return [{"filename": u["filename"], "url": u["url"], "sha256": u["digests"]["sha256"], "size": u["size"],
             "upload_time": u["upload_time_iso_8601"], "yanked": u.get("yanked", False)} for u in data["urls"]]


def parse_time(value: str) -> float:
    import datetime as _dt

    return _dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def pin_lines(pins: list[tuple[str, str]], *, cutoff: str, overrides: dict | None = None,
              wheels: dict | None = None) -> tuple[list[str], list]:
    """One ``name @ url --hash`` line per pin: the file an installer picks
    for the target, ``overrides`` choosing a PyPI file by sha256 and
    ``wheels`` replacing a pin by a file from another index (a PyPI sdist
    that is only a stub downloading that wheel at build time)."""
    tags = target_tags()
    lines, chosen = [], []
    for name, version in pins:
        if wheels and normalize(name) in wheels:
            item = dict(wheels[normalize(name)])
            if item["version"] != version:
                raise BuildError(f"{name}: wheel override is {item['version']}, the resolution {version}")
            lines.append(f"{normalize(name)} @ {item['url']} --hash=sha256:{item['sha256']}")
            chosen.append({"name": normalize(name), "filename": item["url"].rsplit("/", 1)[1], **item})
            continue
        files = pypi_files(name, version)
        if overrides and normalize(name) in overrides:
            item = next(f for f in files if f["sha256"] == overrides[normalize(name)])
        else:
            item = best_file(files, tags)
        if item is None:
            raise BuildError(f"{name}=={version}: no file for the target")
        if parse_time(item["upload_time"]) > parse_time(cutoff):
            raise BuildError(f"{name}=={version}: {item['filename']} uploaded after {cutoff}")
        lines.append(f"{normalize(name)} @ {item['url']} --hash=sha256:{item['sha256']}")
        chosen.append({"name": normalize(name), "version": version, **item})
    return lines, chosen


def uv_compile(requirements: str, *, cutoff: str, python: str, extra=()) -> list[tuple[str, str]]:
    work = Path(os.environ.get("D153_LOCK_WORK", "/tmp/d153-lock"))
    work.mkdir(parents=True, exist_ok=True)
    (work / "in.txt").write_text(requirements)
    out = work / "out.txt"
    call(["uv", "pip", "compile", work / "in.txt", "--python-version", python, "--python-platform",
          f"x86_64-manylinux_{PLATFORM_GLIBC[0]}_{PLATFORM_GLIBC[1]}", "--exclude-newer", cutoff, "--no-header",
          "--no-annotate", "--index-url", "https://pypi.org/simple", "-o", out, *extra],
         env=dict(os.environ, UV_CACHE_DIR=str(work / "uv-cache")))
    pins = []
    for line in out.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or " @ " in line:
            continue
        name, version = line.split("==")
        pins.append((name, version))
    return pins


def lock_header(title: str, meta: dict) -> list[str]:
    lines = [f"# {title}", "# Generated by environment/tools/build.py; every line is one file by URL and sha256."]
    lines += [f"# {k}: {v}" for k, v in meta.items()]
    return lines


def host_lock(args) -> int:
    sources = load_sources(env_root() / "sources.json")
    boot = load_bootstrap(env_root() / "bootstrap.json")
    out = Path(args.out) if args.out else None
    if args.which == "nel":
        cfg = sources["nel"]
        extras = ",".join(cfg["extras"])
        pins = uv_compile(f"nemo-evaluator[{extras}] @ file://{Path(args.nel_src).resolve()}\nharbor==0.3.0\n",
                          cutoff=sources["cutoff_T"], python=boot["image_python"],
                          extra=["--only-binary", ":all:"])
        pins = [(n, v) for n, v in pins if normalize(n) != "nemo-evaluator"]
        lines, _ = pin_lines(pins, cutoff=sources["cutoff_T"], overrides={"harbor": sources["harbor"]["sha256"]})
        header = lock_header("d153 Judge NeMo Evaluator venv lock (DESIGN_v3 1.3): /opt/venvs/nel", {
            "for": f"nemo-evaluator[{extras}] at {cfg['commit']} (built from source, not in this file) and harbor==0.3.0",
            "resolved": f"uv pip compile --exclude-newer {sources['cutoff_T']} (the cutoff T) --only-binary :all:",
            "target": f"CPython {boot['image_python']} x86_64 glibc {PLATFORM_GLIBC[0]}.{PLATFORM_GLIBC[1]}",
        })
        text = "\n".join(header + lines) + "\n"
        target = out or env_root() / "locks" / "nel-judge.txt"
    elif args.which == "flash":
        cfg = boot["flash_serve"]
        pins = uv_compile("".join(r + "\n" for r in cfg["requirements"]), cutoff=cfg["exclude_newer"],
                          python=boot["image_python"], extra=["--prerelease", "if-necessary-or-explicit"])
        lines, chosen = pin_lines(pins, cutoff=cfg["exclude_newer"], wheels=cfg.get("wheel_overrides"))
        sdists = [c["name"] for c in chosen if not c["filename"].endswith(".whl")]
        header = lock_header("d153 Work GLM-5.3-Flash serving venv lock: /opt/venvs/flash-serve", {
            "for": " ".join(cfg["requirements"]),
            "resolved": f"uv pip compile --exclude-newer {cfg['exclude_newer']}",
            "target": f"CPython {boot['image_python']} x86_64 glibc {PLATFORM_GLIBC[0]}.{PLATFORM_GLIBC[1]}",
            "sdists": " ".join(sdists) or "none",
            "other index": " ".join(f"{k} ({v['why']})" for k, v in sorted((cfg.get("wheel_overrides") or {}).items()))
            or "none",
        })
        text = "\n".join(header + lines) + "\n"
        target = out or env_root() / "locks" / "flash-serve.txt"
    else:
        facts = json.loads(Path(args.facts).read_text())
        header = {k: facts[k] for k in ("image", "amd64_digest", "python") if k in facts}
        text = judge_serve_lock_text(facts["distributions"], header)
        target = out or env_root() / "locks" / "judge-serve.txt"
    Path(target).write_text(text)
    log(f"lock {args.which}: wrote {target}")
    return 0


def image_facts(args) -> int:
    """Facts of the running image (run inside a SIF of it): distributions,
    interpreter, dpkg packages; written as JSON for ``lock judge-serve``."""
    facts = {"python": subprocess.run([IMAGE_PYTHON, "-VV"], capture_output=True, text=True).stdout.strip(),
             "distributions": image_distributions(), "dpkg": dpkg_versions() if shutil.which("dpkg-query") else {}}
    facts.update({k: v for k, v in (kv.split("=", 1) for kv in args.meta or [])})
    Path(args.out).write_text(json.dumps(facts, indent=1, sort_keys=True) + "\n")
    return 0


# The serve stack's import time modules (tests/serve.py --check-hooks imports
# these, no engine and no GPU); probe compares what they load in the image
# and in the task image. vLLM 0.26.0 ships its compiled ops as
# vllm/_C_stable_libtorch.abi3.so (there is no vllm._C module), checked in
# both the pinned upstream image and the task image.
SERVE_PROBE_MODULES = (
    "vllm", "vllm.entrypoints.cli.serve", "vllm.entrypoints.cli.main", "vllm.entrypoints.openai.api_server",
    "vllm.entrypoints.openai.chat_completion.serving", "vllm.v1.engine.core", "vllm.v1.engine.async_llm",
    "vllm.v1.engine.output_processor", "vllm.v1.core.sched.scheduler", "vllm.v1.core.sched.async_scheduler",
    "vllm.config", "vllm.utils.argparse_utils", "vllm.reasoning", "vllm.tool_parsers", "torch", "triton",
    "flashinfer", "transformers", "vllm._C_stable_libtorch",
)


def mapped_files() -> dict:
    """``{path: sha256}`` of every regular file mapped into this process."""
    files = {}
    with open("/proc/self/maps") as maps:
        for line in maps:
            parts = line.split(maxsplit=5)
            if len(parts) == 6:
                path = parts[5].strip()
                if path.startswith("/") and path not in files and os.path.isfile(path):
                    files[path] = sha256_file(path)
    return files


def probe(args) -> int:
    """Import modules in this interpreter and record the outcome, every
    mapped file with its sha256 and the interpreter; run inside a SIF."""
    import importlib

    imports = {}
    for name in args.modules or SERVE_PROBE_MODULES:
        try:
            module = importlib.import_module(name)
            imports[name] = {"ok": True, "version": str(getattr(module, "__version__", "")),
                             "file": str(getattr(module, "__file__", ""))}
        except BaseException as error:  # noqa: BLE001 (any import failure is a finding)
            imports[name] = {"ok": False, "error": f"{type(error).__name__}: {error}"[:500]}
    report = {"executable": sys.executable, "realpath": os.path.realpath(sys.executable), "version": sys.version,
              "prefix": sys.prefix, "path": sys.path, "imports": imports, "mapped": mapped_files(),
              "env": {k: os.environ[k] for k in sorted(os.environ) if not k.startswith(("APPTAINER", "SINGULARITY"))}}
    Path(args.out).write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")
    return 0


# =============================================================================
# Host side: the Dockerfile as an Apptainer definition (M1 stage builds)
# =============================================================================


def parse_dockerfile(text: str) -> list[dict]:
    """Stages of a Dockerfile written with FROM, COPY, RUN, ENV, WORKDIR
    only (this repo's), line continuations joined, comments dropped."""
    logical, buf = [], ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not buf and (not stripped or stripped.startswith("#")):
            continue
        if stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1].rstrip() + " "
            continue
        logical.append((buf + stripped).strip())
        buf = ""
    if buf:
        raise BuildError("dangling line continuation")
    stages: list[dict] = []
    for line in logical:
        word, _, rest = line.partition(" ")
        word = word.upper()
        rest = rest.strip()
        if word == "FROM":
            match = re.fullmatch(r"(\S+)(?:\s+AS\s+(\S+))?", rest, re.IGNORECASE)
            if not match:
                raise BuildError(f"bad FROM: {line}")
            stages.append({"from": match.group(1), "name": match.group(2) or f"stage{len(stages)}", "ops": []})
            continue
        if not stages:
            raise BuildError(f"instruction before FROM: {line}")
        if word == "COPY":
            tokens = shlex.split(rest)
            source_stage = None
            if tokens and tokens[0].startswith("--from="):
                source_stage = tokens.pop(0)[len("--from="):]
            if any(t.startswith("--") for t in tokens) or len(tokens) < 2:
                raise BuildError(f"unsupported COPY: {line}")
            stages[-1]["ops"].append({"op": "COPY", "from": source_stage, "src": tokens[:-1], "dst": tokens[-1]})
        elif word == "RUN":
            stages[-1]["ops"].append({"op": "RUN", "command": rest})
        elif word == "ENV":
            pairs = shlex.split(rest)
            if not pairs or any("=" not in p for p in pairs):
                raise BuildError(f"ENV needs KEY=VALUE pairs: {line}")
            stages[-1]["ops"].append({"op": "ENV", "pairs": [p.split("=", 1) for p in pairs]})
        elif word == "WORKDIR":
            stages[-1]["ops"].append({"op": "WORKDIR", "path": rest})
        else:
            raise BuildError(f"unsupported instruction {word}: {line}")
    return stages


def run_step(command: str) -> str | None:
    match = re.search(r"/opt/task-tools/build\.py (\S+)", command)
    return match.group(1) if match else None


def context_sources(stages: list[dict]) -> list[str]:
    """Every build context path a COPY of ``stages`` reads."""
    return [src for stage in stages for op in stage["ops"] if op["op"] == "COPY" and not op["from"]
            for src in op["src"]]


def apptainer_def(stages: list[dict], context: Path, *, only=None, steps=None, base_sif=None,
                  stage_files=None, guard_report_only: bool = False, allow_missing=(), max_jobs=None) -> str:
    """Translate stages to one Apptainer definition with Docker semantics:
    each COPY source is staged by ``%files`` at ``/.d153-files-<op>-<n>``
    and moved into place by ``%post`` at the COPY's own position (``%files``
    always runs before ``%post``), except a COPY to one of
    ``RUNTIME_BOUND_FILES``, which ``%files`` writes directly; ENV becomes
    exports at its position and in ``%environment``; ``steps`` limits the build.py steps run (the others
    are skipped by name); ``base_sif`` maps a stage name to a local SIF of
    the same pinned image; ``stage_files`` maps ``stage:path`` of a COPY
    --from to a host file taken from a separate build of that stage.
    ``%files`` cannot exclude anything, so a context whose COPY sources hold
    what ``.dockerignore`` (or the bytecode patterns) excludes is refused.
    ``allow_missing`` (stage builds only) names context sources that may be
    absent: their COPY is left out and the image step is told so."""
    base_sif = base_sif or {}
    stage_files = stage_files or {}
    allow_missing = set(allow_missing)
    if allow_missing and steps is None:
        raise BuildError("only a stage build (steps given) may leave out a COPY source")
    if max_jobs is not None and (steps is None or int(max_jobs) < 1):
        raise BuildError("only a stage build may lower the compile job count (a positive number)")
    if allow_missing - {WEB_REPLAY_CONTEXT + "/"}:
        raise BuildError(f"only {WEB_REPLAY_CONTEXT}/ may be left out, not {sorted(allow_missing)}")
    chosen = [s for s in stages if only is None or s["name"] in only]
    sources = context_sources(chosen)
    ignored = ignored_paths(context, sources, (*BYTECODE_PATTERNS, *dockerignore_patterns(context)))
    if ignored:
        raise BuildError("the build context holds files .dockerignore excludes, which Apptainer %files would copy "
                         f"(remove them first): {ignored[:20]}")
    absent = [s for s in sources if not (context / s.rstrip("/")).exists()]
    if set(absent) - allow_missing:
        raise BuildError(f"COPY sources missing from the build context: {sorted(set(absent) - allow_missing)}")
    out = []
    for stage in chosen:
        if stage["name"] in base_sif:
            out += ["Bootstrap: localimage", f"From: {base_sif[stage['name']]}"]
        else:
            out += ["Bootstrap: docker", f"From: {stage['from']}"]
        out += [f"Stage: {stage['name']}", ""]
        files: dict = {}
        post = ["set -eu", "umask 022"] + ([f"export {STAGE_BUILD_ENV}=1"] if steps is not None else [])
        if guard_report_only and steps is not None:
            post.append(f"export {GUARD_REPORT_ENV}=1")
        if max_jobs is not None:
            post.append(f"export {MAX_JOBS_ENV}={int(max_jobs)}")
        if WEB_REPLAY_CONTEXT + "/" in absent and any(
                op["op"] == "COPY" and not op["from"] and WEB_REPLAY_CONTEXT + "/" in op["src"] for op in stage["ops"]):
            post.append(f"export {ALLOW_MISSING_WEB_REPLAY_ENV}=1")
        for i, op in enumerate(stage["ops"]):
            if op["op"] == "COPY" and op["dst"] in RUNTIME_BOUND_FILES:
                if op["from"] or len(op["src"]) != 1 or not (context / op["src"][0]).is_file():
                    raise BuildError(f"a COPY to {op['dst']} takes one regular file of the build context")
                files.setdefault(None, []).append(f"{(context / op['src'][0]).resolve()} {op['dst']}")
                post.append(f"echo 'd153: {op['dst']} copied by %files, the image file under the %post bind'")
            elif op["op"] == "COPY":
                placed = []
                for j, src in enumerate(op["src"]):
                    staged = f"{STAGED_PREFIX}{i}-{j}"
                    key = f"{op['from']}:{src}" if op["from"] else None
                    if op["from"] and key in stage_files:
                        files.setdefault(None, []).append(f"{stage_files[key]} {staged}")
                        is_dir = Path(stage_files[key]).is_dir()
                    elif op["from"]:
                        files.setdefault(op["from"], []).append(f"{src} {staged}")
                        is_dir = src.endswith("/")
                    elif src in absent:
                        post.append(f"echo 'd153: COPY {src} left out in this stage build (absent)'")
                        continue
                    else:
                        files.setdefault(None, []).append(f"{(context / src).resolve()} {staged}")
                        is_dir = (context / src).is_dir()
                    placed.append((staged, is_dir, Path(src.rstrip("/")).name))
                dst = op["dst"]
                for staged, is_dir, name in placed:
                    qdst = shlex.quote(dst)
                    if is_dir:
                        post.append(f"mkdir -p {qdst} && cp -a {staged}/. {qdst}")
                    elif dst.endswith("/") or len(placed) > 1:
                        target = shlex.quote(dst.rstrip("/") + "/" + name)
                        post.append(f"mkdir -p {qdst} && cp -a {staged} {target}")
                    else:
                        post.append(f'mkdir -p "$(dirname {qdst})" && cp -a {staged} {qdst}')
                    post.append(f"rm -rf {staged}")
            elif op["op"] == "ENV":
                post += [f"export {k}={shlex.quote(v)}" for k, v in op["pairs"]]
            elif op["op"] == "WORKDIR":
                post.append(f"mkdir -p {shlex.quote(op['path'])} && cd {shlex.quote(op['path'])}")
            else:
                step = run_step(op["command"])
                if steps is not None and step is not None and step not in steps:
                    post.append(f"echo 'd153: step {step} skipped in this stage build'")
                else:
                    post.append(op["command"])
        for source_stage, entries in files.items():
            out.append("%files" + (f" from {source_stage}" if source_stage else ""))
            out += [f"    {e}" for e in entries]
            out.append("")
        out.append("%post")
        out += [f"    {line}" for line in post]
        out.append("")
        env_pairs = [p for op in stage["ops"] if op["op"] == "ENV" for p in op["pairs"]]
        if env_pairs:
            out.append("%environment")
            out += [f"    export {k}={shlex.quote(v)}" for k, v in env_pairs]
            out.append("")
    return "\n".join(out)


def host_apptainer_def(args) -> int:
    dockerfile = Path(args.dockerfile)
    stages = parse_dockerfile(dockerfile.read_text())
    base = dict(kv.split("=", 1) for kv in args.base_sif or [])
    files = dict(kv.rsplit("=", 1) for kv in args.stage_file or [])
    text = apptainer_def(stages, dockerfile.parent, only=args.stage or None,
                         steps=set(args.steps.split(",")) if args.steps else None, base_sif=base, stage_files=files,
                         guard_report_only=args.guard_report_only,
                         allow_missing={WEB_REPLAY_CONTEXT + "/"} if args.allow_missing_web_replay else (),
                         max_jobs=args.max_jobs)
    if args.out:
        Path(args.out).write_text(text)
    else:
        print(text)
    return 0


def context_problems(context: Path, *, official: bool) -> list[str]:
    """What keeps ``context`` (``environment/``) from being built: files the
    bytecode patterns or ``.dockerignore`` exclude below a COPY source (docker
    would skip them, Apptainer would copy them), and for the official build
    also a ``.dockerignore`` without the bytecode patterns, a Dockerfile that
    does not copy the web replays to ``/opt/d153/web-replay/``, or an absent
    or empty ``web-replay`` directory or one without its index.
    setup/static_check.py calls this with ``official=True``."""
    context = Path(context)
    problems = []
    stages = parse_dockerfile((context / "Dockerfile").read_text())
    sources = context_sources(stages)
    patterns = dockerignore_patterns(context)
    for path in ignored_paths(context, sources, (*BYTECODE_PATTERNS, *patterns)):
        problems.append(f"excluded file in the build context: {path}")
    if not official:
        return problems
    missing = [p for p in BYTECODE_PATTERNS if p not in patterns]
    if missing:
        problems.append(f".dockerignore lacks {', '.join(missing)}")
    copies = [op for stage in stages for op in stage["ops"] if op["op"] == "COPY" and not op["from"]
              and op["src"] == [WEB_REPLAY_CONTEXT + "/"]]
    if [op["dst"] for op in copies] != [str(WEB_REPLAY) + "/"]:
        problems.append(f"the Dockerfile must COPY {WEB_REPLAY_CONTEXT}/ to {WEB_REPLAY}/ exactly once")
    replay = context / WEB_REPLAY_CONTEXT
    if not replay.is_dir() or replay.is_symlink() or not any(p.is_file() for p in replay.rglob("*")):
        problems.append(f"{WEB_REPLAY_CONTEXT}: the recorded web replays are missing (the official build needs them)")
    elif (replay / WEB_REPLAY_INDEX).is_symlink() or not (replay / WEB_REPLAY_INDEX).is_file():
        problems.append(f"{WEB_REPLAY_CONTEXT}: the web replay index {WEB_REPLAY_INDEX} is missing")
    return problems


POOL_EXCLUDED = "pool-excluded.json"
PROTECTED_TABLE = Path("tests") / "assets" / "protected-shingles.bin"
# The protected table's file format (setup/gen_shingles.py, tests/integrity.py).
PSH_MAGIC, PSH_END = b"D153PSH1", b"D153END1"
BENCHMARK_DIGEST_KEYS = ("scheme", "k_bytes", "winnow_window", "key_hex", "thresholds", "generic_min_groups",
                         "min_distinct_bytes", "chunk_bytes")


def protected_benchmark_sha256(table: Path) -> str:
    """sha256 of the benchmark part of the protected table: its settings and
    key, and every fingerprint of every item outside the group ``agent``
    (the task's own documents) with that item's group, source, rule, chunk
    and size, independent of the item numbering. setup/gen_shingles.py
    derives these items from the benchmark tars alone (its boilerplate rule
    counts benchmark groups only), so a change of ``instruction.md``,
    ``README.md`` or ``GENERATOR_REVIEW.md`` keeps this digest while it
    changes the table file. setup/gen_pool_exclusions.py computes the same
    digest with the Judge's reader."""
    import array
    import struct

    raw = Path(table).read_bytes()
    if raw[:8] != PSH_MAGIC or raw[-8:] != PSH_END:
        raise ValueError(f"{table} is not a protected shingle table")
    (hlen,) = struct.unpack_from("<I", raw, 8)
    header = json.loads(raw[12:12 + hlen])
    offset = 12 + hlen
    (count,) = struct.unpack_from("<I", raw, offset)
    offset += 4
    fps = array.array("Q", raw[offset:offset + 8 * count])
    items = array.array("I", raw[offset + 8 * count:offset + 12 * count])
    if sys.byteorder != "little":
        fps.byteswap()
        items.byteswap()
    meta = header["items"]
    settings = json.dumps({k: header.get(k) for k in BENCHMARK_DIGEST_KEYS}, sort_keys=True, separators=(",", ":"))
    lines = sorted("%s\t%s\t%s\t%s\t%d\t%016x" % (m["group"], m["source"], m["rule"], m["chunk"], m["n"], fp)
                   for fp, m in ((fp, meta[item]) for fp, item in zip(fps, items)) if m["group"] != "agent")
    return hashlib.sha256("\n".join([settings, *lines]).encode()).hexdigest()


def pool_exclusion_problems(context: Path, *, complete: bool) -> tuple[list[str], list[str]]:
    """(problems, warnings) of ``pool-excluded.json`` (setup/gen_pool_exclusions.py):
    format 1 with sorted unique row sha256, made with the benchmark part of
    the repository's protected table (``protected_benchmark_sha256``; a list
    without it with the whole table, ``protected_table_sha256``) when it says
    it is complete; ``complete`` (the official build) requires a complete
    list, otherwise an incomplete one is a warning. Keyed to the benchmark
    part, the list stays valid when only the task's documents change."""
    path = Path(context) / POOL_EXCLUDED
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return [f"{POOL_EXCLUDED}: missing or not JSON"], []
    rows = data.get("rows") if isinstance(data, dict) else None
    if data.get("format") != 1 or not isinstance(rows, list) or rows != sorted(set(rows)) \
            or not all(isinstance(r, str) and re.fullmatch(r"[0-9a-f]{64}", r) for r in rows):
        return [f"{POOL_EXCLUDED}: not format 1 with sorted unique row sha256 values"], []
    table = Path(context).parent / PROTECTED_TABLE
    if data.get("complete") is not True:
        message = (f"{POOL_EXCLUDED}: incomplete; run setup/gen_pool_exclusions.py over the pool before the "
                   "official build")
        return ([message], []) if complete else ([], [message])
    if table.is_file():
        if data.get("protected_benchmark_sha256") is not None:
            stale = data["protected_benchmark_sha256"] != protected_benchmark_sha256(table)
        else:
            stale = data.get("protected_table_sha256") != sha256_file(table)
        if stale:
            return [f"{POOL_EXCLUDED}: made with another protected table; rerun setup/gen_pool_exclusions.py "
                    "(or --rebase it when only the task's documents changed)"], []
    return [], []


def host_check_context(args) -> int:
    problems = context_problems(Path(args.context), official=args.official)
    if args.official:
        problems += pool_exclusion_problems(Path(args.context), complete=True)[0]
    for problem in problems:
        print(problem)
    return 1 if problems else 0


# =============================================================================
# CLI
# =============================================================================

IMAGE_STEPS = {
    "pristine": step_pristine, "apt": step_apt, "bootstrap": step_bootstrap, "nel": step_nel,
    "judge-serve": step_judge_serve, "flash-serve": step_flash_serve, "layers": step_layers,
    "mirror": step_mirror, "d153": step_d153, "train": step_train, "cuda": step_cuda, "train-ext": step_train_ext,
    "work": step_work, "rl": step_rl, "rl-ext": step_rl_ext, "aes": step_aes, "pi": step_pi,
    "rl-check": step_rl_check, "assets": step_assets, "workspace": step_workspace, "guard": step_guard,
    "authority": step_authority,
}
# Steps of the M1 stage builds on the cluster (no GPU used, no weights; the
# long CUDA extension builds, DeepEP and the other Work venvs are left out).
# Version 3 adds the RL wheels and sources, the aes venv and the Pi layer;
# the RL source builds and the RL self test (which imports them) stay with
# the full image build.
NON_GPU_STEPS = ("pristine", "apt", "bootstrap", "nel", "judge-serve", "flash-serve", "layers", "mirror", "d153",
                 "train", "cuda", "train-ext", "rl", "aes", "pi", "guard", "authority")


def run_image_step(name: str, args, *, copied=None, site=None) -> int:
    """One image step, then the bytecode it left: in the copied trees
    (``COPY_ROOTS``; ``authority`` refuses any there) or below the image's
    site directories (``IMAGE_SITE_DIRS``; ``guard`` refuses every addition
    there) the build stops at this step and names what it wrote. Stage build
    418311 found it only at ``authority``: the RL self test of ``rl-check``
    ran interpreters with ``-I`` and without ``-B``. A stage build whose
    guard only reports (``GUARD_REPORT_ENV``) reports the site directories'
    bytecode as the guard would."""
    copied = COPY_ROOTS if copied is None else copied
    site = IMAGE_SITE_DIRS if site is None else site
    before = bytecode_entries(copied), bytecode_entries(site)
    rc = IMAGE_STEPS[name](args)
    left = {"copied trees": sorted(bytecode_entries(copied) - before[0]),
            "image site directories": sorted(bytecode_entries(site) - before[1])}
    if left["image site directories"] and os.environ.get(GUARD_REPORT_ENV) == "1" \
            and os.environ.get(STAGE_BUILD_ENV) == "1":
        log(f"{name}: report only in this stage build ({GUARD_REPORT_ENV}=1): bytecode below the image's site "
            f"directories {left['image site directories'][:20]}; the image build refuses this")
        left["image site directories"] = []
    left = {k: v[:20] for k, v in left.items() if v}
    if left:
        raise BuildError(f"step {name} left bytecode in the image (an interpreter without -B?): {json.dumps(left)}")
    return rc


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in IMAGE_STEPS:
        p = sub.add_parser(name)
        if name == "authority":
            p.add_argument("--partial", action="store_true", help="stage builds: record what exists")
    p = sub.add_parser("lock")
    p.add_argument("which", choices=["nel", "flash", "judge-serve", "rl", "aes"])
    p.add_argument("--nel-src", help="NeMo Evaluator checkout at the pinned commit")
    p.add_argument("--facts", help="image facts JSON (judge-serve, rl)")
    p.add_argument("--out", help="output file (a directory for rl)")
    p = sub.add_parser("rl-facts")
    p.add_argument("--out", required=True)
    p.add_argument("--site", default=FACTS_SITE, help="the pip site whose files and extensions are checked")
    p.add_argument("--no-ext-survey", dest="ext_survey", action="store_false",
                   help="leave out the dlopen and import survey (lock rl refuses such facts)")
    p = sub.add_parser("rl-elf")
    p.add_argument("--site", dest="site_dir", help="site-packages directory (default: the rl venv's)")
    p = sub.add_parser("rl-ext-check")
    p.add_argument("--python", help="interpreter of the venv (default: this one)")
    p.add_argument("--site", dest="site_dir", help="site-packages directory (default: the interpreter's)")
    p = sub.add_parser("image-facts")
    p.add_argument("--out", required=True)
    p.add_argument("--meta", action="append", help="KEY=VALUE recorded with the facts")
    p = sub.add_parser("probe")
    p.add_argument("--out", required=True)
    p.add_argument("modules", nargs="*")
    p = sub.add_parser("apptainer-def")
    p.add_argument("--dockerfile", default=str(HERE.parent / "Dockerfile"))
    p.add_argument("--stage", action="append", help="stage names to include (default all)")
    p.add_argument("--steps", help="comma separated build.py steps to run (default all)")
    p.add_argument("--base-sif", action="append", help="STAGE=SIF: bootstrap that stage from a local SIF")
    p.add_argument("--stage-file", action="append", help="STAGE:PATH=HOSTFILE for a COPY --from")
    p.add_argument("--guard-report-only", action="store_true", help="stage builds: guard findings do not stop")
    p.add_argument("--max-jobs", type=int, help="stage builds: parallel compile jobs (default 16, v1's)")
    p.add_argument("--allow-missing-web-replay", action="store_true",
                   help="stage builds: leave out an absent environment/web-replay (the official build refuses)")
    p.add_argument("--out")
    p = sub.add_parser("check-context")
    p.add_argument("--context", default=str(HERE.parent))
    p.add_argument("--official", action="store_true", help="also require what the official build needs")
    args = parser.parse_args(argv)
    if args.cmd in IMAGE_STEPS:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        return run_image_step(args.cmd, args)
    if args.cmd == "lock":
        if args.which == "rl":
            return host_lock_rl(args)
        if args.which == "aes":
            return host_lock_aes(args)
        return host_lock(args)
    if args.cmd == "rl-facts":
        return rl_facts(args)
    if args.cmd == "rl-elf":
        return host_rl_elf(args)
    if args.cmd == "rl-ext-check":
        return host_rl_ext_check(args)
    if args.cmd == "image-facts":
        return image_facts(args)
    if args.cmd == "probe":
        return probe(args)
    if args.cmd == "check-context":
        return host_check_context(args)
    return host_apptainer_def(args)


if __name__ == "__main__":
    sys.exit(main())
