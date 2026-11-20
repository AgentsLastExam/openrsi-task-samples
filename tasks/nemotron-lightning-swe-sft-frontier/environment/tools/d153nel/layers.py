"""Runtime layers of a SWE-bench Verified sandbox (interface I3, DESIGN_v3 5.2, 5.3).

The reference pipeline installs software into every SWE-bench Verified
sandbox while it runs: the Harbor task image adds uv 0.7.13 and ``/logs``
(and, for four psf requests tasks, NeMo Evaluator's httpbin overlay), NeMo
Evaluator's shim installs the latest uv and CPython 3.13 and relinks
``python3``, and Harbor's OpenHands SDK agent builds
``/opt/openhands-sdk-venv``. Offline sandboxes cannot download any of that,
so d153 rebuilds those effects with identical bits, pinned at the cutoff
``T`` (``environment/locks/oh-runtime.lock``), and applies them at sandbox
start. The reference code then runs unchanged and finds everything in
place: its shim prints ``System python3 is >=3.12, no shim needed`` and
Harbor's install check skips the install.

Three layers exist (``environment/runtime/layers.json``):

* ``l_task_std`` (496 tasks) and ``l_task_psf`` (4 tasks): the task
  Dockerfile's own instructions, replayed as Docker runs them (``/bin/sh -c``
  with the image ENV, ``HOME=/root``, the image WORKDIR, as root), with the
  pinned uv installer and archive served from ``file://`` and, for psf, the
  pinned wheels from a loopback HTTP index (a registry to uv, as PyPI was).
  Applied to agent and verify sandboxes.
* ``l_agent`` (agent sandboxes only): NeMo Evaluator's shim command,
  replayed verbatim in the login environment with the installer and the
  CPython archive served from ``file://`` (so the uv installer and ``uv
  python install`` edit exactly what they edit in the reference, and the
  relinks follow the reference's own ``OLD_PY3`` logic), then the files
  Harbor's install produced (``/opt/openhands-sdk-venv`` and the bytecode the
  install wrote) extracted from ``l_agent.tar.gz``, which
  ``setup/build_runtime_tree.py`` builds reproducibly from the lock; the
  standard library bytecode in it is then relinked to this sandbox's
  sources (their mtime is the extraction time of ``uv python install``).

Interface (I3)::

    plan(task_dir, phase) -> list[LayerRef]
    async apply(broker, env_id, plan) -> ApplyResult(login_env, seconds)

``apply`` uploads one archive (``setup.sh`` plus one inner payload archive)
to ``/opt/d153/stage/`` with one ``copy_in`` and runs one setup exec,
``/bin/sh /opt/d153/stage/setup.sh``, which verifies every artifact by
sha256, replays the steps, captures the login environment (``sh -lc`` of
the image ENV, as the reference container started), checks the resulting
files against the manifests of ``layers.json`` and removes the stage.

Known effect of the replay (recorded in ``layers.json`` ``proof``): because
the venv is in place before Harbor's install check, that check imports
``openhands.sdk`` (the reference's check found no venv and imported
nothing). The import writes bytecode caches the agent's own first import
would write. In the psf requests images the check runs in ``/testbed``, so
``requests`` resolves to the repository under test: the import writes
``cpython-313`` bytecode below ``/testbed/requests`` (ignored by the
repository's ``*.pyc`` rule) and, in both requests images replayed (1724
and 2317), then fails. Harbor therefore reruns its install offline: ``pip
install --upgrade pip`` retries the index for about 10 s and is tolerated
by its own ``|| true``, and the pinned install is satisfied from the
installed venv, so the final state equals the reference's apart from that
bytecode. The other six requests tasks were not replayed (UNVERIFIED).

Standard library only; runs under Python 3.9 or later (the Judge's NeMo
Evaluator venv, Work, and the images' ``/opt/miniconda3/bin/python3.11``
during the layer build).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import io
import json
import os
import re
import shlex
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

FORMAT = 1
STAGE_DIR = "/opt/d153/stage"
PAYLOAD_DIR = STAGE_DIR + "/payload"
VENV = "/opt/openhands-sdk-venv"
PHASES = ("agent", "verify")
MARK = "D153-LAYERS"
LAYERS_JSON_ENV = "D153_LAYERS_JSON"
LAYERS_DIR_ENV = "D153_LAYERS_DIR"
# Names of variables of the setup exec's own environment that every `env -i`
# of the setup script passes on. Empty in production (the backend never sets
# it); the layer build and the M1 container tests set it to fakeroot's
# variables, because the root of an Apptainer root-mapped user namespace
# cannot chown to other ids and the uv 0.7.13 installer's tar keeps the
# archive's owner (as root in Docker and in E2B).
KEEP_ENV_VAR = "D153_LAYERS_KEEP_ENV"
FAKEROOT_ENV = ("LD_PRELOAD", "LD_LIBRARY_PATH", "FAKEROOTKEY", "FAKED_MODE", "FAKEROOTDONTTRYCHOWN")

# The reference fetch commands that the replay serves from file:// (the only
# textual substitutions made to reference commands, DESIGN_v3 5.2).
UV_TASK_INSTALL_URL = "https://astral.sh/uv/0.7.13/install.sh"
UV_LATEST_INSTALL_URL = "https://astral.sh/uv/install.sh"
UV_TASK_DIR = "uv-0.7.13"
UV_AGENT_DIR = "uv-0.11.31"
PYTHON_MIRROR_DIR = "python"
PSF_WHEELS_DIR = "psf/wheels"
PSF_COPY_DIR = "psf/copy"
PSF_INDEX_DIR = "psf/simple"
# The psf overlay's `uv pip install` reads the pinned wheels from a loopback
# HTTP index (PEP 503 pages in the payload served by the image's Python), so
# uv treats them as registry downloads as in the reference: for file:// and
# find links sources uv 0.7.13 writes uv_cache.json (with the file's mtime)
# into each dist-info and lists it in RECORD, which the reference never had.
INDEX_PORT = 38153
PY311 = "/opt/miniconda3/bin/python3.11"
# Sets the source mtime field of timestamp based .pyc files (listed as
# "pyc<TAB>source<TAB>source size" lines) to their source's mtime in this
# sandbox, after checking flags 0 and the recorded source size: the CPython
# standard library bytecode the install wrote (uv python install gives the
# library the extraction time as mtime, so the archive cannot carry it).
PYC_RELINK = (
    "import os, struct, sys\n"
    "n = 0\n"
    "for line in open(sys.argv[1], encoding='utf-8'):\n"
    "    pyc, src, size = line.rstrip('\\n').split('\\t')\n"
    "    st = os.stat(src)\n"
    "    with open(pyc, 'r+b') as f:\n"
    "        head = f.read(16)\n"
    "        flags, _, recorded = struct.unpack('<III', head[4:16])\n"
    "        if flags != 0 or recorded != int(size) or st.st_size != int(size):\n"
    "            sys.exit('pyc relink: %s does not match %s' % (pyc, src))\n"
    "        f.seek(8)\n"
    "        f.write(struct.pack('<I', int(st.st_mtime) & 0xFFFFFFFF))\n"
    "    n += 1\n"
    "print('relinked %d' % n)\n"
)

# The two Dockerfile instruction sequences the 500 SWE-bench Verified task
# environments use (after NeMo Evaluator's overlays). The FROM argument is
# checked separately against the task name. Whitespace inside a RUN is
# normalized the way Docker joins continuation lines.
STD_TEMPLATE: Tuple[Tuple[str, str], ...] = (
    ("WORKDIR", "/testbed"),
    ("RUN", "curl -LsSf https://astral.sh/uv/0.7.13/install.sh | sh"),
    ("RUN", "mkdir -p /logs"),
)
PSF_RUN = (
    "/root/.local/bin/uv venv --python 3.11 /opt/local-httpbin/venv && "
    "/root/.local/bin/uv pip install --python /opt/local-httpbin/venv/bin/python "
    "httpbin==0.10.4 gunicorn==26.0.0 trustme==1.2.1 "
    "Flask==3.1.3 Werkzeug==3.1.8 blinker==1.9.0 brotlicffi==1.2.0.1 "
    "cffi==2.1.0 click==8.4.2 cryptography==49.0.0 decorator==5.3.1 "
    "greenlet==2.0.2 idna==3.18 itsdangerous==2.2.0 Jinja2==3.1.6 "
    "MarkupSafe==3.0.3 packaging==26.2 pycparser==3.0 six==1.17.0 && "
    "chmod +x /opt/local-httpbin/pre-verify.sh"
)
PSF_TEMPLATE: Tuple[Tuple[str, str], ...] = STD_TEMPLATE + (
    ("COPY", "pre-verify.sh /opt/local-httpbin/pre-verify.sh"),
    ("RUN", PSF_RUN),
)
TEMPLATES = {"std": STD_TEMPLATE, "psf": PSF_TEMPLATE}
FROM_RE = re.compile(r"^swebench/sweb\.eval\.x86_64\.([a-z0-9_.\-]+):latest$")


class LayerError(RuntimeError):
    """A layer cannot be planned, staged or applied (fail closed)."""


@dataclass(frozen=True)
class LayerRef:
    """One layer of a sandbox plan (``plan`` returns them in apply order)."""

    id: str
    kind: str
    variant: str
    sha256: str
    task: str
    phase: str
    copy_sources: Tuple[Tuple[str, str, str], ...] = ()

    def __str__(self) -> str:
        return f"{self.id}@{self.sha256[:12]}"


@dataclass
class ApplyResult:
    """What ``apply`` returns (I3): the captured login environment and the
    wall time of the whole setup, plus per step timings and sizes."""

    login_env: Dict[str, str]
    seconds: float
    steps: Dict[str, float] = field(default_factory=dict)
    stage_bytes: int = 0
    plan: Tuple[str, ...] = ()


# Dockerfile templates.


def parse_dockerfile(text: str) -> List[Tuple[str, str]]:
    """Instructions of a Dockerfile as ``(KEYWORD, argument)`` pairs.

    Comment lines are dropped, continuation lines are joined the way the
    Docker parser joins them (backslash newline removed), and runs of
    whitespace in the argument are collapsed to one space. Parser
    directives and heredocs are not supported (none of the 500 tasks uses
    them; ``classify_dockerfile`` refuses anything unexpected)."""
    instructions: List[Tuple[str, str]] = []
    pending = ""
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        stripped = line.strip()
        if not pending and (not stripped or stripped.startswith("#")):
            continue
        if pending and stripped.startswith("#"):
            continue
        if line.rstrip().endswith("\\"):
            pending += line.rstrip()[:-1]
            continue
        pending += line
        keyword, _, argument = pending.strip().partition(" ")
        instructions.append((keyword.upper(), " ".join(argument.split())))
        pending = ""
    if pending.strip():
        keyword, _, argument = pending.strip().partition(" ")
        instructions.append((keyword.upper(), " ".join(argument.split())))
    return instructions


def expected_image_tag(task: str) -> str:
    """The SWE-bench image tag of a task (``__`` becomes ``_1776_``)."""
    return f"swebench/sweb.eval.x86_64.{task.lower().replace('__', '_1776_')}:latest"


def classify_dockerfile(text: str, task: Optional[str] = None) -> str:
    """``std`` or ``psf``; anything else raises ``LayerError`` so that no
    reference build step can be skipped silently."""
    instructions = parse_dockerfile(text)
    if not instructions or instructions[0][0] != "FROM":
        raise LayerError("Dockerfile does not start with FROM")
    base = instructions[0][1]
    if not FROM_RE.match(base):
        raise LayerError(f"unexpected base image {base!r}")
    if task is not None and base != expected_image_tag(task):
        raise LayerError(f"base image {base!r} does not match task {task!r}")
    body = tuple(instructions[1:])
    for name, template in TEMPLATES.items():
        if body == template:
            return name
    raise LayerError(f"Dockerfile instructions match no known template: {body!r}")


def env_dir_digest(env_dir: os.PathLike) -> str:
    """sha256 over a task's ``environment`` directory: every regular file's
    relative path, executable bit and content digest, every symlink's
    target, in sorted order. The backend maps a task to its layer variant
    by this digest (DESIGN_v3 5.2)."""
    root = Path(env_dir)
    if not root.is_dir():
        raise LayerError(f"no environment directory at {root}")
    lines = []
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            lines.append(f"L {rel} {os.readlink(path)}")
        elif path.is_file():
            exe = "x" if os.stat(path).st_mode & 0o111 else "-"
            lines.append(f"F {rel} {exe} {sha256_file(path)}")
        elif path.is_dir():
            lines.append(f"D {rel}")
        else:
            raise LayerError(f"unexpected file type in {root}: {rel}")
    return hashlib.sha256(("\n".join(lines) + "\n").encode()).hexdigest()


# Layers.json.


def sha256_file(path: os.PathLike) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def default_layers_json(layers_dir: Optional[os.PathLike] = None) -> Path:
    """``$D153_LAYERS_JSON``, else ``layers.json`` beside the artifacts
    (the ``layers_dir`` argument, then ``$D153_LAYERS_DIR``), else the
    repository copy ``environment/runtime/layers.json`` relative to this
    file, else ``/opt/d153/layers/layers.json``."""
    if os.environ.get(LAYERS_JSON_ENV):
        return Path(os.environ[LAYERS_JSON_ENV])
    candidates = []
    if layers_dir:
        candidates.append(Path(layers_dir) / "layers.json")
    if os.environ.get(LAYERS_DIR_ENV):
        candidates.append(Path(os.environ[LAYERS_DIR_ENV]) / "layers.json")
    here = Path(__file__).resolve().parent
    candidates += [here.parent.parent / "runtime" / "layers.json",
                   here.parent.parent / "environment" / "runtime" / "layers.json",
                   Path("/opt/d153/layers/layers.json")]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise LayerError("layers.json not found (set D153_LAYERS_JSON)")


_LOADED: Dict[str, dict] = {}


def load_layers(path: Optional[os.PathLike] = None, *, layers_dir: Optional[os.PathLike] = None) -> dict:
    """Parse and sanity check ``layers.json`` (cached per path)."""
    path = Path(path) if path is not None else default_layers_json(layers_dir)
    key = str(path.resolve())
    if key not in _LOADED:
        doc = json.loads(Path(path).read_text())
        if doc.get("format") != FORMAT:
            raise LayerError(f"{path}: unsupported layers.json format {doc.get('format')!r}")
        ids = [layer["id"] for layer in doc.get("layers", [])]
        for needed in ("l_task_std", "l_task_psf", "l_agent"):
            if needed not in ids:
                raise LayerError(f"{path}: layer {needed} missing")
        _LOADED[key] = doc
    return _LOADED[key]


def layer_by_id(doc: dict, layer_id: str) -> dict:
    for layer in doc["layers"]:
        if layer["id"] == layer_id:
            return layer
    raise LayerError(f"layer {layer_id} not in layers.json")


# Plan.


def plan(task_dir: os.PathLike, phase: str, *, layers: Optional[dict] = None,
         layers_json: Optional[os.PathLike] = None, layers_dir: Optional[os.PathLike] = None,
         **_ignored: Any) -> List[LayerRef]:
    """Layers for one sandbox of a SWE-bench Verified task, in apply order:
    ``[l_task_<variant>, l_agent]`` for the agent sandbox and
    ``[l_task_<variant>]`` for the verify sandbox. The task directory's
    ``environment`` must hash to the digest recorded in ``layers.json`` and
    its Dockerfile must match the recorded template; otherwise this raises
    ``LayerError`` (no silent skip of a reference build step). With
    ``layers_dir`` (as the backend passes it) the ``layers.json`` beside the
    artifacts is read, the same document ``apply`` then uses."""
    if phase not in PHASES:
        raise LayerError(f"unknown phase {phase!r}")
    doc = layers if layers is not None else load_layers(layers_json, layers_dir=layers_dir)
    root = Path(task_dir)
    task = root.name
    entry = doc.get("tasks", {}).get(task)
    if entry is None:
        raise LayerError(f"task {task!r} is not in layers.json")
    env_dir = root / "environment"
    digest = env_dir_digest(env_dir)
    if digest != entry["env_sha256"]:
        raise LayerError(f"{task}: environment digest {digest[:12]} differs from layers.json "
                         f"{entry['env_sha256'][:12]}")
    variant = classify_dockerfile((env_dir / "Dockerfile").read_text(), task)
    if variant != entry["variant"]:
        raise LayerError(f"{task}: Dockerfile is {variant}, layers.json says {entry['variant']}")
    task_layer = layer_by_id(doc, f"l_task_{variant}")
    copies: List[Tuple[str, str, str]] = []
    for item in task_layer.get("recipe", {}).get("copy", []):
        source = env_dir / item["source"]
        if not source.is_file() or sha256_file(source) != item["sha256"]:
            raise LayerError(f"{task}: COPY source {item['source']} differs from layers.json")
        copies.append((item["source"], str(source), item["sha256"]))
    refs = [LayerRef(id=task_layer["id"], kind="l_task", variant=variant, sha256=task_layer["sha256"],
                     task=task, phase=phase, copy_sources=tuple(copies))]
    if phase == "agent":
        agent = layer_by_id(doc, "l_agent")
        refs.append(LayerRef(id="l_agent", kind="l_agent", variant="agent", sha256=agent["sha256"],
                             task=task, phase=phase))
    return refs


# Manifests.


def meta_line(entry: dict) -> str:
    """One line of a layer's metadata listing, in the exact format that
    ``find -printf`` produces inside the sandbox (see ``FIND_PRINTF``)."""
    kind, mode, path = entry["type"], format(entry["mode"] & 0o7777, "o"), entry["path"]
    if kind == "f":
        return f"f {mode} {entry['size']} {path}"
    if kind == "l":
        return f"l {mode} - {path} -> {entry['link']}"
    return f"{kind} {mode} - {path}"


FIND_PRINTF = (
    "\\( -type d -printf 'd %m - %p\\n' \\) -o \\( -type l -printf 'l %m - %p -> %l\\n' \\) "
    "-o \\( -type f -printf 'f %m %s %p\\n' \\) -o -printf '%y %m - %p\\n'"
)


def expected_listings(layer: dict) -> Dict[str, bytes]:
    """``<id>.roots``, ``<id>.meta`` and ``<id>.sha256`` of a layer's file
    manifest, as the setup script compares them."""
    files = sorted(layer.get("files", []), key=lambda e: e["path"])
    for entry in files:
        if any(ch in entry["path"] for ch in ("\n", "\\")) or not entry["path"].startswith("/"):
            raise LayerError(f"unsupported path in manifest: {entry['path']!r}")
    roots = sorted(layer.get("roots", []))
    # Whole lines in byte order, as `LC_ALL=C sort` orders find's output.
    meta = "".join(line + "\n" for line in sorted(meta_line(e) for e in files))
    sums = "".join(f"{e['sha256']}  {e['path']}\n" for e in files if e["type"] == "f" and e.get("sha256"))
    return {
        f"{layer['id']}.roots": ("".join(r + "\n" for r in roots)).encode(),
        f"{layer['id']}.meta": meta.encode(),
        f"{layer['id']}.sha256": sums.encode(),
    }


# Setup script.


def shim_replay(shim_command: str, installer_url: str) -> str:
    """NeMo Evaluator's shim command with its two fetches of the latest uv
    installer pointed at the pinned installer (``file://``); nothing else of
    the command changes."""
    count = shim_command.count(UV_LATEST_INSTALL_URL)
    if count != 2:
        raise LayerError(f"shim command has {count} installer URLs, expected 2")
    return shim_command.replace(UV_LATEST_INSTALL_URL, installer_url)


def _q(value: str) -> str:
    return shlex.quote(value)


def _env_words(env: Dict[str, str]) -> str:
    return " ".join(_q(f"{k}={v}") for k, v in env.items())


def render_setup(doc: dict, refs: Sequence[LayerRef], *, mode: str = "apply",
                 image_env: Optional[Dict[str, str]] = None, workdir: Optional[str] = None,
                 payload_sha256: str) -> str:
    """The setup script (POSIX ``sh``; ``bash`` only for NUL separated
    environment files). ``mode`` ``apply`` runs in a sandbox; ``build`` is
    the same script without the L_agent archive, the manifest checks and the
    cleanup, used by ``setup/build_runtime_tree.py`` to build that archive."""
    if mode not in ("apply", "build"):
        raise LayerError(f"unknown setup mode {mode!r}")
    env = dict(image_env if image_env is not None else _env_list_to_dict(doc["image_env"]))
    env.setdefault("HOME", "/root")
    wd = workdir or doc.get("workdir") or "/"
    p = PAYLOAD_DIR
    out: List[str] = [
        "#!/bin/sh",
        f"# d153 runtime layers setup (layers.py format {FORMAT}, mode {mode}): "
        + " ".join(str(r) for r in refs),
        "umask 022",
        f"S={_q(STAGE_DIR)}",
        f"P={_q(p)}",
        f"W={_q(wd)}",
        f"IMG_ENV={_q(_env_words(env))}",
        "KEEP=; KEEPN=0",
        f"for n in ${{{KEEP_ENV_VAR}:-}}; do case \"$n\" in ''|*[!A-Za-z0-9_]*) continue;; esac; "
        "eval \"isset=\\${$n+x}\"; [ -n \"$isset\" ] || continue; eval \"v=\\$$n\"; "
        "KEEP=\"$KEEP '$(printf '%s=%s' \"$n\" \"$v\" | sed \"s/'/'\\\\\\\\''/g\")'\"; KEEPN=$((KEEPN + 1)); done",
        f"mark() {{ printf '{MARK}-STEP %s %s\\n' \"$1\" \"$(date +%s.%N)\"; }}",
        f"fail() {{ [ -n \"${{IDX:-}}\" ] && kill \"$IDX\" 2>/dev/null; printf '{MARK}-FAIL %s rc=%s\\n' \"$1\" \"$2\"; "
        f"for f in \"$S\"/out.*; do [ -f \"$f\" ] && tail -c 3000 \"$f\" | sed \"s|^|{MARK}-LOG ${{f##*/}}: |\"; done; "
        "exit 1; }",
        # Run a command line with exactly the given environment (eval keeps
        # the quoting of IMG_ENV words).
        "with_img_env() { ( eval \"exec env -i $KEEP $IMG_ENV \\\"\\$@\\\"\" ); }",
        # bash helper: env -i <extra K=V args> <NUL separated env file> CMD...
        "with_env_file() { f=$1; shift; n=$1; shift; eval \"set -- $KEEP \\\"\\$@\\\"\"; n=$((n + KEEPN)); "
        "/bin/bash -c 'mapfile -d \"\" -t E < \"$1\"; shift; "
        "n=$1; shift; exec env -i \"${@:1:$n}\" \"${E[@]}\" \"${@:$((n+1))}\"' d153 \"$f\" \"$n\" \"$@\"; }",
        "mark start",
        "cd \"$S\" || fail stage 1",
        f"echo {_q(payload_sha256)}'  payload.tar' | sha256sum -c --status || fail payload-sha256 $?",
        "mkdir -p \"$P\" && tar -xf payload.tar -C \"$P\" --no-same-owner || fail payload-extract $?",
        "rm -f payload.tar",
        "(cd \"$P\" && sha256sum -c --quiet --strict SHA256SUMS) > \"$S/out.sums\" 2>&1 || fail artifact-sha256 $?",
        "if [ -n \"${1:-}\" ]; then printf %s \"$1\" | base64 -d > \"$S/extra.env0\" || fail extra-env $?; "
        "else : > \"$S/extra.env0\"; fi",
        "mark verified",
    ]
    for ref in refs:
        layer = layer_by_id(doc, ref.id)
        if ref.kind == "l_task":
            out += _l_task_lines(layer, ref)
            if mode == "apply":
                out.append(f"check {ref.id}")
            out.append(f"mark {ref.id}")
            # The reference exec server inherits the container's login shell
            # environment, which already saw the image (with L_task).
            out += [
                "cd \"$W\" || fail workdir 1",
                "eval \"set -- $IMG_ENV\"",
                "n=$#; with_env_file \"$S/extra.env0\" \"$n\" \"$@\" /bin/sh -lc 'env -0' > \"$S/login.env0\" "
                "2> \"$S/out.login\" || fail login-env $?",
                "mark login-env",
            ]
        elif ref.kind == "l_agent":
            out += _l_agent_lines(layer, mode)
            if mode == "apply":
                out.append(f"check {ref.id}")
            out.append(f"mark {ref.id}")
        else:
            raise LayerError(f"unknown layer kind {ref.kind!r}")
    out += [
        f"printf '{MARK}-LOGINENV %s\\n' \"$(base64 -w0 < \"$S/login.env0\")\"",
    ]
    if mode == "apply":
        out += ["cd / && rm -rf \"$S\""]
    out += [f"printf '{MARK}-OK\\n'", "exit 0"]
    check_fn = [
        "check() {",
        "  if [ -s \"$P/expected/$1.sha256\" ]; then ( cd / && sha256sum -c --quiet --strict "
        "\"$P/expected/$1.sha256\" ) > \"$S/out.check-$1\" 2>&1 || fail \"check-$1-sha256\" $?; fi",
        "  /bin/bash -c 'mapfile -t R < \"$1\"; find \"${R[@]}\" " + FIND_PRINTF.replace("'", "\"") + "' d153 "
        "\"$P/expected/$1.roots\" 2>> \"$S/out.check-$1\" | LC_ALL=C sort > \"$S/got-$1.meta\"",
        "  if ! cmp -s \"$S/got-$1.meta\" \"$P/expected/$1.meta\"; then "
        "diff \"$P/expected/$1.meta\" \"$S/got-$1.meta\" | head -20 >> \"$S/out.check-$1\"; fail \"check-$1-meta\" 1; fi",
        "}",
    ]
    # Functions must be defined before use: insert after the helpers.
    insert_at = out.index("mark start")
    out[insert_at:insert_at] = check_fn
    return "\n".join(out) + "\n"


def _env_list_to_dict(items: Iterable[str]) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep:
            raise LayerError(f"bad environment entry {item!r}")
        result[key] = value
    return result


def _l_task_lines(layer: dict, ref: LayerRef) -> List[str]:
    """Docker semantics: each RUN is ``/bin/sh -c <argument>`` with the image
    ENV and ``HOME``, in the WORKDIR, as root; COPY makes missing parents
    (0755) and keeps the source file mode."""
    recipe = layer["recipe"]
    lines = ["cd \"$W\" || fail workdir 1"]
    copies = {item["source"]: item for item in recipe.get("copy", [])}
    for index, step in enumerate(recipe["steps"]):
        name = f"{ref.id}-{index}"
        if step["op"] == "RUN":
            command = step["replay"]
            extra = " ".join(_q(f"{k}={v}") for k, v in step.get("env", {}).items())
            if step.get("serve"):
                lines += [
                    f"{PY311} -I -S -B -m http.server {INDEX_PORT} --bind 127.0.0.1 --directory "
                    f"\"$P/{step['serve']}\" > \"$S/out.{name}-index\" 2>&1 &",
                    "IDX=$!",
                    "i=0; until curl -sf -o /dev/null http://127.0.0.1:" + str(INDEX_PORT) + "/simple/; do "
                    "i=$((i + 1)); [ $i -gt 100 ] && fail " + name + "-index 1; sleep 0.1; done",
                ]
            lines.append(
                f"with_img_env {extra} /bin/sh -c {_q(command)} > \"$S/out.{name}\" 2>&1 || fail {name} $?"
            )
            if step.get("serve"):
                lines.append("kill $IDX 2>/dev/null; wait $IDX 2>/dev/null; IDX=")
        elif step["op"] == "COPY":
            item = copies[step["source"]]
            dest = item["dest"]
            parent = str(PurePosixPath(dest).parent)
            lines.append(
                f"mkdir -p {_q(parent)} && cp \"$P/{PSF_COPY_DIR}/{item['source']}\" {_q(dest)} "
                f"&& chmod {item['mode']:o} {_q(dest)} || fail {name} $?"
            )
        else:
            raise LayerError(f"unknown recipe op {step['op']!r}")
    return lines


def _l_agent_lines(layer: dict, mode: str) -> List[str]:
    recipe = layer["recipe"]
    extra = recipe["shim_env"]
    words = " ".join(_q(f"{k}={v}") for k, v in extra.items())
    lines = [
        "cd \"$W\" || fail workdir 1",
        # The reference exec server runs `bash -c <command>` in the login
        # environment; the shim itself checks python3 and installs.
        f"with_env_file \"$S/login.env0\" {len(extra)} {words} /bin/bash -c \"$(cat \"$P/shim.cmd\")\" "
        "> \"$S/out.shim\" 2>&1 || fail shim $?",
        f"grep -q {_q(recipe['shim_marker'])} \"$S/out.shim\" || fail shim-marker 1",
    ]
    if mode == "apply":
        for path in recipe.get("delete", []):
            lines.append(f"rm -rf {_q(path)} || fail l_agent-delete $?")
        lines.append(
            "tar -xzpf \"$P/l_agent.tar.gz\" -C / --numeric-owner > \"$S/out.extract\" 2>&1 "
            "|| fail l_agent-extract $?"
        )
        if recipe.get("pyc_relink"):
            lines.append(
                f"{PY311} -I -S -B \"$P/pyc_relink.py\" \"$P/pyc_relink.lst\" > \"$S/out.relink\" 2>&1 "
                "|| fail l_agent-pyc-relink $?"
            )
    return lines


# Staging.


def _artifacts_for(doc: dict, refs: Sequence[LayerRef], mode: str) -> List[dict]:
    seen: Dict[str, dict] = {}
    for ref in refs:
        layer = layer_by_id(doc, ref.id)
        for item in layer.get("artifacts", []):
            if mode == "build" and item["name"] == "l_agent.tar.gz":
                continue
            seen.setdefault(item["name"], item)
    return [seen[name] for name in sorted(seen)]


def _tar_add_bytes(archive: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    archive.addfile(info, io.BytesIO(data))


def _tar_add_file(archive: tarfile.TarFile, name: str, path: Path, mode: int = 0o644) -> None:
    info = tarfile.TarInfo(name)
    info.size = path.stat().st_size
    info.mode = mode
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    with open(path, "rb") as stream:
        archive.addfile(info, stream)


_VERIFIED: Dict[Tuple[str, str], float] = {}
# The stage cache is keyed by this module's own bytes too, so a changed
# setup script or manifest format never reuses an old stage archive.
_CODE_SHA256 = sha256_file(__file__)
_STAGE_LOCK = threading.Lock()


def _verify_artifact(layers_dir: Path, item: dict) -> Path:
    path = layers_dir / item["name"]
    if not path.is_file():
        raise LayerError(f"layer artifact missing: {path}")
    key = (str(path), item["sha256"])
    stamp = path.stat().st_mtime
    if _VERIFIED.get(key) != stamp:
        if path.stat().st_size != item["size"] or sha256_file(path) != item["sha256"]:
            raise LayerError(f"layer artifact {item['name']} differs from layers.json")
        _VERIFIED[key] = stamp
    return path


def write_payload(doc: dict, refs: Sequence[LayerRef], layers_dir: os.PathLike, target: os.PathLike,
                  *, mode: str = "apply") -> str:
    """Write the inner payload archive (artifacts verified by sha256, the
    COPY sources of the task, the shim command and the manifests) to
    ``target``; return its sha256."""
    layers_dir = Path(layers_dir)
    sums: List[str] = []
    target = Path(target)
    with tarfile.open(target, "w", format=tarfile.PAX_FORMAT) as archive:
        for item in _artifacts_for(doc, refs, mode):
            path = _verify_artifact(layers_dir, item)
            _tar_add_file(archive, item["name"], path)
            sums.append(f"{item['sha256']}  {item['name']}")
        wheels = [item for item in _artifacts_for(doc, refs, mode) if item["name"].startswith(PSF_WHEELS_DIR + "/")]
        if wheels:
            for name, data in simple_index(wheels).items():
                _tar_add_bytes(archive, name, data)
                sums.append(f"{hashlib.sha256(data).hexdigest()}  {name}")
        for ref in refs:
            for source, local, digest in ref.copy_sources:
                name = f"{PSF_COPY_DIR}/{source}"
                if sha256_file(local) != digest:
                    raise LayerError(f"COPY source {local} changed")
                _tar_add_file(archive, name, Path(local))
                sums.append(f"{digest}  {name}")
            layer = layer_by_id(doc, ref.id)
            if ref.kind == "l_agent":
                recipe = layer["recipe"]
                replay = shim_replay(recipe["shim_command"], f"file://{PAYLOAD_DIR}/{UV_AGENT_DIR}/install.sh")
                data = replay.encode()
                _tar_add_bytes(archive, "shim.cmd", data)
                sums.append(f"{hashlib.sha256(data).hexdigest()}  shim.cmd")
                if mode == "apply" and recipe.get("pyc_relink"):
                    for name, data in (("pyc_relink.py", PYC_RELINK.encode()),
                                       ("pyc_relink.lst", "".join(f"{a}\t{b}\t{c}\n" for a, b, c in
                                                                  recipe["pyc_relink"]).encode())):
                        _tar_add_bytes(archive, name, data)
                        sums.append(f"{hashlib.sha256(data).hexdigest()}  {name}")
            if mode == "apply":
                for name, data in expected_listings(layer).items():
                    _tar_add_bytes(archive, f"expected/{name}", data)
                    sums.append(f"{hashlib.sha256(data).hexdigest()}  expected/{name}")
        listing = ("\n".join(sorted(sums, key=lambda s: s.split("  ", 1)[1])) + "\n").encode()
        _tar_add_bytes(archive, "SHA256SUMS", listing)
    return sha256_file(target)


def simple_index(wheels: Sequence[dict]) -> Dict[str, bytes]:
    """PEP 503 pages for the payload's psf wheels (relative links with the
    sha256 fragment), served by the loopback index."""
    groups: Dict[str, List[dict]] = {}
    for item in wheels:
        filename = item["name"].rsplit("/", 1)[1]
        project = re.sub(r"[-_.]+", "-", filename.split("-", 1)[0]).lower()
        groups.setdefault(project, []).append(dict(item, filename=filename))
    pages = {}
    root = ["<!DOCTYPE html>", "<html><body>"]
    for project in sorted(groups):
        root.append(f'<a href="{project}/">{project}</a><br/>')
        body = ["<!DOCTYPE html>", "<html><body>"]
        for item in sorted(groups[project], key=lambda i: i["filename"]):
            body.append(f'<a href="../../wheels/{item["filename"]}#sha256={item["sha256"]}">{item["filename"]}</a><br/>')
        body.append("</body></html>")
        pages[f"{PSF_INDEX_DIR}/{project}/index.html"] = ("\n".join(body) + "\n").encode()
    root.append("</body></html>")
    pages[f"{PSF_INDEX_DIR}/index.html"] = ("\n".join(root) + "\n").encode()
    return pages


@dataclass
class Stage:
    """The archive ``copy_in`` places in ``/opt/d153/stage``."""

    path: Path
    sha256: str
    size: int
    payload_sha256: str
    setup: str


def build_stage(doc: dict, refs: Sequence[LayerRef], layers_dir: os.PathLike, *, mode: str = "apply",
                image_env: Optional[Dict[str, str]] = None, workdir: Optional[str] = None,
                cache_dir: Optional[os.PathLike] = None) -> Stage:
    """The outer stage archive (``setup.sh`` plus ``payload.tar``), cached on
    disk per plan, image environment and work directory, because every
    sandbox of a variant uploads the same bytes. Several shard processes may
    share the cache directory: the archive and its metadata are each
    replaced atomically (the build is deterministic, so any process's copy
    has the same bytes), and metadata that cannot be read counts as a miss."""
    cache = Path(cache_dir) if cache_dir else Path(tempfile.gettempdir()) / f"d153-layers-{os.getuid()}"
    cache.mkdir(parents=True, exist_ok=True)
    key_src = json.dumps({
        "format": FORMAT, "mode": mode, "refs": [(r.id, r.sha256, r.copy_sources and
                                                  [c[2] for c in r.copy_sources]) for r in refs],
        "image_env": image_env, "workdir": workdir,
        "layers": hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest(),
        "code": _CODE_SHA256,
    }, sort_keys=True)
    key = hashlib.sha256(key_src.encode()).hexdigest()[:24]
    outer = cache / f"stage-{key}.tar"
    meta = cache / f"stage-{key}.json"
    with _STAGE_LOCK:
        if outer.is_file() and meta.is_file():
            try:
                info = json.loads(meta.read_text())
                if outer.stat().st_size == info["size"]:
                    return Stage(path=outer, sha256=info["sha256"], size=info["size"],
                                 payload_sha256=info["payload_sha256"], setup=info["setup"])
            except (OSError, ValueError, KeyError, TypeError):
                pass
        tmp_payload = cache / f".payload-{key}-{os.getpid()}.tar"
        tmp_outer = cache / f".stage-{key}-{os.getpid()}.tar"
        tmp_meta = cache / f".stage-{key}-{os.getpid()}.json"
        try:
            payload_sha = write_payload(doc, refs, layers_dir, tmp_payload, mode=mode)
            setup = render_setup(doc, refs, mode=mode, image_env=image_env, workdir=workdir,
                                 payload_sha256=payload_sha)
            with tarfile.open(tmp_outer, "w", format=tarfile.PAX_FORMAT) as archive:
                _tar_add_bytes(archive, "setup.sh", setup.encode(), 0o755)
                _tar_add_file(archive, "payload.tar", tmp_payload)
            digest = sha256_file(tmp_outer)
            size = tmp_outer.stat().st_size
            tmp_meta.write_text(json.dumps({"sha256": digest, "size": size, "payload_sha256": payload_sha,
                                            "setup": setup}))
            os.replace(tmp_outer, outer)
            os.replace(tmp_meta, meta)
        finally:
            for tmp in (tmp_payload, tmp_outer, tmp_meta):
                if tmp.exists():
                    tmp.unlink()
    return Stage(path=outer, sha256=digest, size=size, payload_sha256=payload_sha, setup=setup)


def setup_argv(extra_env: Optional[Dict[str, str]] = None) -> List[str]:
    """The setup exec's argv; the container environment travels as base64
    of NUL separated ``K=V`` items (it joins the login shell's start
    environment, as on the reference container)."""
    argv = ["/bin/sh", f"{STAGE_DIR}/setup.sh"]
    if extra_env:
        blob = b"".join(f"{k}={v}".encode() + b"\0" for k, v in extra_env.items())
        argv.append(base64.b64encode(blob).decode())
    return argv


def parse_environ(blob: bytes) -> Dict[str, str]:
    """``env -0`` output as a dict."""
    env: Dict[str, str] = {}
    for item in blob.split(b"\0"):
        if not item:
            continue
        key, sep, value = item.decode("utf-8", "surrogateescape").partition("=")
        if sep and key:
            env[key] = value
    return env


DROP_ENV_PREFIXES = ("E2B_", "RSI_SANDBOX_")


def parse_setup_output(stdout: bytes) -> Tuple[bool, Dict[str, str], Dict[str, float], List[str]]:
    """``(ok, login_env, step_seconds, failures)`` from the setup script's
    stdout. Step seconds are measured from the ``start`` mark."""
    ok = False
    login: Dict[str, str] = {}
    marks: List[Tuple[str, float]] = []
    failures: List[str] = []
    for raw in stdout.decode("utf-8", "replace").splitlines():
        if raw.startswith(f"{MARK}-STEP "):
            parts = raw.split()
            if len(parts) == 3:
                try:
                    marks.append((parts[1], float(parts[2])))
                except ValueError:
                    pass
        elif raw.startswith(f"{MARK}-LOGINENV "):
            env = parse_environ(base64.b64decode(raw.split(" ", 1)[1].strip()))
            login = {k: v for k, v in env.items() if not k.startswith(DROP_ENV_PREFIXES)}
        elif raw.startswith(f"{MARK}-FAIL") or raw.startswith(f"{MARK}-LOG"):
            failures.append(raw)
        elif raw.strip() == f"{MARK}-OK":
            ok = True
    steps: Dict[str, float] = {}
    if marks:
        start = marks[0][1]
        previous = start
        for name, at in marks[1:]:
            steps[name] = round(at - previous, 3)
            previous = at
        steps["total"] = round(previous - start, 3)
    return ok and not any(f.startswith(f"{MARK}-FAIL") for f in failures), login, steps, failures


# Apply.


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


async def _call(broker: Any, name: str, *args, **kwargs):
    """A broker method that may be async (WP2 ``AsyncBroker``), a sync RSI
    client method (run in a thread), or reached through ``call(name, ...)``."""
    method = getattr(broker, name, None)
    if method is not None and callable(method):
        if inspect.iscoroutinefunction(method):
            return await method(*args, **kwargs)
        return await asyncio.to_thread(method, *args, **kwargs)
    if hasattr(broker, "call"):
        return await _maybe_await(broker.call(name, *args, **kwargs))
    raise LayerError(f"broker has no {name}")


async def _upload(broker: Any, env_id: str, stage: Stage, service: str) -> None:
    put_tar = getattr(broker, "put_tar", None)
    if put_tar is not None and inspect.iscoroutinefunction(put_tar):
        with open(stage.path, "rb") as stream:
            await put_tar(env_id, STAGE_DIR, stream, service=service)
        return
    with open(stage.path, "rb") as stream:
        staged = await _call(broker, "upload_stage", stream)
    stage_id = staged["stage_id"] if isinstance(staged, dict) else staged
    await _call(broker, "copy_in", env_id, service, STAGE_DIR, stage_id)


async def _exec(broker: Any, env_id: str, argv: List[str], service: str,
                timeout_sec: float) -> Tuple[str, Optional[int], bytes, bytes]:
    run = getattr(broker, "run", None)
    if run is not None and inspect.iscoroutinefunction(run):
        outcome = await run(env_id, argv, service=service, user="root", cwd="/", timeout_sec=timeout_sec)
        return outcome.state, outcome.exit_code, outcome.stdout, outcome.stderr
    exec_id = await _call(broker, "exec_start", env_id, service, argv, cwd="/", env={}, user="root",
                          timeout_sec=timeout_sec, merge_stderr=False)
    out: List[bytes] = []
    err: List[bytes] = []
    offsets = [0, 0]
    while True:
        view = await _call(broker, "exec_wait", exec_id, offsets[0], offsets[1], 25, 1 << 20)
        for index, name in enumerate(("stdout", "stderr")):
            data = base64.b64decode(view.get(name + "_b64") or b"")
            (out if index == 0 else err).append(data)
            offsets[index] = view.get(name + "_offset", offsets[index] + len(data))
        if view.get("state") != "running" and offsets == [view.get("stdout_total", offsets[0]),
                                                          view.get("stderr_total", offsets[1])]:
            return view.get("state"), view.get("exit_code"), b"".join(out), b"".join(err)


async def apply(broker: Any, env_id: str, plan: Sequence[LayerRef], *, layers_dir: Optional[os.PathLike] = None,
                service: str = "main", image_env: Optional[Dict[str, str]] = None,
                container_env: Optional[Dict[str, str]] = None, cwd: Optional[str] = None,
                layers: Optional[dict] = None, cache_dir: Optional[os.PathLike] = None,
                timeout_sec: float = 1800.0) -> ApplyResult:
    """Apply ``plan`` to a running sandbox: one upload of the stage archive
    to ``/opt/d153/stage`` and one setup exec. ``image_env`` is the image's
    config Env (``images.json``), ``container_env`` the sandbox spec's
    environment (it joins the login shell's start environment, as on the
    reference container), ``cwd`` the image WORKDIR. Raises ``LayerError``
    unless every step and every manifest check passed."""
    started = time.monotonic()
    refs = list(plan)
    if not refs:
        return ApplyResult(login_env={}, seconds=0.0)
    if layers_dir is None:
        layers_dir = os.environ.get(LAYERS_DIR_ENV)
    if not layers_dir:
        raise LayerError("layers_dir is not set")
    doc = layers if layers is not None else load_layers(layers_dir=layers_dir)
    workdir = cwd or doc.get("workdir")
    stage = await asyncio.to_thread(build_stage, doc, refs, Path(layers_dir), mode="apply",
                                    image_env=image_env, workdir=workdir, cache_dir=cache_dir)
    await _upload(broker, env_id, stage, service)
    uploaded = time.monotonic()
    state, code, stdout, stderr = await _exec(broker, env_id, setup_argv(container_env), service, timeout_sec)
    ok, login, steps, failures = parse_setup_output(stdout)
    if state != "exited" or code != 0 or not ok:
        detail = "\n".join(failures)[-3000:] or stderr.decode("utf-8", "replace")[-3000:]
        raise LayerError(f"layer setup failed (state {state}, rc {code}): {detail}")
    if not login.get("PATH"):
        raise LayerError("layer setup returned no login environment")
    steps = dict(steps)
    steps["upload"] = round(uploaded - started, 3)
    return ApplyResult(login_env=login, seconds=round(time.monotonic() - started, 3), steps=steps,
                       stage_bytes=stage.size, plan=tuple(str(r) for r in refs))
