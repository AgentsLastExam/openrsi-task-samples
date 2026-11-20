#!/usr/bin/env python3
"""Build ``environment/locks/verify-mirror.lock`` (DESIGN_v3 5.6, work package 5).

The SWE-bench Verified verifier (each task's ``tests/test.sh``) needs the
network at grade time in three ways, and the lock pins every byte of it at
the cutoff T so that an offline verify sandbox can get the same bits from a
loopback mirror (``environment/tools/d153nel/pymirror.py`` and
``pymirrord.py``):

1. ``python -m pip install -e .`` (and its variants) installs the build
   backend of a ``pyproject.toml`` project in an isolated environment, and
   a legacy ``setup.py`` may fetch ``setup_requires``;
2. ``uv run parser.py`` resolves and installs the parser closure
   (swebench 4.0.3, datasets 2.16.1, fastcore<1.11) for Python 3.11;
3. swebench's ``make_test_spec`` inside the parser downloads the instance's
   ``requirements.txt`` or ``environment.yml`` from GitHub raw.

Subcommands, in pipeline order (every network or heavy step runs on the
cluster; the result files carry no site values):

``plan``       per instance facts from the task tar, the image configs and
               the SWE-bench task Dockerfiles that built the images (env
               class, install command, testbed edits, gold build edits).
``build-census`` which testbed trees have ``pyproject.toml`` or
               ``setup_requires`` (GitHub raw at the base commit).
``ghraw``      records item 3 with swebench 4.0.3's own code (``uv run``).
``asof-serve`` a PEP 503 index of PyPI as of T (files uploaded at or before
               T only) that logs every page and file per client tag; with
               ``--census`` it is also a logging CONNECT proxy (the online
               side of the rig acceptance runs it inside the sandbox).
``replica``    runs the real pip of each instance's env class (exact pip,
               Python minor and glibc of the image, through Apptainer) on
               the testbed tree against the as of T index and records what
               it fetches (item 1); runs uv 0.7.13 on the parser header
               (item 2).
``assemble``   writes the lock from the plan, the recordings and the index
               cache.
``fetch``      materializes a mirror directory from the lock (sha256
               checked); ``check`` verifies lock invariants and a mirror.
``sample``     the stratified held out acceptance sample.
``rig-accept`` the M1 acceptance on the cluster plus E2B rig (see
               ``setup/m1/README.md``): gold and empty patches verified
               online (as of T index plus census) and offline (mirror).
``rig-job``    the Slurm job body around ``rig-accept``: the rig's broker,
               the step with its endpoint, the broker's cleanup proof.
``rig-submit`` writes and submits a job (any subcommand) with the rig's
               uncommitted site file.
``envcheck``   pip of every testbed env class and uv 0.7.13 install from
               the mirror with no network (Apptainer ``--network none``).
``web-rig``    the recorded web replay of decision 13 on the rig (inside
               ``rig-job``): ``--phase online`` (the official public verify
               of the four sphinx mini instances whose tests reach public
               hosts), ``record`` (the same through the recorder of
               ``environment/web-replay/webreplayd.py``) and ``replay``
               (Work's dev backend, network none, with the replay) for the
               gold and an empty patch, then the acceptance.
``web-assemble`` the recordings to ``environment/web-replay``
               (``<instance>.json`` and ``index.json``).

The pipeline that made the committed lock, from a work directory on the
cluster (``SIF`` is a SWE-bench image SIF of the rig, ``UV`` a recent uv,
``UV0713`` the task images' uv):

    plan --configs CONFIGS --dockerfiles DF_HEAD DF_fd3d0f84 DF_c3767bf1 DF_pre --out plan.json
    build-census --plan plan.json --cache srcfiles --out build-census.json
    ghraw --uv UV --out ghraw
    rig-submit ... replica --plan plan.json --build-census build-census.json --work replica
        --uv UV --uv-task UV0713 --sif SIF --asof-cache asof-cache --all --resume
        --parser-python 3.11.10 3.11.11
    assemble --plan plan.json --build-census build-census.json --ghraw ghraw
        --replica replica/replica.json --asof-log replica/asof.log --asof-cache asof-cache
    fetch --out mirror --asof-cache asof-cache --ghraw ghraw; check --mirror mirror
    rig-submit ... envcheck --plan plan.json --mirror mirror --work envcheck --uv UV
        --uv-task UV0713 --sif SIF
    sample --exclude-from tests/assets/network-grade-allowed.json --out sample.json
    rig-submit ... rig-job ... rig-accept --ids mini+sample --mirror mirror ...

Standard library only at import time, so ``asof-serve`` also runs as
``python3.11 -I -S build_mirror_lock.py asof-serve ...`` in a sandbox.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import datetime as _dt
import hashlib
import html
import io
import json
import os
import re
import select
import shlex
import shutil
import socket
import socketserver
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

HERE = Path(__file__).resolve().parent
TASK_ROOT = HERE.parent
CUTOFF = "2026-07-22T13:16:11Z"
UPSTREAM = "https://pypi.org/simple"
PARSER_REQUIREMENTS = ["swebench==4.0.3", "datasets==2.16.1", "fastcore<1.11"]
PARSER_HEADER = (
    "# /// script\n"
    '# requires-python = ">=3.11"\n'
    '# dependencies = ["swebench==4.0.3", "datasets==2.16.1", "fastcore<1.11"]\n'
    "# ///\n"
)
UV_TASK_VERSION = "0.7.13"
LOCK_FORMAT = 1
LOCK_KIND = "d153-verify-mirror-lock"
BUILD_FILES = {"setup.py", "setup.cfg", "pyproject.toml"}
_NORMALIZE = re.compile(r"[-_.]+")
_HEREDOC = re.compile(r"RUN <<(EOF_\w+)\n(.*?)\n\1\n", re.S)


def normalize(name: str) -> str:
    return _NORMALIZE.sub("-", name).lower()


def stamp() -> str:
    now = _dt.datetime.now(_dt.timezone.utc)
    kst = now.astimezone(_dt.timezone(_dt.timedelta(hours=9)))
    return f"{now:%Y-%m-%dT%H:%M:%SZ} ({kst:%H:%M:%S} KST)"


def log(message: str) -> None:
    print(f"[mirror {stamp()}] {message}", file=sys.stderr, flush=True)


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


def parse_time(value: str) -> _dt.datetime:
    value = value.strip().replace("Z", "+00:00")
    if "." in value:
        head, _, tail = value.partition(".")
        frac = re.match(r"\d+", tail).group(0)
        value = head + "." + frac[:6].ljust(6, "0") + tail[len(frac):]
    moment = _dt.datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=_dt.timezone.utc)


# == the task tar ==


def read_tasks(tasks_tar) -> dict[str, dict]:
    """``{instance: {config, test_sh}}`` from the vendored Harbor task tar."""
    out: dict[str, dict] = {}
    with tarfile.open(tasks_tar) as archive:
        for member in archive.getmembers():
            parts = member.name.split("/")
            if not member.isfile() or len(parts) != 3 or parts[1] != "tests":
                continue
            data = archive.extractfile(member).read()
            entry = out.setdefault(parts[0], {})
            if parts[2] == "config.json":
                entry["config"] = json.loads(data)
            elif parts[2] == "test.sh":
                entry["test_sh"] = data.decode("utf-8")
    return out


def test_sh_steps(text: str) -> dict:
    """The repository setup and install commands that ``test.sh`` runs
    before the tests, and the parser header it writes."""
    head = text.split("#First we reset", 1)[0]
    head = head.split("conda activate testbed", 1)[1] if "conda activate testbed" in head else head
    skip = {"set -x", "set +x", "set -uo pipefail -x", "cd /testbed"}
    lines = [line.strip() for line in head.splitlines()]
    lines = [line for line in lines if line and not line.startswith("#") and line not in skip]
    install = [line for line in lines if " pip install" in line or "setup.py install" in line]
    if len(install) > 1:
        raise SystemExit(f"more than one install command: {install}")
    match = re.search(r"cat > parser\.py <<EOF\n(# /// script\n.*?# ///\n)", text, re.S)
    return {"install": install[0] if install else None,
            "setup": [line for line in lines if line not in install],
            "parser_header": match.group(1) if match else None}


def patch_files(patch: str) -> list[str]:
    return re.findall(r"^diff --git a/(\S+) b/", patch, re.M)


def is_build_file(path: str) -> bool:
    base = path.rsplit("/", 1)[-1]
    return "/" not in path and (base in BUILD_FILES or re.match(r"requirements.*\.txt$", base) is not None)


# == plan ==


def heredocs(dockerfile: str) -> list[tuple[str, str]]:
    return _HEREDOC.findall(dockerfile)


def blake_id(content: str) -> str:
    """SWE-bench's ``generate_heredoc_delimiter`` (main 02e7a74, utils.py)."""
    delimiter = f"EOF_{hashlib.blake2b(content.encode()).hexdigest()[:12]}"
    while delimiter in content:
        delimiter = f"EOF_{hashlib.blake2b(content.encode() + delimiter.encode()).hexdigest()[:12]}"
    return delimiter


def env_facts(script: str) -> dict:
    match = re.search(r"cat <<'(EOF_\w+)' > /root/environment\.yml\n(.*?)\n\1", script, re.S)
    if not match:
        raise ValueError("env script without environment.yml")
    conda: dict[str, str] = {}
    pip: dict[str, str] = {}
    in_pip = False
    for raw in match.group(2).splitlines():
        line = raw.rstrip()
        item = re.match(r"^(\s*)- (.*)$", line)
        if not item:
            if not line.startswith(" "):
                in_pip = False
            continue
        indent, spec = len(item.group(1)), item.group(2).strip()
        if spec == "pip:":
            in_pip = True
            continue
        if in_pip and indent > 2:
            name, _, version = spec.partition("==")
            pip[normalize(name)] = version
        else:
            in_pip = False
            name, _, rest = spec.partition("=")
            conda[normalize(name)] = rest.split("=")[0]
    def pick(name):
        return pip.get(name) or conda.get(name)
    return {"python": conda.get("python"), "pip": pick("pip"), "setuptools": pick("setuptools"),
            "wheel": pick("wheel"), "conda": conda, "pip_packages": pip,
            "yml_sha256": sha256_bytes(match.group(2).encode())}


def testbed_facts(script: str) -> dict:
    lines = [line.strip() for line in script.splitlines()]
    mods = [line for line in lines if line.startswith(("sed ", "grep -q "))]
    install = [line for line in lines if line.startswith("python -m pip install") or line.startswith("python setup.py")]
    system = [line for line in lines if "apt-get" in line or line.startswith(("echo 'en_US", "locale-gen"))]
    return {"mods": mods, "install": install, "system": system}


def cmd_plan(args) -> int:
    tasks = read_tasks(args.tasks)
    splits = json.loads(Path(args.splits).read_text())["datasets"]
    mini = set(splits["mini"]["ids"])
    heldout = set(splits["heldout"]["ids"])
    configs = Path(args.configs)
    plan: dict[str, dict] = {}
    problems = []
    for iid in sorted(tasks):
        task = tasks[iid]
        config = task["config"]
        steps = test_sh_steps(task["test_sh"])
        history = json.loads((configs / f"{iid}.json").read_text())["history"]
        ids = re.findall(r"/dev/pipes/(EOF_\w+)", " ".join(h.get("created_by", "") for h in history))
        chosen = None
        for directory in args.dockerfiles:
            path = Path(directory) / f"{iid}.Dockerfile"
            if not path.exists():
                continue
            docs = heredocs(path.read_text())
            if [d for d, _ in docs] == ids:
                chosen = (path, docs)
                break
        if chosen is None:
            problems.append(f"{iid}: no Dockerfile with heredocs {ids}")
            continue
        path, docs = chosen
        env, testbed = docs[0][1], docs[-1][1]
        facts = env_facts(env)
        tb = testbed_facts(testbed)
        gold_build = [f for f in patch_files(config["patch"]) if is_build_file(f)]
        plan[iid] = {
            "repo": config["repo"], "version": config["version"],
            "split": "mini" if iid in mini else "heldout" if iid in heldout else None,
            "base_commit": config["base_commit"],
            "environment_setup_commit": config.get("environment_setup_commit"),
            "install": steps["install"], "setup": steps["setup"],
            "parser_header_ok": steps["parser_header"] == PARSER_HEADER,
            "env": {k: facts[k] for k in ("python", "pip", "setuptools", "wheel", "yml_sha256")},
            "env_packages": sorted(set(facts["conda"]) | set(facts["pip_packages"])),
            "heredocs": {"env": docs[0][0], "testbed": docs[-1][0],
                         "env_id_ok": blake_id(env) == docs[0][0], "testbed_id_ok": blake_id(testbed) == docs[-1][0],
                         "dockerfile": f"{Path(path).parent.name}/{Path(path).name}",
                         "dockerfile_sha256": sha256_file(path)},
            "testbed_mods": tb["mods"], "testbed_install": tb["install"], "testbed_system": tb["system"],
            "gold_build_files": gold_build,
        }
        if steps["install"] and tb["install"] and steps["install"] not in tb["install"]:
            plan[iid]["install_differs_from_image_build"] = True
    if problems:
        for line in problems[:20]:
            log(line)
        raise SystemExit(f"{len(problems)} instances without a matching Dockerfile")
    bad_ids = [i for i, p in plan.items() if not (p["heredocs"]["env_id_ok"] and p["heredocs"]["testbed_id_ok"])]
    bad_header = [i for i, p in plan.items() if not p["parser_header_ok"]]
    if bad_header:
        raise SystemExit(f"parser header differs from {PARSER_REQUIREMENTS} in {bad_header[:5]}")
    out = {"format": 1, "kind": "d153-verify-mirror-plan", "cutoff": CUTOFF, "count": len(plan),
           "tasks_sha256": sha256_file(args.tasks), "heredoc_hash_mismatch": bad_ids, "instances": plan}
    write_json(args.out, out)
    log(f"plan: {len(plan)} instances, heredoc id recomputation mismatches {len(bad_ids)}")
    return 0


# == ghraw: swebench 4.0.3's own GitHub raw fetches ==

GHRAW_CHILD = r'''
import hashlib, json, socket, sys, tarfile, traceback
from pathlib import Path
from urllib.parse import urlsplit

tasks_tar, out = sys.argv[1], Path(sys.argv[2])
ids = set(json.loads(Path(sys.argv[3]).read_text())) if len(sys.argv) > 3 else None
connects = []
original_connect = socket.socket.connect
def connect(self, address):
    connects.append(list(address)[:2] if isinstance(address, tuple) else str(address))
    return original_connect(self, address)
socket.socket.connect = connect
original_getaddrinfo = socket.getaddrinfo
lookups = []
def getaddrinfo(host, *a, **k):
    lookups.append(host)
    return original_getaddrinfo(host, *a, **k)
socket.getaddrinfo = getaddrinfo

import requests
calls = []
original_get = requests.get
def get(url, *a, **k):
    response = original_get(url, *a, **k)
    calls.append((url, response.status_code, response.headers.get("content-type"), response.content))
    return response
requests.get = get
import swebench
from swebench.harness.test_spec import python as tsp
from swebench.harness.test_spec.test_spec import make_test_spec

result = {"swebench": swebench.__version__, "requests": requests.__version__, "instances": {}}
with tarfile.open(tasks_tar) as archive:
    members = {m.name: m for m in archive.getmembers()}
    names = sorted(n.split("/")[0] for n in members if n.endswith("/tests/config.json"))
    for iid in names:
        if ids is not None and iid not in ids:
            continue
        datum = json.loads(archive.extractfile(members[f"{iid}/tests/config.json"]).read())
        for fn in (tsp.get_requirements_by_commit, tsp.get_environment_yml_by_commit):
            fn.cache_clear()
        calls.clear(); connects.clear(); lookups.clear()
        error = None
        try:
            make_test_spec(datum)
        except Exception:
            error = traceback.format_exc()[-1500:]
        fetched = []
        for url, status, ctype, body in calls:
            parts = urlsplit(url)
            target = out / "files" / parts.netloc / parts.path.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and target.read_bytes() != body:
                raise SystemExit(f"{url}: two different bodies")
            target.write_bytes(body)
            fetched.append({"url": url, "status": status, "content_type": ctype,
                            "sha256": hashlib.sha256(body).hexdigest(), "size": len(body)})
        result["instances"][iid] = {"fetches": fetched, "lookups": sorted(set(lookups)),
                                    "connects": len(connects), "error": error}
(out / "ghraw.json").write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")
print(json.dumps({"instances": len(result["instances"]),
                  "fetching": sum(1 for v in result["instances"].values() if v["fetches"]),
                  "errors": sum(1 for v in result["instances"].values() if v["error"])}))
'''


def cmd_ghraw(args) -> int:
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    child = out / "ghraw_child.py"
    child.write_text(GHRAW_CHILD)
    argv = [args.uv, "run", "--no-project", "--isolated", "--python", "3.11", "--exclude-newer", CUTOFF]
    for req in PARSER_REQUIREMENTS:
        argv += ["--with", req]
    argv += ["python", str(child), str(Path(args.tasks).resolve()), str(out.resolve())]
    if args.ids:
        argv.append(str(Path(args.ids).resolve()))
    log("$ " + " ".join(shlex.quote(a) for a in argv))
    result = subprocess.run(argv, cwd=str(out), env=dict(os.environ, UV_NO_CONFIG="1"))
    return result.returncode


# == the as of T index ==


class AsofIndex:
    """PyPI's simple API filtered to files uploaded at or before the cutoff."""

    def __init__(self, cutoff: str, cache: Path, upstream: str = UPSTREAM, log_stream=None) -> None:
        self.cutoff = parse_time(cutoff)
        self.cutoff_text = cutoff
        self.cache = Path(cache)
        (self.cache / "json").mkdir(parents=True, exist_ok=True)
        (self.cache / "files").mkdir(parents=True, exist_ok=True)
        self.upstream = upstream.rstrip("/")
        self.log_stream = log_stream
        self.lock = threading.Lock()
        self.files: dict[str, dict] = {}
        self.file_locks: dict[str, threading.Lock] = {}
        meta = self.cache / "files.jsonl"
        if meta.exists():
            for line in meta.read_text().splitlines():
                if line.strip():
                    item = json.loads(line)
                    self.files[item["filename"]] = item

    def log(self, **record) -> None:
        if self.log_stream is None:
            return
        line = json.dumps({"t": round(time.time(), 3), **record}, sort_keys=True)
        with self.lock:
            self.log_stream.write(line + "\n")
            self.log_stream.flush()

    def _get(self, url: str, accept: str | None = None, attempts: int = 4) -> bytes:
        headers = {"User-Agent": "d153-verify-mirror-asof/1"}
        if accept:
            headers["Accept"] = accept
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as response:
                    return response.read()
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    raise
                if attempt == attempts - 1:
                    raise
            except (urllib.error.URLError, OSError):
                if attempt == attempts - 1:
                    raise
            time.sleep(1 + 2 * attempt)
        raise RuntimeError("unreachable")

    def project(self, name: str) -> dict | None:
        norm = normalize(name)
        path = self.cache / "json" / f"{norm}.json"
        if path.exists():
            data = json.loads(path.read_text())
        else:
            try:
                raw = self._get(f"{self.upstream}/{norm}/", "application/vnd.pypi.simple.v1+json")
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    return None
                raise
            data = json.loads(raw)
            data["_fetched"] = stamp()
            tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(data))
            os.replace(tmp, path)
        kept = []
        for item in data.get("files", []):
            uploaded = item.get("upload-time")
            if uploaded and parse_time(uploaded) > self.cutoff:
                continue
            sha = (item.get("hashes") or {}).get("sha256")
            if not sha:
                continue
            filename = item["filename"]
            version = version_of(filename)
            kept.append({
                "filename": filename, "project": data.get("name") or norm, "version": version,
                "url": item["url"], "sha256": sha, "size": item.get("size"),
                "requires_python": item.get("requires-python") or None,
                "yanked": item.get("yanked") or False, "upload_time": uploaded,
            })
        with self.lock:
            for entry in kept:
                self.files.setdefault(entry["filename"], entry)
        return {"name": data.get("name") or norm, "files": kept}

    def page(self, name: str) -> bytes | None:
        project = self.project(name)
        if project is None:
            return None
        lines = ["<!DOCTYPE html>", "<html>",
                 f'<head><meta name="pypi:repository-version" content="1.0"><title>Links for {html.escape(normalize(name))}</title></head>',
                 "<body>", f"<h1>Links for {html.escape(normalize(name))}</h1>"]
        for item in project["files"]:
            attrs = f'href="../../files/{quote(item["filename"])}#sha256={item["sha256"]}"'
            if item["requires_python"]:
                attrs += f' data-requires-python="{html.escape(item["requires_python"], quote=True)}"'
            if item["yanked"]:
                reason = item["yanked"] if isinstance(item["yanked"], str) else ""
                attrs += f' data-yanked="{html.escape(reason, quote=True)}"'
            lines.append(f"<a {attrs}>{html.escape(item['filename'])}</a><br/>")
        lines += ["</body>", "</html>", ""]
        return "\n".join(lines).encode()

    def file(self, filename: str) -> Path | None:
        entry = self.files.get(filename)
        if entry is None:
            return None
        target = self.cache / "files" / entry["sha256"][:2] / filename
        with self.lock:
            guard = self.file_locks.setdefault(filename, threading.Lock())
        with guard:
            if target.exists() and target.stat().st_size == entry.get("size", target.stat().st_size):
                return target
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + f".{os.getpid()}.part")
            digest = hashlib.sha256()
            with urllib.request.urlopen(urllib.request.Request(entry["url"], headers={
                    "User-Agent": "d153-verify-mirror-asof/1"}), timeout=300) as response, open(tmp, "wb") as out:
                for chunk in iter(lambda: response.read(1 << 20), b""):
                    digest.update(chunk)
                    out.write(chunk)
            if digest.hexdigest() != entry["sha256"]:
                tmp.unlink()
                raise RuntimeError(f"{filename}: sha256 mismatch from {entry['url']}")
            os.replace(tmp, target)
            with self.lock:
                with open(self.cache / "files.jsonl", "a") as meta:
                    meta.write(json.dumps(entry, sort_keys=True) + "\n")
            return target


def version_of(filename: str) -> str | None:
    if filename.endswith(".whl"):
        parts = filename[:-4].split("-")
        return parts[1] if len(parts) >= 5 else None
    for ext in (".tar.gz", ".tar.bz2", ".tgz", ".zip", ".tar.xz", ".tar"):
        if filename.endswith(ext):
            return filename[: -len(ext)].rsplit("-", 1)[-1]
    return None


class AsofHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "d153-asof/1"

    def log_message(self, fmt, *args):
        return None

    def _split(self):
        path = unquote(urlsplit(self.path).path)
        parts = [p for p in path.split("/") if p]
        tag = "-"
        if len(parts) >= 2 and parts[0] == "t":
            tag, parts = parts[1], parts[2:]
        return tag, parts

    def _reply(self, status, body: bytes, ctype="text/plain; charset=utf-8", head=False):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _serve(self, head: bool):
        if self.path.startswith("http://"):
            return self._forward()
        index: AsofIndex = self.server.index
        tag, parts = self._split()
        try:
            if parts[:1] == ["simple"] and len(parts) == 1:
                self._reply(200, b"<!DOCTYPE html><html><body></body></html>\n", "text/html; charset=utf-8", head)
                index.log(tag=tag, kind="root", status=200)
            elif parts[:1] == ["simple"] and len(parts) >= 2:
                body = index.page(parts[1])
                if body is None:
                    self._reply(404, b"not found\n", head=head)
                    index.log(tag=tag, kind="page", project=normalize(parts[1]), status=404)
                else:
                    self._reply(200, body, "text/html; charset=utf-8", head)
                    index.log(tag=tag, kind="page", project=normalize(parts[1]), status=200)
            elif parts[:1] == ["files"] and len(parts) == 2:
                path = index.file(parts[1])
                if path is None:
                    self._reply(404, b"not found\n", head=head)
                    index.log(tag=tag, kind="file", filename=parts[1], status=404, method=self.command)
                    return
                size = path.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                if not head:
                    with open(path, "rb") as stream:
                        shutil.copyfileobj(stream, self.wfile, 1 << 20)
                entry = index.files[parts[1]]
                index.log(tag=tag, kind="file", filename=parts[1], status=200, method=self.command,
                          sha256=entry["sha256"], bytes=size)
            else:
                self._reply(404, b"not found\n", head=head)
                index.log(tag=tag, kind="other", path=self.path, status=404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as error:  # noqa: BLE001
            index.log(tag=tag, kind="error", path=self.path, error=f"{type(error).__name__}: {error}")
            try:
                self._reply(502, f"upstream error: {error}\n".encode(), head=head)
            except OSError:
                pass

    def do_GET(self):  # noqa: N802
        self._serve(False)

    def do_HEAD(self):  # noqa: N802
        self._serve(True)

    def do_CONNECT(self):  # noqa: N802
        """Census proxy: tunnel to the target and log host and bytes."""
        index: AsofIndex = self.server.index
        if not self.server.census:
            self._reply(403, b"no tunnels\n")
            index.log(kind="tunnel", target=self.path, status=403)
            self.close_connection = True
            return
        host, _, port = self.path.rpartition(":")
        try:
            upstream = socket.create_connection((host.strip("[]"), int(port or 443)), timeout=60)
        except OSError as error:
            self._reply(502, f"connect failed: {error}\n".encode())
            index.log(kind="tunnel", target=self.path, status=502, error=str(error))
            self.close_connection = True
            return
        self.send_response(200, "Connection Established")
        self.end_headers()
        self.wfile.flush()
        started = time.time()
        sent = received = 0
        client = self.connection
        try:
            sockets = [client, upstream]
            while True:
                ready, _, _ = select.select(sockets, [], [], 120)
                if not ready:
                    break
                done = False
                for sock in ready:
                    data = sock.recv(1 << 16)
                    if not data:
                        done = True
                        break
                    if sock is client:
                        upstream.sendall(data)
                        sent += len(data)
                    else:
                        client.sendall(data)
                        received += len(data)
                if done:
                    break
        except OSError:
            pass
        finally:
            upstream.close()
            index.log(kind="tunnel", target=self.path, status=200, sent=sent, received=received,
                      seconds=round(time.time() - started, 2))
            self.close_connection = True

    def _forward(self):
        """Census proxy for plain http requests (absolute URI)."""
        index: AsofIndex = self.server.index
        target = urlsplit(self.path)
        if not self.server.census:
            self._reply(403, b"no forwarding\n")
            index.log(kind="forward", target=self.path, status=403)
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in ("proxy-connection", "connection", "host")}
        try:
            request = urllib.request.Request(self.path, data=body, headers=headers, method=self.command)
            with urllib.request.urlopen(request, timeout=120) as response:
                data, status, ctype = response.read(), response.status, response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as error:
            data, status, ctype = error.read(), error.code, error.headers.get("Content-Type", "")
        except OSError as error:
            data, status, ctype = f"forward failed: {error}\n".encode(), 502, "text/plain"
        self._reply(status, data, ctype or "application/octet-stream")
        index.log(kind="forward", target=f"{target.hostname}:{target.port or 80}", status=status, received=len(data))


class AsofServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, index: AsofIndex, census: bool) -> None:
        self.index, self.census = index, census
        super().__init__(address, AsofHandler)

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), self.server_address[1]


def start_asof(cutoff: str, cache: Path, log_path: Path | None, port: int = 0, census: bool = False,
               upstream: str = UPSTREAM) -> tuple[AsofServer, threading.Thread]:
    stream = open(log_path, "a") if log_path else None
    index = AsofIndex(cutoff, cache, upstream, stream)
    server = AsofServer(("127.0.0.1", port), index, census)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
    thread.start()
    return server, thread


def cmd_asof_serve(args) -> int:
    stream = open(args.log, "a") if args.log else sys.stderr
    index = AsofIndex(args.cutoff, Path(args.cache), args.upstream, stream)
    server = AsofServer(("127.0.0.1", args.port), index, args.census)
    index.log(kind="start", port=server.server_address[1], cutoff=args.cutoff, census=args.census)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    return 0


# == replica: the real pip of each env class on the testbed tree ==


def read_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


_FETCH_LOCKS: dict[str, threading.Lock] = {}
_FETCH_GUARD = threading.Lock()


def fetch_url(url: str, dest: Path, attempts: int = 4) -> Path:
    with _FETCH_GUARD:
        guard = _FETCH_LOCKS.setdefault(str(dest), threading.Lock())
    with guard:
        if dest.exists():
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + f".{os.getpid()}.{threading.get_ident()}.part")
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "d153-mirror"}),
                                            timeout=300) as response, open(tmp, "wb") as out:
                    shutil.copyfileobj(response, out, 1 << 20)
                os.replace(tmp, dest)
                return dest
            except urllib.error.HTTPError as error:
                if error.code == 404 or attempt == attempts - 1:
                    raise
            except (urllib.error.URLError, OSError):
                if attempt == attempts - 1:
                    raise
            time.sleep(2 + 3 * attempt)
        raise RuntimeError("unreachable")


def needs_replica(entry: dict, has_pyproject: bool, has_setup_requires: bool) -> str | None:
    """Why an instance needs a replica run, or None."""
    if not entry.get("install"):
        return None
    if entry.get("gold_build_files"):
        return "gold-build-files"
    if has_pyproject:
        return "pyproject"
    if has_setup_requires:
        return "setup-requires"
    return None


def pip_major_minor(version: str) -> tuple[int, int]:
    parts = (version.split(".") + ["0"])[:2]
    return int(parts[0]), int(parts[1])


class Replica:
    def __init__(self, args, plan: dict) -> None:
        self.args = args
        self.plan = plan
        self.work = Path(args.work).resolve()
        for sub in ("src", "trees", "envs", "python", "runs", "home"):
            (self.work / sub).mkdir(parents=True, exist_ok=True)
        self.uv = args.uv
        self.sif = args.sif
        # The container sees only the work directory: keep uv 0.7.13 there.
        self.uv_task = None
        if getattr(args, "uv_task", None):
            target = self.work / "bin" / "uv-task"
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists() or sha256_file(target) != sha256_file(args.uv_task):
                shutil.copy2(args.uv_task, target)
            self.uv_task = str(target)
        self.tasks = read_tasks(args.tasks)
        self.lock = threading.Lock()
        self.env_locks: dict[str, threading.Lock] = {}

    # Sources.
    def tree(self, iid: str, variant: str) -> Path:
        entry = self.plan[iid]
        repo, sha = entry["repo"], entry["base_commit"]
        tarball = fetch_url(f"https://codeload.github.com/{repo}/tar.gz/{sha}",
                            self.work / "src" / repo.replace("/", "__") / f"{sha}.tar.gz")
        tree = self.work / "trees" / f"{iid}.{variant}"
        if tree.exists():
            shutil.rmtree(tree)
        tree.mkdir(parents=True)
        with tarfile.open(tarball) as archive:
            members = []
            for member in archive.getmembers():
                rest = member.name.partition("/")[2]
                if not rest or member.name.startswith("/") or ".." in rest.split("/"):
                    continue
                member.name = rest
                if member.islnk():
                    member.linkname = member.linkname.partition("/")[2]
                members.append(member)
            if hasattr(tarfile, "tar_filter"):
                archive.extractall(tree, members=members, filter="tar")
            else:
                archive.extractall(tree, members=members)
        for line in entry["testbed_mods"]:
            done = subprocess.run(["bash", "-c", line], cwd=tree, capture_output=True, text=True)
            if done.returncode != 0 and not line.startswith("grep -q"):
                raise RuntimeError(f"{iid}: testbed edit failed: {line}: {done.stderr[-300:]}")
        env = dict(os.environ, GIT_AUTHOR_NAME="SWE-bench", GIT_AUTHOR_EMAIL="setup@swebench.com",
                   GIT_COMMITTER_NAME="SWE-bench", GIT_COMMITTER_EMAIL="setup@swebench.com")
        for argv in (["git", "init", "-q"], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "SWE-bench"]):
            subprocess.run(argv, cwd=tree, check=True, capture_output=True, env=env)
        if variant == "gold":
            patch = self.tasks[iid]["config"]["patch"]
            done = subprocess.run(["git", "apply", "-"], cwd=tree, input=patch.encode(), capture_output=True)
            if done.returncode != 0:
                raise RuntimeError(f"{iid}: gold patch does not apply: {done.stderr[-300:]!r}")
        return tree

    # Env classes.
    def env(self, facts: dict) -> Path:
        key = f"py{facts['python']}-pip{facts['pip']}-st{facts['setuptools']}-wh{facts['wheel']}"
        with self.lock:
            guard = self.env_locks.setdefault(key, threading.Lock())
        with guard:
            path = self.work / "envs" / key
            if (path / ".ready").exists():
                return path
            uv_env = dict(os.environ, UV_PYTHON_INSTALL_DIR=str(self.work / "python"), UV_NO_CONFIG="1",
                          UV_CACHE_DIR=str(self.work / "uvcache"))
            python = facts["python"]
            if path.exists():
                shutil.rmtree(path)
            got = subprocess.run([self.uv, "python", "install", python], env=uv_env, capture_output=True, text=True)
            if got.returncode != 0:
                # The standalone builds do not have every patch release; the
                # minor version decides pip's behaviour (tags, markers).
                python = ".".join(python.split(".")[:2])
                got = subprocess.run([self.uv, "python", "install", python], env=uv_env, capture_output=True, text=True)
            if got.returncode == 0:
                subprocess.run([self.uv, "venv", "--seed", "--python", python, str(path)], check=True,
                               env=dict(uv_env, UV_PYTHON_DOWNLOADS="never"), capture_output=True)
            else:
                # No standalone build of this minor (3.7 and older): the
                # defaults channel's CPython through the image's conda.
                python = facts["python"]
                self.conda_env(path, [f"python={python}"])
            (path / "d153-python.txt").write_text(python + "\n")
            pins = [f"pip=={facts['pip']}"]
            pins += [f"setuptools=={facts['setuptools']}"] if facts.get("setuptools") else []
            pins += [f"wheel=={facts['wheel']}"] if facts.get("wheel") else []
            subprocess.run([str(path / "bin" / "python"), "-m", "pip", "install", "--disable-pip-version-check",
                            "--no-cache-dir", *pins], check=True, capture_output=True)
            (path / ".ready").write_text(stamp() + "\n")
            return path

    def conda_env(self, path: Path, specs: list[str]) -> None:
        """A conda environment from the defaults channel, made with the
        image's own conda inside the SIF."""
        done = self.container(["/opt/miniconda3/bin/conda", "create", "-y", "-q", "-p", str(path),
                               "--override-channels", "-c", "defaults", *specs], self.work,
                              {"CONDA_PKGS_DIRS": str(self.work / "conda-pkgs"),
                               "PATH": "/opt/miniconda3/bin:/usr/bin:/bin"}, timeout=1800)
        if done.returncode != 0:
            raise RuntimeError(f"conda create {specs} failed: {done.stderr[-800:]}")

    def container(self, argv: list[str], cwd: Path, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess:
        home = Path(tempfile.mkdtemp(prefix="h", dir=self.work / "home"))
        base = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                "TMPDIR": str(home)}
        inner = ["/usr/bin/env", "-i", *[f"{k}={v}" for k, v in {**base, **env}.items()], *argv]
        if self.sif:
            full = ["apptainer", "exec", "--containall", "--cleanenv", "--no-home",
                    "--bind", f"{self.work}:{self.work}", "--pwd", str(cwd), self.sif, *inner]
        else:
            full = inner
        try:
            return subprocess.run(full, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def run_pip(self, iid: str, variant: str, mode: str) -> dict:
        entry = self.plan[iid]
        facts = entry["env"]
        if pip_major_minor(facts["pip"]) < (22, 2):
            return {"iid": iid, "variant": variant, "skipped": f"pip {facts['pip']} has no --dry-run"}
        tree = self.tree(iid, variant)
        env_path = self.env(facts)
        tag = f"{iid}.{variant}.{mode}"
        index = f"{self.args.asof_url}/t/{tag}/simple"
        install = shlex.split(entry["install"])
        if install[:4] != ["python", "-m", "pip", "install"]:
            return {"iid": iid, "variant": variant, "skipped": f"not a pip install: {entry['install']}"}
        report = self.work / "runs" / f"{tag}.report.json"
        argv = [str(env_path / "bin" / "python"), "-m", "pip", "install", "--dry-run", "--report", str(report),
                "--no-cache-dir"]
        argv += ["--no-deps"] if mode == "nodeps" else []
        argv += install[4:]
        env = {"PIP_INDEX_URL": index, "PIP_NO_CACHE_DIR": "1", "SETUPTOOLS_SCM_PRETEND_VERSION": "0.0.0.dev0"}
        started = time.time()
        done = self.container(argv, tree, env, timeout=self.args.timeout)
        record = {"iid": iid, "variant": variant, "mode": mode, "tag": tag, "rc": done.returncode,
                  "seconds": round(time.time() - started, 1), "argv": argv[3:],
                  "stdout_tail": done.stdout[-3000:], "stderr_tail": done.stderr[-3000:]}
        if report.exists():
            data = json.loads(report.read_text())
            record["report"] = [{"name": item["metadata"]["name"], "version": item["metadata"]["version"],
                                 "url": (item.get("download_info") or {}).get("url"),
                                 "requires_dist": item["metadata"].get("requires_dist", [])}
                                for item in data.get("install", [])]
        shutil.rmtree(tree, ignore_errors=True)
        return record

    def run_gold_requires(self, iid: str, base: dict, gold: dict) -> dict | None:
        """pip resolves the requirements the gold patch adds (pylint 4661
        adds ``appdirs``), ignoring what is installed, for the env's Python."""
        def requires(record):
            items = [r for r in record.get("report", []) if r.get("url", "") and r["url"].startswith("file:")]
            return set(items[0]["requires_dist"]) if items else set()
        added = sorted(requires(gold) - requires(base))
        if not added:
            return None
        entry = self.plan[iid]
        installed = set(entry["env_packages"])
        needed = [r for r in added if normalize(re.split(r"[ ;<>=!~\[(]", r, 1)[0]) not in installed]
        if not needed:
            return {"added": added, "needed": []}
        env_path = self.env(entry["env"])
        tag = f"{iid}.gold.requires"
        report = self.work / "runs" / f"{tag}.report.json"
        argv = [str(env_path / "bin" / "python"), "-m", "pip", "install", "--dry-run", "--report", str(report),
                "--no-cache-dir", "--ignore-installed", *needed]
        done = self.container(argv, self.work, {"PIP_INDEX_URL": f"{self.args.asof_url}/t/{tag}/simple"},
                              timeout=self.args.timeout)
        data = json.loads(report.read_text()) if report.exists() else {"install": []}
        return {"added": added, "needed": needed, "rc": done.returncode, "tag": tag,
                "stderr_tail": done.stderr[-2000:],
                "files": sorted(urlsplit(i["download_info"]["url"]).path.rsplit("/", 1)[-1]
                                for i in data.get("install", []) if i.get("download_info"))}

    def standalone_python(self, version: str) -> str:
        """A python-build-standalone interpreter of ``version`` (by uv)."""
        uv_env = dict(os.environ, UV_PYTHON_INSTALL_DIR=str(self.work / "python"), UV_NO_CONFIG="1",
                      UV_CACHE_DIR=str(self.work / "uvcache"))
        subprocess.run([self.uv, "python", "install", version], check=True, env=uv_env, capture_output=True)
        found = subprocess.run([self.uv, "python", "find", "--no-project", version], check=True, env=uv_env,
                               capture_output=True, text=True)
        return found.stdout.strip()

    def run_parser(self, label: str, python: str | None) -> dict:
        """uv 0.7.13 resolves and installs the parser header (as ``uv run
        parser.py`` in test.sh) against the as of T index."""
        root = self.work / "runs" / f"parser-{label}"
        if root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True)
        (root / "parser.py").write_text(PARSER_HEADER + "\nimport swebench, datasets, fastcore\nprint('parser closure ok')\n")
        env = {"UV_DEFAULT_INDEX": f"{self.args.asof_url}/t/parser-{label}/simple",
               "UV_CACHE_DIR": str(root / "cache"), "UV_PYTHON_DOWNLOADS": "never", "UV_NO_CONFIG": "1",
               "PATH": "/root/.local/bin:/opt/miniconda3/bin:/usr/local/bin:/usr/bin:/bin"}
        if python:
            env["UV_PYTHON"] = python
        started = time.time()
        done = self.container([self.uv_task, "run", "parser.py"], root, env, timeout=self.args.timeout)
        return {"label": label, "python": python or "discovered", "rc": done.returncode,
                "seconds": round(time.time() - started, 1), "tag": f"parser-{label}",
                "stdout_tail": done.stdout[-1500:], "stderr_tail": done.stderr[-3000:]}


def cmd_replica(args) -> int:
    plan = json.loads(Path(args.plan).read_text())["instances"]
    srcfiles = json.loads(Path(args.build_census).read_text()) if args.build_census else {}
    work = Path(args.work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    server = None
    if not args.asof_url:
        server, _ = start_asof(CUTOFF, Path(args.asof_cache), work / "asof.log")
        args.asof_url = f"http://127.0.0.1:{server.server_address[1]}"
        log(f"as of T index on {args.asof_url}")
    replica = Replica(args, plan)
    only = set(json.loads(Path(args.only).read_text())) if args.only else None
    jobs = []
    for iid, entry in sorted(plan.items()):
        if only is not None and iid not in only:
            continue
        if not entry.get("install"):
            continue
        census = srcfiles.get(iid, {})
        why = "all" if args.all else needs_replica(entry, census.get("pyproject", False), census.get("setup_requires", False))
        if why is None:
            continue
        jobs.append((iid, "base", "nodeps"))
        if entry.get("gold_build_files"):
            jobs.append((iid, "gold", "nodeps"))
    log(f"replica: {len(jobs)} pip runs")
    results: dict[str, dict] = {}
    out_path = work / "replica.json"
    if out_path.exists() and args.resume:
        results = json.loads(out_path.read_text()).get("runs", {})
    lock = threading.Lock()

    def one(job):
        iid, variant, mode = job
        key = f"{iid}.{variant}.{mode}"
        if key in results and results[key].get("rc") == 0:
            return
        try:
            record = replica.run_pip(iid, variant, mode)
        except Exception as error:  # noqa: BLE001
            record = {"iid": iid, "variant": variant, "mode": mode, "error": f"{type(error).__name__}: {error}"}
        with lock:
            results[key] = record
            write_json(out_path, {"runs": results})
        log(f"{key}: rc {record.get('rc')} {record.get('error') or record.get('skipped') or ''}")

    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        list(pool.map(one, jobs))
    gold = {}
    for iid, entry in sorted(plan.items()):
        base, golden = results.get(f"{iid}.base.nodeps"), results.get(f"{iid}.gold.nodeps")
        if base and golden:
            gold[iid] = replica.run_gold_requires(iid, base, golden)
    parsers = []
    if not args.skip_parser:
        parsers.append(replica.run_parser("conda-base", None))
        for version in args.parser_python or []:
            parsers.append(replica.run_parser(f"py{version}", replica.standalone_python(version)))
    write_json(out_path, {"runs": results, "gold_requires": gold, "parser": parsers,
                          "asof_url": args.asof_url, "finished": stamp()})
    if server is not None:
        server.shutdown()
    bad = [k for k, v in results.items() if v.get("rc") not in (0, None) or v.get("error")]
    bad += [p["label"] for p in parsers if p["rc"] != 0]
    log(f"replica done: {len(results)} runs, failures {bad[:10]}")
    return 1 if bad else 0


def cmd_build_census(args) -> int:
    """pyproject and setup_requires presence at each testbed tree (the
    GitHub tree at the base commit plus the testbed edits), from GitHub raw."""
    plan = json.loads(Path(args.plan).read_text())["instances"]
    cache = Path(args.cache)
    out: dict[str, dict] = {}

    def one(iid):
        entry = plan[iid]
        files = {}
        for name in ("pyproject.toml", "setup.cfg", "setup.py"):
            dest = cache / iid / name
            miss = dest.with_name(name + ".404")
            if not dest.exists() and not miss.exists():
                url = f"https://raw.githubusercontent.com/{entry['repo']}/{entry['base_commit']}/{name}"
                try:
                    fetch_url(url, dest)
                except urllib.error.HTTPError as error:
                    if error.code != 404:
                        raise
                    miss.parent.mkdir(parents=True, exist_ok=True)
                    miss.write_text("")
            files[name] = dest.read_text(errors="replace") if dest.exists() else None
        return iid, {"pyproject": files["pyproject.toml"] is not None,
                     "setup_requires": any("setup_requires" in (files[n] or "") for n in ("setup.cfg", "setup.py"))}

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for iid, facts in pool.map(one, sorted(plan)):
            out[iid] = facts
    write_json(args.out, out)
    log(f"build census: pyproject {sum(v['pyproject'] for v in out.values())}, "
        f"setup_requires {sum(v['setup_requires'] for v in out.values())}")
    return 0


# == assemble the lock ==


def files_by_tag(rows: list[dict]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for row in rows:
        if row.get("kind") == "file" and row.get("status") == 200 and row.get("method", "GET") == "GET":
            out.setdefault(row.get("tag", "-"), set()).add(row["filename"])
    return out


DISCLOSURES = [
    "SWE-bench Verified verify sandboxes get PIP_INDEX_URL and UV_DEFAULT_INDEX naming a loopback "
    "index (pymirrord) and UV_PYTHON_INSTALL_MIRROR naming its python path; pip therefore prints its "
    "'Looking in indexes' line with that address, and pip's own version check reads a pip page that "
    "lists the pip releases up to T (no pip file is served).",
    "The files served are the ones the verifier resolved against PyPI as of the cutoff T "
    "(2026-07-22T13:16:11Z, delta D2), and each project page lists only those files; a requirement that "
    "a candidate's patch adds or changes may not be in the mirror, so its install fails offline where "
    "the reference would have downloaded it.",
    "For the 298 instances whose parser (swebench 4.0.3 make_test_spec) downloads requirements.txt or "
    "environment.yml from raw.githubusercontent.com, an offline verify process also gets HTTPS_PROXY and "
    "https_proxy naming the loopback server, NO_PROXY and no_proxy for loopback, and REQUESTS_CA_BUNDLE "
    "naming a throwaway certificate authority made per Judge process; the server answers only that host "
    "and replays the recorded responses (commit addressed files, status and content type) byte for byte. "
    "A public verify sandbox gets none of these and fetches from the host itself, as the reference does. "
    "Agent sandboxes never get any of these variables.",
]


def build_note(mode: str, statuses: dict, failures: list) -> str | None:
    if mode == "none":
        return "test.sh installs nothing"
    if any(str(v).startswith("skipped") for v in statuses.values()):
        return ("no pyproject.toml and a pip without --dry-run: pip runs setup.py develop or install in the "
                "image's own environment without build isolation; evidence is the E2B census")
    if failures:
        return ("legacy setup.py needs the image's own environment to run; files fetched before it stopped "
                "are kept (a superset); evidence is the E2B census")
    if mode == "legacy":
        return "no pyproject.toml: pip runs setup.py develop or install without build isolation"
    return None


def cmd_assemble(args) -> int:
    plan_doc = json.loads(Path(args.plan).read_text())
    plan = plan_doc["instances"]
    ghraw_doc = json.loads((Path(args.ghraw) / "ghraw.json").read_text())
    replica = json.loads(Path(args.replica).read_text())
    census = json.loads(Path(args.build_census).read_text())
    rows = []
    for path in args.asof_log:
        rows += read_log(Path(path))
    tagged = files_by_tag(rows)
    meta: dict[str, dict] = {}
    for path in args.asof_cache:
        index = AsofIndex(CUTOFF, Path(path))
        meta.update(index.files)

    def entry_for(name: str) -> dict:
        item = meta.get(name)
        if item is None:
            raise SystemExit(f"no index metadata for {name}")
        return {k: item[k] for k in ("project", "version", "url", "sha256", "size", "requires_python",
                                     "yanked", "upload_time")}

    parser_files: set[str] | None = None
    parser_runs = []
    for run in replica.get("parser", []):
        got = tagged.get(run["tag"], set())
        parser_runs.append({"label": run["label"], "rc": run["rc"], "files": len(got)})
        if run["rc"] != 0 or not got:
            raise SystemExit(f"parser replica {run['label']} failed or fetched nothing")
        if parser_files is None:
            parser_files = got
        elif got != parser_files:
            raise SystemExit(f"parser closure differs for {run['label']}: {sorted(got ^ parser_files)[:6]}")
    if not parser_files:
        raise SystemExit("no parser closure recorded")

    files: dict[str, dict] = {}
    ghraw: dict[str, dict] = {}
    instances: dict[str, dict] = {}
    for iid, entry in sorted(plan.items()):
        facts = census.get(iid, {})
        runs = {k: v for k, v in replica["runs"].items() if v.get("iid") == iid}
        if not entry.get("install"):
            runs = {}  # nothing to install: no replica (an early run without this guard is ignored)
        build: set[str] = set()
        statuses = {}
        legacy_failures = []
        for key, run in sorted(runs.items()):
            short = key.split(".", 1)[1]
            if run.get("skipped"):
                statuses[short] = "skipped: " + run["skipped"]
                continue
            statuses[short] = run.get("rc") if not run.get("error") else "error"
            if run.get("rc") != 0 or run.get("error"):
                if facts.get("pyproject") or not entry.get("install"):
                    raise SystemExit(f"{key}: replica failed: {run.get('error') or run.get('stderr_tail', '')[-400:]}")
                # A legacy setup.py can need the image's own packages (numpy,
                # an astropy_helpers checkout) to run at all; what it fetched
                # before failing is kept as a superset, and the E2B census
                # of the online verify is the evidence for these instances.
                legacy_failures.append(short)
            build |= tagged.get(run["tag"], set()) if "tag" in run else set()
        gold_req = (replica.get("gold_requires") or {}).get(iid) or {}
        gold_files = set(gold_req.get("files") or [])
        if not entry.get("install"):
            mode = "none"
        elif facts.get("pyproject"):
            mode = "isolated"
        else:
            mode = "legacy"
        fetched = ghraw_doc["instances"].get(iid)
        if fetched is None or fetched.get("error"):
            raise SystemExit(f"{iid}: GitHub raw recording missing or failed")
        urls = []
        for item in fetched["fetches"]:
            urls.append(item["url"])
            ghraw[item["url"]] = {"status": item["status"], "content_type": item["content_type"],
                                  "sha256": item["sha256"], "size": item["size"]}
        own = sorted(build | gold_files)
        for name in sorted(build | gold_files | parser_files):
            files[name] = entry_for(name)
        instances[iid] = {
            "repo": entry["repo"], "version": entry["version"], "split": entry["split"],
            "install": entry["install"], "env": entry["env"],
            "build": {"mode": mode, "pyproject": facts.get("pyproject", False),
                      "setup_requires": facts.get("setup_requires", False),
                      "replica": statuses, "replica_failed": legacy_failures, "files": sorted(build),
                      "note": build_note(mode, statuses, legacy_failures)},
            "gold_requires": {"added": gold_req.get("added", []), "needed": gold_req.get("needed", []),
                              "files": sorted(gold_files)} if gold_req else None,
            "parser": True,
            "ghraw": urls,
            "python": [],
            "files": own,
        }
    # Pages that pip or uv read without downloading any file of the project
    # (pip's own version check reads "pip"; uv's parser resolution reads a
    # page it then does not use): served as pages only, so that the resolver
    # input offline is the input it had online at T.
    have = {normalize(item["project"]) for item in files.values()}
    asked = {normalize(r["project"]) for r in rows if r.get("kind") == "page" and r.get("status") == 200}
    index_only: dict[str, dict] = {}
    for project in sorted(asked - have):
        listing = None
        for path in args.asof_cache:
            cached = Path(path) / "json" / f"{project}.json"
            if cached.exists():
                listing = AsofIndex(CUTOFF, Path(path)).project(project)
                break
        if listing is None:
            raise SystemExit(f"no cached page for {project}")
        tags = sorted({r["tag"] for r in rows if r.get("kind") == "page" and normalize(r.get("project", "")) == project})
        index_only[project] = {
            "requested_by": "parser" if all(t.startswith("parser") for t in tags) else "pip",
            "files": [{k: item[k] for k in ("filename", "sha256", "requires_python", "yanked")}
                      for item in listing["files"]],
        }
    hosts: dict[str, dict] = {}
    for url in ghraw:
        host = urlsplit(url).hostname
        hosts.setdefault(host, {"instances": 0, "purpose": "swebench 4.0.3 make_test_spec in the verifier's "
                                "parser downloads requirements.txt or environment.yml",
                                "served_by": "pymirrord TLS replay of the recorded responses"})
    for iid, item in instances.items():
        for host in {urlsplit(u).hostname for u in item["ghraw"]}:
            hosts[host]["instances"] += 1
    census_rows = []
    for path in args.census or []:
        census_rows.append(json.loads(Path(path).read_text()))
    lock = {
        "format": LOCK_FORMAT, "kind": LOCK_KIND, "cutoff": CUTOFF, "index_upstream": UPSTREAM,
        "generator": "setup/build_mirror_lock.py",
        "parser": {"requirements": PARSER_REQUIREMENTS, "requires_python": ">=3.11", "uv": UV_TASK_VERSION,
                   "runs": parser_runs, "files": sorted(parser_files)},
        "files": dict(sorted(files.items())),
        "index_only": index_only,
        "ghraw": dict(sorted(ghraw.items())),
        "python_downloads": {},
        "instances": instances,
        "non_index_hosts": hosts,
        "census": census_rows,
        "disclosures": DISCLOSURES,
        "provenance": {
            "plan_sha256": sha256_file(args.plan), "tasks_sha256": plan_doc["tasks_sha256"],
            "ghraw_swebench": ghraw_doc.get("swebench"), "ghraw_requests": ghraw_doc.get("requests"),
            "replica_finished": replica.get("finished"),
            "counts": {
                "instances": len(instances),
                "ghraw_instances": sum(1 for v in instances.values() if v["ghraw"]),
                "ghraw_urls": len(ghraw),
                "isolated": sum(1 for v in instances.values() if v["build"]["mode"] == "isolated"),
                "legacy": sum(1 for v in instances.values() if v["build"]["mode"] == "legacy"),
                "none": sum(1 for v in instances.values() if v["build"]["mode"] == "none"),
                "files": len(files), "bytes": sum(v["size"] for v in files.values()),
                "parser_files": len(parser_files),
                "parser_bytes": sum(files[n]["size"] for n in parser_files),
            },
        },
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(lock, indent=1, sort_keys=True) + "\n")
    log(f"lock: {json.dumps(lock['provenance']['counts'])}")
    return 0


# == fetch and check ==


def ghraw_relpath(url: str) -> str:
    """Below ``ghraw/``: host and the path with dot segments removed (the
    path urllib3 actually requests; see pymirror.remove_dot_segments)."""
    parts = urlsplit(url)
    segments: list[str] = []
    for segment in parts.path.split("/"):
        if segment == "..":
            if len(segments) > 1:
                segments.pop()
        elif segment != ".":
            segments.append(segment)
    return f"{parts.hostname}{'/'.join(segments)}"


def cmd_fetch(args) -> int:
    lock = json.loads(Path(args.lock).read_text())
    out = Path(args.out)
    (out / "files").mkdir(parents=True, exist_ok=True)
    caches = [Path(c) for c in args.asof_cache or []]
    ghraw_dirs = [Path(d) for d in args.ghraw or []]
    problems = []

    def download(url: str, tmp: Path) -> int:
        """The response status; the body (also of an error status) in ``tmp``."""
        request = urllib.request.Request(url, headers={"User-Agent": "d153-mirror"})
        try:
            with urllib.request.urlopen(request, timeout=300) as response, open(tmp, "wb") as stream:
                shutil.copyfileobj(response, stream, 1 << 20)
                return response.status
        except urllib.error.HTTPError as error:
            # A recorded GitHub raw 404 is a response like any other.
            tmp.write_bytes(error.read())
            return error.code

    def place(dest: Path, sha: str, size: int, sources: list[Path], url: str, status: int = 200) -> None:
        if dest.exists() and dest.stat().st_size == size and sha256_file(dest) == sha:
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        for source in sources:
            if source.exists():
                shutil.copyfile(source, tmp)
                break
        else:
            try:
                got = download(url, tmp)
            except OSError as error:
                problems.append(f"{dest}: {type(error).__name__}: {error}")
                tmp.unlink(missing_ok=True)
                return
            if got != status:
                problems.append(f"{dest}: status {got}, the lock recorded {status}")
                tmp.unlink(missing_ok=True)
                return
        if tmp.stat().st_size != size or sha256_file(tmp) != sha:
            tmp.unlink()
            problems.append(str(dest))
            return
        os.replace(tmp, dest)

    for name, item in lock["files"].items():
        place(out / "files" / name, item["sha256"], item["size"],
              [c / "files" / item["sha256"][:2] / name for c in caches], item["url"])
    for url, item in lock["ghraw"].items():
        rel = ghraw_relpath(url)
        # The path urllib3 requested when it was recorded (dot segments
        # removed; urllib would send them as written).
        place(out / "ghraw" / rel, item["sha256"], item["size"],
              [d / "files" / rel for d in ghraw_dirs], f"https://{rel}", item["status"])
    for rel, item in lock["python_downloads"].items():
        place(out / "python" / rel, item["sha256"], item["size"], [], item["url"])
    shutil.copyfile(args.lock, out / "verify-mirror.lock")
    for line in problems[:20]:
        log(f"problem: {line}")
    log(f"fetch: {len(lock['files'])} files, {len(lock['ghraw'])} GitHub raw responses, problems {len(problems)}")
    return 1 if problems else 0


def check_lock(lock: dict, splits: dict | None = None, tasks: dict | None = None) -> list[str]:
    """Invariants of a lock; returns problems (empty when sound)."""
    problems = []
    if lock.get("format") != LOCK_FORMAT or lock.get("kind") != LOCK_KIND or lock.get("cutoff") != CUTOFF:
        problems.append("format, kind or cutoff")
    cutoff = parse_time(CUTOFF)
    for name, item in lock.get("files", {}).items():
        if not re.match(r"^[0-9a-f]{64}$", item.get("sha256", "")):
            problems.append(f"{name}: sha256")
        if item.get("upload_time") and parse_time(item["upload_time"]) > cutoff:
            problems.append(f"{name}: uploaded after the cutoff")
        if not urlsplit(item.get("url", "")).scheme == "https":
            problems.append(f"{name}: url")
    parser = set(lock.get("parser", {}).get("files", []))
    projects = {normalize(lock["files"][n]["project"]) for n in parser if n in lock["files"]}
    for need in ("swebench", "datasets", "fastcore"):
        if need not in projects:
            problems.append(f"parser closure lacks {need}")
    versions = {normalize(lock["files"][n]["project"]): lock["files"][n]["version"] for n in parser if n in lock["files"]}
    if versions.get("swebench") != "4.0.3" or versions.get("datasets") != "2.16.1":
        problems.append(f"parser pins: {versions.get('swebench')} {versions.get('datasets')}")
    if versions.get("fastcore") and tuple(int(x) for x in versions["fastcore"].split(".")[:2]) >= (1, 11):
        problems.append("fastcore not below 1.11")
    instances = lock.get("instances", {})
    for iid, entry in instances.items():
        missing = [f for f in entry["files"] if f not in lock["files"]]
        missing += [u for u in entry["ghraw"] if u not in lock["ghraw"]]
        if missing:
            problems.append(f"{iid}: unknown entries {missing[:3]}")
        if entry.get("parser") is not True:
            problems.append(f"{iid}: the parser closure is not served")
        if entry["build"]["mode"] == "isolated" and not entry["build"]["files"]:
            problems.append(f"{iid}: isolated build without recorded files")
    if splits is not None:
        full = set(splits["datasets"]["full"]["ids"])
        if set(instances) != full:
            problems.append(f"instances differ from the 500: {len(set(instances) ^ full)}")
    if tasks is not None:
        for iid, task in tasks.items():
            steps = test_sh_steps(task["test_sh"])
            if iid in instances and instances[iid]["install"] != steps["install"]:
                problems.append(f"{iid}: install command differs from test.sh")
    return problems


def cmd_check(args) -> int:
    lock = json.loads(Path(args.lock).read_text())
    splits = json.loads(Path(args.splits).read_text()) if args.splits else None
    tasks = read_tasks(args.tasks) if args.tasks else None
    problems = check_lock(lock, splits, tasks)
    if args.mirror:
        mirror = Path(args.mirror)
        for name, item in lock["files"].items():
            path = mirror / "files" / name
            if not path.exists() or path.stat().st_size != item["size"] or sha256_file(path) != item["sha256"]:
                problems.append(f"mirror file {name}")
        for url, item in lock["ghraw"].items():
            path = mirror / "ghraw" / ghraw_relpath(url)
            if not path.exists() or sha256_file(path) != item["sha256"]:
                problems.append(f"mirror GitHub raw {url}")
    for line in problems[:50]:
        log(f"problem: {line}")
    log(f"check: {len(problems)} problems")
    return 1 if problems else 0


# == the stratified held out sample ==


def stratified_sample(lock: dict, splits: dict, exclude: set[str], n: int = 30, seed: str = "d153-wp5") -> list[str]:
    """``n`` held out ids covering every repo, every env class (Python and
    pip), every build mode, both GitHub raw states, the gold requirement
    case and a legacy setup.py whose replica could not run, then filled in
    proportion to the repos; deterministic for a seed."""
    heldout = [i for i in splits["datasets"]["heldout"]["ids"] if i not in exclude]
    inst = lock["instances"]

    def rank(iid):
        return hashlib.sha256(f"{seed}:{iid}".encode()).hexdigest()

    def features(iid):
        e = inst[iid]
        py = ".".join(e["env"]["python"].split(".")[:2])
        return {f"repo:{e['repo']}", f"env:{py}/{e['env']['pip']}", f"build:{e['build']['mode']}",
                f"ghraw:{bool(e['ghraw'])}", f"repo-build:{e['repo']}/{e['build']['mode']}",
                *(["gold-requires"] if e.get("gold_requires") and e["gold_requires"].get("needed") else []),
                *(["replica-failed"] if e["build"].get("replica_failed") else [])}

    pool = sorted(heldout, key=rank)
    wanted = set().union(*(features(i) for i in pool))
    chosen: list[str] = []
    covered: set[str] = set()
    while wanted - covered and len(chosen) < n:
        best = max(pool, key=lambda i: (len(features(i) & (wanted - covered)), -pool.index(i)))
        if not features(best) & (wanted - covered):
            break
        chosen.append(best)
        covered |= features(best)
        pool.remove(best)
    repos: dict[str, list[str]] = {}
    for iid in pool:
        repos.setdefault(inst[iid]["repo"], []).append(iid)
    total = len(heldout)
    while len(chosen) < n and any(repos.values()):
        counts = {r: sum(1 for c in chosen if inst[c]["repo"] == r) for r in repos}
        repo = max((r for r in repos if repos[r]),
                   key=lambda r: (sum(1 for i in heldout if inst[i]["repo"] == r) / total * n - counts[r], r))
        chosen.append(repos[repo].pop(0))
    return sorted(chosen)


def cmd_sample(args) -> int:
    lock = json.loads(Path(args.lock).read_text())
    splits = json.loads(Path(args.splits).read_text())
    exclude = set()
    for path in args.exclude_from or []:
        data = json.loads(Path(path).read_text())
        exclude |= set(data.get("ids") or data.get("public_verify") or [])
    exclude |= set(args.exclude or [])
    ids = stratified_sample(lock, splits, exclude, args.n, args.seed)
    print(json.dumps(ids, indent=1))
    if args.out:
        write_json(args.out, ids)
    return 0


# == rig acceptance on the cluster plus E2B (M1, DESIGN_v3 12.1 item 4) ==

CENSUS_ROOT = "/opt/d153census"
CENSUS_PORT = 24691
MODES = {
    # mode: (verify network, what the verify process gets)
    "online": ("public", "census"),          # as of T index plus the logging proxy (the gate's condition)
    "offline": ("none", "mirror"),           # the production path
    "public-mirror": ("public", "mirror"),   # the production path of a public verify instance
    "plain-online": ("public", None),        # the reference condition: no variable added at all
}
_LABEL = None  # contextvars.ContextVar, made lazily (asyncio side only)


def _ready_probe(port: int, path: str = "/simple/") -> str:
    return ("import time, urllib.request as u\n"
            "for i in range(300):\n"
            "    try:\n"
            f"        u.urlopen('http://127.0.0.1:{port}{path}', timeout=2).read(); raise SystemExit(0)\n"
            "    except SystemExit: raise\n"
            "    except Exception: time.sleep(0.2)\n"
            "raise SystemExit(1)\n")


def _instance_of(spec) -> str:
    env_dir = (getattr(spec, "environment_dir", None) or "").rstrip("/")
    parts = env_dir.split("/")
    return parts[-2] if parts and parts[-1] == "environment" else parts[-1]


def _rig_classes(RigSandbox, RigSandboxManager, pm):
    import asyncio
    import contextvars

    global _LABEL
    if _LABEL is None:
        _LABEL = contextvars.ContextVar("d153_wp5_label", default="-")

    class Wp5Sandbox(RigSandbox):
        async def _start_mirror(self) -> None:  # the base rig path is replaced
            return None

        async def _capture_login_env(self) -> None:
            await super()._capture_login_env()
            if self.kind != "swe" or self.phase != "verify":
                return
            kind = MODES[self._mgr.wp5_mode][1]
            if kind == "mirror":
                await self._wp5_mirror()
            elif kind == "census":
                await self._wp5_census()
            else:
                self.notes["wp5"] = {"mode": self._mgr.wp5_mode, "instance": _instance_of(self._spec),
                                     "env_keys": []}

        async def _upload_tar(self, data: bytes, dest: str) -> None:
            await self.raw_exec(["/bin/mkdir", "-p", dest], timeout=60)
            staged = await self._mgr.call("upload_stage", data)
            await self._mgr.call("copy_in", self.env_id, "main", dest, staged["stage_id"])

        async def _wp5_mirror(self) -> None:
            iid = _instance_of(self._spec)
            started = time.monotonic()
            mirror = self._mgr.wp5_mirror
            archive = await asyncio.to_thread(mirror.archive_for, iid)
            data = archive.read_bytes()
            await self._upload_tar(data, pm.REMOTE_ROOT)
            await self.put_bytes(pm.REMOTE_DAEMON, pm.daemon_path().read_bytes())
            port = pm.DEFAULT_PORT
            self.background["mirror"] = await self._mgr.call("exec_start", self.env_id, "main", pm.server_argv(port))
            ready = await self.raw_exec([pm.SANDBOX_PYTHON, "-I", "-S", "-c", _ready_probe(port)], timeout=120)
            if ready.return_code != 0:
                raise RuntimeError(f"{iid}: pymirrord did not answer: {ready.stderr[-400:]}")
            self._extra_env = mirror.verify_env(port, iid, network=MODES[self._mgr.wp5_mode][0])
            self.notes["wp5"] = {"mode": self._mgr.wp5_mode, "instance": iid, "archive_bytes": len(data),
                                 "setup_seconds": round(time.monotonic() - started, 1),
                                 "env_keys": sorted(self._extra_env)}

        async def _wp5_census(self) -> None:
            iid = _instance_of(self._spec)
            started = time.monotonic()
            script = f"{CENSUS_ROOT}/build_mirror_lock.py"
            await self.put_bytes(script, Path(__file__).read_bytes())
            argv = [pm.SANDBOX_PYTHON, "-I", "-S", script, "asof-serve", "--cache", f"{CENSUS_ROOT}/cache",
                    "--port", str(CENSUS_PORT), "--census"]
            self.background["mirror"] = await self._mgr.call("exec_start", self.env_id, "main", argv)
            ready = await self.raw_exec([pm.SANDBOX_PYTHON, "-I", "-S", "-c", _ready_probe(CENSUS_PORT)], timeout=120)
            if ready.return_code != 0:
                raise RuntimeError(f"{iid}: census index did not answer: {ready.stderr[-400:]}")
            base = f"http://127.0.0.1:{CENSUS_PORT}"
            index = f"{base}/t/{iid}.{_LABEL.get()}/simple"
            self._extra_env = {
                "PIP_INDEX_URL": index, "UV_DEFAULT_INDEX": index,
                "HTTPS_PROXY": base, "https_proxy": base, "HTTP_PROXY": base, "http_proxy": base,
                "NO_PROXY": pm.LOOPBACK_NO_PROXY, "no_proxy": pm.LOOPBACK_NO_PROXY,
            }
            self.notes["wp5"] = {"mode": self._mgr.wp5_mode, "instance": iid,
                                 "setup_seconds": round(time.monotonic() - started, 1),
                                 "env_keys": sorted(self._extra_env)}

    class Wp5Manager(RigSandboxManager):
        def __init__(self, concurrency, cfg, shape, mode, mirror) -> None:
            super().__init__(concurrency, cfg, shape)
            self.wp5_mode = mode
            self.wp5_mirror = mirror

        def _create(self, spec):
            return Wp5Sandbox(spec, self)

    return Wp5Sandbox, Wp5Manager


def gold_patch(task_dir: Path) -> str:
    """The canonical SWE-bench gold patch (``tests/config.json`` field
    ``patch``). The heredoc in ``solution/solve.sh`` drops a trailing blank
    context line in 76 of the 500 tasks (Harbor's oracle then applies it with
    ``patch --fuzz=5``), which NEL's git apply cascade rejects."""
    return json.loads((Path(task_dir) / "tests" / "config.json").read_text())["patch"]


def summarize_logs(path: Path) -> dict:
    """Census or mirror access log (JSON lines) of one verify."""
    out = {"files": [], "pages": 0, "misses": [], "tunnels": {}, "forwards": {}, "ghraw": []}
    if not path.exists():
        return out
    for line in path.read_text(errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        kind = row.get("kind")
        if kind == "file" and row.get("status") == 200 and row.get("method", "GET") == "GET":
            out["files"].append(row["filename"])
        elif kind == "files" and row.get("status") == 200 and row.get("method") == "GET":
            out["files"].append(row["path"].rsplit("/", 1)[-1])
        elif kind in ("page", "simple"):
            out["pages"] += 1
        elif kind == "tunnel" and row.get("status") == 200 and "target" in row:
            out["tunnels"][row["target"]] = out["tunnels"].get(row["target"], 0) + 1
        elif kind == "forward":
            out["forwards"][row["target"]] = out["forwards"].get(row["target"], 0) + 1
        elif kind == "ghraw":
            out["ghraw"].append({"url": row.get("path"), "status": row.get("status")})
        if row.get("miss"):
            out["misses"].append({k: row.get(k) for k in ("kind", "method", "path", "status")})
    out["files"] = sorted(set(out["files"]))
    return out


def cmd_rig_accept(args) -> int:
    import asyncio

    rig_dir = Path(args.rig_dir).resolve()
    sys.path.insert(0, str(rig_dir))
    sys.path.insert(0, str(Path(args.d153nel).resolve()))
    import pymirror as pm  # noqa: E402
    import nel_run  # noqa: E402
    from rig_nel_sandbox import RigConfig, RigSandbox, RigSandboxManager  # noqa: E402

    Wp5Sandbox, Wp5Manager = _rig_classes(RigSandbox, RigSandboxManager, pm)
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    work = Path(args.work).resolve()
    assets = Path(args.assets).resolve()
    splits = json.loads((assets / "splits.json").read_text())["datasets"]
    images = json.loads((assets / "images.json").read_text())
    ids = json.loads(Path(args.ids).read_text())
    public_ids = set(json.loads((assets / "network-grade.json").read_text())["public_verify"])
    lock = json.loads(Path(args.lock).read_text())
    datasets = work / "harbor_datasets" / splits["full"]["cache_dir"]
    if not (datasets / ids[0]).is_dir():
        datasets.mkdir(parents=True, exist_ok=True)
        with tarfile.open(assets / splits["full"]["tar"]) as archive:
            if hasattr(tarfile, "data_filter"):
                archive.extractall(datasets, filter="data")
            else:
                archive.extractall(datasets)
    os.environ.update(
        HARBOR_DATASETS_DIR=str(datasets.parent),
        HARBOR_REGISTRY=str(assets / "harbor" / "registry.json"),
        HARBOR_REGISTRY_OVERRIDE_DIR=str(assets / "harbor" / "overrides"),
        HARBOR_TASK_OVERLAY_DIR=str(assets / "harbor" / "overlays"),
        HF_HUB_OFFLINE="1",
    )
    mirror = pm.Mirror(args.mirror, args.lock, work / "archives")
    refs = {}
    for iid in ids:
        ref = images[iid]["ref"]
        refs[iid] = ref if args.registry == "mirror" else ref.replace("mirror.gcr.io/", "docker.io/", 1)
    rig_images = [{"kind": "swe", "task": iid, "ref": refs[iid], "tag": images[iid]["source_tag"]} for iid in ids]
    l_task = Path(args.l_task_dir)
    shape = {"cpus": 4, "memory_mb": 8192}
    results_path = out / "results.json"
    results = json.loads(results_path.read_text())["runs"] if results_path.exists() else {}
    deadline = time.monotonic() + args.stop_after

    def config(mode: str, records: Path):
        network = MODES[mode][0]
        return RigConfig(images=rig_images, agent_network="none", verify_network=network,
                         l_task_dir=str(l_task), mirror_dir=None, records_dir=str(records),
                         lifetime_sec=args.lifetime)

    def modes_for(iid: str) -> list[str]:
        return ["online", "offline"] + (["public-mirror"] if iid in public_ids else [])

    async def main_async() -> None:
        from nemo_evaluator.environments.registry import get_environment

        env = get_environment(splits["full"]["nel_name"])
        names = [p.name for p in env._tasks]
        managers = {m: Wp5Manager(args.concurrency, config(m, out / "records" / m), shape, m, mirror)
                    for m in MODES}
        warm = RigSandboxManager(args.concurrency, config("offline", out / "records" / "warm"), shape)
        sem = asyncio.Semaphore(args.concurrency)
        pulls = asyncio.Semaphore(4)
        lock_ = asyncio.Lock()
        warmed: dict[str, asyncio.Task] = {}

        async def warm_one(iid: str):
            async with pulls:
                started = time.monotonic()
                try:
                    handle = await warm.acquire_handle(refs[iid])
                except Exception as error:  # noqa: BLE001
                    if args.registry == "mirror":
                        fallback = refs[iid].replace("mirror.gcr.io/", "docker.io/", 1)
                        log(f"{iid}: pull of {refs[iid]} failed ({error}); trying {fallback}")
                        for image in rig_images:
                            if image["task"] == iid:
                                image["ref"] = fallback
                        refs[iid] = fallback
                        handle = await warm.acquire_handle(fallback)
                    else:
                        raise
                return {"seconds": round(time.monotonic() - started, 1), "ref": refs[iid], "handle": bool(handle)}

        async def save():
            async with lock_:
                write_json(results_path, {"runs": results, "updated": stamp()})

        def done(key: str) -> bool:
            record = results.get(key) or {}
            if record.get("reward") is None:
                return False
            # A gold run counts only if the patch applied (see gold_patch).
            return not key.endswith("|gold") or record.get("apply_rc") == 0

        async def one(iid: str, mode: str, label: str):
            key = f"{iid}|{mode}|{label}"
            if done(key):
                return
            if time.monotonic() > deadline:
                return
            if iid in warmed:
                try:
                    await warmed[iid]
                except Exception as error:  # noqa: BLE001
                    results[key] = {"error": f"pull: {error}"}
                    await save()
                    return
            async with sem:
                if time.monotonic() > deadline:
                    return
                _LABEL.set(label)
                seed = await env.seed(names.index(iid))
                task_dir = Path(seed.metadata["task_dir"])
                patch = gold_patch(task_dir) if label == "gold" else ""
                target = out / "runs" / iid / mode
                target.mkdir(parents=True, exist_ok=True)
                started = time.monotonic()
                try:
                    record = await nel_run.verify_one(env, seed, managers[mode], label, patch, target)
                except Exception as error:  # noqa: BLE001
                    record = {"label": label, "error": f"{type(error).__name__}: {error}"}
                record["wall_seconds"] = round(time.monotonic() - started, 1)
                record["log"] = summarize_logs(target / f"{label}-mirror-access.log")
                results[key] = record
                await save()
                log(f"{key}: reward {record.get('reward')} {record.get('error') or ''} "
                    f"({record['wall_seconds']} s)")

        inflight = asyncio.Semaphore(args.instances_in_flight)

        def differs(iid: str, reference: str = "online") -> bool:
            reward = lambda m, l: (results.get(f"{iid}|{m}|{l}") or {}).get("reward")  # noqa: E731
            return any(None not in (reward(reference, l), reward("offline", l))
                       and reward(reference, l) != reward("offline", l) for l in ("gold", "empty"))

        def keys_for(iid: str) -> list[tuple[str, str]]:
            # An instance whose offline result differs is also verified with
            # public network plus the mirror: equal there means its tests
            # need the network (a public verify case), not a mirror gap.
            # The census variables of the online run (proxy settings) can
            # change tests that read them (requests' own proxy tests): a plain
            # online run tells such an artifact from a real difference.
            # A GitHub raw instance gets proxy and CA variables offline; the
            # census run sets proxy variables too, so only a plain run can
            # show that the offline variables change nothing.
            modes = modes_for(iid)
            if differs(iid) or lock["instances"][iid]["ghraw"]:
                modes = modes + ["plain-online"]
            if differs(iid) or differs(iid, "plain-online"):
                modes = modes + ["public-mirror"]
            return [(m, l) for m in dict.fromkeys(modes) for l in ("gold", "empty")]

        async def instance_flow(iid: str) -> None:
            if all(done(f"{iid}|{m}|{l}") for m, l in keys_for(iid)):
                return
            async with inflight:
                if time.monotonic() > deadline:
                    return
                warmed[iid] = asyncio.ensure_future(warm_one(iid))
                try:
                    await asyncio.gather(*(one(iid, m, l) for m, l in keys_for(iid)), return_exceptions=True)
                    extra = [k for k in keys_for(iid) if not done(f"{iid}|{k[0]}|{k[1]}")]
                    if extra:
                        await asyncio.gather(*(one(iid, m, l) for m, l in extra), return_exceptions=True)
                finally:
                    try:
                        if warmed[iid].done() and warmed[iid].exception() is None:
                            await warm.release_handle(refs[iid])
                    except Exception:  # noqa: BLE001
                        pass

        await asyncio.gather(*(instance_flow(iid) for iid in ids), return_exceptions=True)
        for manager in [*managers.values(), warm]:
            manager._sync_cleanup()

    asyncio.run(main_async())
    summary = accept_summary(results, ids, lock, public_ids)
    write_json(out / "summary.json", summary)
    log(f"accept: {json.dumps(summary['totals'])}")
    return 0 if summary["totals"]["complete"] and summary["totals"]["ok"] else 1


def accept_summary(results: dict, ids: list[str], lock: dict, public_ids: set[str]) -> dict:
    """Offline against the reference condition, per instance, gold and empty.

    The reference result is the plain online run (public network, nothing
    added) where one exists, else the online census run (as of T index and
    logging proxy). A plain run exists for every GitHub raw instance (its
    offline verify gets proxy and CA variables) and for every instance whose
    census run differs from offline.

    * ``equal``: offline equals the reference.
    * ``census_artifacts`` (also equal): only the census variables changed
      the online result (tests that read proxy variables).
    * ``needs_public_verify``: offline differs, public network plus the
      mirror equals the reference and the mirror missed nothing: the
      instance's own tests need the internet (decision 8's case).
    * ``mirror_defects``: anything else that differs.
    Files fetched online outside the lock (``lock_gaps``) and unfinished or
    not applied gold runs (``missing``) also fail. Census hosts are split
    into the verifier's (the lock's ``non_index_hosts``) and the tests'.
    """
    rows = {}
    totals = {"instances": len(ids), "complete": True, "ok": True, "equal": 0, "differ": [], "missing": [],
              "expected_differ": [], "needs_public_verify": [], "census_artifacts": [], "mirror_defects": [],
              "lock_gaps": [], "hosts": {}, "test_hosts": {}, "offline_misses": [], "plain_checked": 0}
    parser = set(lock["parser"]["files"])
    verifier_hosts = set(lock.get("non_index_hosts", {}))

    def reward(iid, mode, label):
        return (results.get(f"{iid}|{mode}|{label}") or {}).get("reward")

    def pair(row, mode):
        return (row.get(f"{mode}.gold"), row.get(f"{mode}.empty"))

    for iid in ids:
        row = {f"{m}.{l}": reward(iid, m, l) for m in MODES for l in ("gold", "empty")
               if results.get(f"{iid}|{m}|{l}") is not None}
        need = ["online", "offline"]
        census_same = None not in pair(row, "online") + pair(row, "offline") and pair(row, "online") == pair(row, "offline")
        if lock["instances"][iid].get("ghraw") or not census_same:
            need.append("plain-online")
        plain = pair(row, "plain-online")
        if iid in public_ids or not census_same or (None not in plain and plain != pair(row, "offline")):
            need.append("public-mirror")
        keys = [f"{m}.{l}" for m in need for l in ("gold", "empty")]
        unapplied = [m for m in need if (results.get(f"{iid}|{m}|gold") or {}).get("apply_rc", 0) != 0]
        if any(row.get(k) is None for k in keys) or unapplied:
            totals["complete"] = False
            totals["missing"].append(iid)
            rows[iid] = row
            continue
        reference = "plain-online" if "plain-online" in need else "online"
        if reference == "plain-online":
            totals["plain_checked"] += 1
        same = pair(row, reference) == pair(row, "offline")
        locked = set(lock["instances"][iid]["files"]) | (parser if lock["instances"][iid].get("parser") else set())
        misses = []
        for label in ("gold", "empty"):
            online = results[f"{iid}|online|{label}"].get("log", {})
            fetched = set(online.get("files", []))
            gaps = sorted(fetched - locked)
            if gaps:
                totals["lock_gaps"].append({"instance": iid, "label": label, "files": gaps})
                totals["ok"] = False
            # HTTPS tunnels and plain http forwards alike: every host the
            # online verify reached through the census proxy.
            for target in [*online.get("tunnels", {}), *online.get("forwards", {})]:
                host = target.rsplit(":", 1)[0]
                bucket = "hosts" if host in verifier_hosts else "test_hosts"
                totals[bucket].setdefault(host, set()).add(iid)
            offline = results[f"{iid}|offline|{label}"].get("log", {})
            for miss in offline.get("misses", []):
                # A GitHub raw instance's tests reach the loopback server
                # through its proxy variables: a refused tunnel to a host the
                # verifier never needs is a test host (as in the census),
                # not a hole in the mirror.
                host = str(miss.get("path") or "").rsplit(":", 1)[0]
                if miss.get("kind") == "tunnel" and host not in verifier_hosts:
                    totals["test_hosts"].setdefault(host, set()).add(iid)
                else:
                    misses.append(miss)
            row[f"online.{label}.files"] = len(fetched)
            row[f"online.{label}.parser_files"] = len(fetched & parser)
        if misses:
            totals["offline_misses"].append({"instance": iid, "misses": misses[:10]})
        row["reference"] = reference
        row["equal"] = same
        if "public-mirror" in need:
            row["public_mirror_equal"] = pair(row, "public-mirror") == pair(row, reference)
        if same:
            totals["equal"] += 1
            if not census_same:
                totals["census_artifacts"].append(iid)
            if iid in public_ids and not row["public_mirror_equal"]:
                totals["mirror_defects"].append(iid)
        elif row.get("public_mirror_equal") and not misses:
            (totals["expected_differ"] if iid in public_ids else totals["needs_public_verify"]).append(iid)
            totals["differ"].append(iid)
        else:
            totals["mirror_defects"].append(iid)
            totals["differ"].append(iid)
        rows[iid] = row
    totals["hosts"] = {h: sorted(v) for h, v in totals["hosts"].items()}
    totals["test_hosts"] = {h: sorted(v) for h, v in totals["test_hosts"].items()}
    # A host only the tests reached, on an instance whose offline result is
    # equal anyway, changed nothing; on a differing instance it is the
    # reason the instance needs a public verify. Either way it is explained.
    explained = set(totals["needs_public_verify"]) | set(totals["expected_differ"]) | {
        i for i in ids if rows.get(i, {}).get("equal")}
    totals["unexplained_hosts"] = {h: v for h, v in totals["test_hosts"].items() if set(v) - explained}
    totals["outside_allowed_set"] = sorted(set(totals["needs_public_verify"]) - set(public_ids))
    if totals["mirror_defects"] or totals["unexplained_hosts"] or not totals["complete"]:
        totals["ok"] = False
    return {"totals": totals, "instances": rows, "at": stamp()}


def cmd_rig_job(args) -> int:
    """Slurm job body: the rig's broker (RSI-Harness 6ff60ae through
    setup/m1/broker.py), one step with the endpoint environment, then the
    broker's close and its cleanup proof (sandboxes listed by metadata)."""
    rig_dir = Path(args.rig_dir).resolve()
    rig_work = Path(args.rig_work).resolve()
    runs = Path(args.runs).resolve()
    runs.mkdir(parents=True, exist_ok=True)
    run_id = f"m1-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-wp5-{os.urandom(2).hex()}"
    run_dir = runs / run_id
    logs = Path(args.logs).resolve() / run_id
    logs.mkdir(parents=True, exist_ok=True)
    summary = {"run_id": run_id, "job": os.environ.get("SLURM_JOB_ID"), "node": os.uname().nodename,
               "started": stamp(), "gpu_env": {k: os.environ.get(k) for k in ("CUDA_VISIBLE_DEVICES", "SLURM_JOB_GPUS")}}
    broker_log = open(logs / "broker.log", "w")
    broker = subprocess.Popen(
        [str(rig_work / "venv" / "harness" / "bin" / "python"), str(rig_dir / "broker.py"), "--runs-root", str(runs),
         "--run-id", run_id, "--phase", args.phase, "--deadline-sec", str(args.deadline_sec)],
        stdout=broker_log, stderr=subprocess.STDOUT, cwd=str(rig_dir), env=dict(os.environ, CUDA_VISIBLE_DEVICES=""))
    code = 1
    try:
        end = time.monotonic() + 300
        while not (run_dir / "ready").exists():
            if broker.poll() is not None:
                raise RuntimeError(f"broker exited with {broker.returncode} before ready")
            if time.monotonic() > end:
                raise RuntimeError("broker not ready within 300 s")
            time.sleep(1)
        env = dict(os.environ, CUDA_VISIBLE_DEVICES="", PYTHONDONTWRITEBYTECODE="1", D153_M1_RUN_DIR=str(run_dir))
        for line in (run_dir / "endpoint.env").read_text().splitlines():
            if line.startswith("export "):
                key, _, value = line[len("export "):].partition("=")
                env[key] = value
        step = [a for a in args.step if a != "--"]
        python = args.python or str(rig_work / "venv" / "nel" / "bin" / "python")
        argv = [python, "-B", str(Path(__file__).resolve()), *step]
        log("step: " + " ".join(shlex.quote(a) for a in argv))
        with open(logs / "step.log", "w") as stream:
            code = subprocess.run(argv, stdout=stream, stderr=subprocess.STDOUT, env=env, cwd=str(Path.cwd())).returncode
        summary["step"] = {"argv": step, "exit": code, "log": str(logs / "step.log")}
    except Exception as error:  # noqa: BLE001
        summary["error"] = f"{type(error).__name__}: {error}"
        log(summary["error"])
    finally:
        if run_dir.exists():
            (run_dir / "stop").write_text(stamp() + "\n")
        try:
            broker.wait(timeout=900)
        except subprocess.TimeoutExpired:
            broker.terminate()
            broker.wait(timeout=60)
        broker_log.close()
        cleanup = run_dir / "cleanup.json"
        summary["broker_exit"] = broker.returncode
        summary["cleanup"] = json.loads(cleanup.read_text()) if cleanup.exists() else None
        summary["finished"] = stamp()
        write_json(logs / "job.json", summary)
        log(f"job done: step exit {code}, broker exit {broker.returncode}, "
            f"clean {summary['cleanup'] and summary['cleanup'].get('clean')}")
    return 0 if code == 0 and broker.returncode == 0 else 1


# == envcheck: pip of every env class and uv 0.7.13 from the mirror, no network ==

PICK_SCRIPT = r'''
import json, sys
try:
    from pip._vendor.packaging.specifiers import SpecifierSet
    from pip._vendor.packaging.version import Version
except ImportError:
    from pip._vendor.packaging.specifiers import SpecifierSet
    from pip._vendor.packaging.version import Version
files = json.loads(open(sys.argv[1]).read())
here = Version("%d.%d.%d" % sys.version_info[:3])
py2 = sys.version_info[0] == 2
def admitted(rp):
    return not rp or here in SpecifierSet(rp)
def pure(name):
    return name.endswith(".whl") and (name.endswith("-none-any.whl")) and (("py2" in name) if py2 else ("py3" in name or "py2.py3" in name))
by = {}
for name, item in files.items():
    by.setdefault(item["project"], []).append((name, item))
positive = negative = None
for project, items in sorted(by.items()):
    ok = [n for n, i in items if admitted(i.get("requires_python")) and pure(n)]
    if ok and positive is None:
        positive = (project, sorted(ok)[0])
    if all(not admitted(i.get("requires_python")) for n, i in items) and negative is None:
        negative = (project, items[0][0])
print(json.dumps({"positive": positive, "negative": negative, "python": "%d.%d.%d" % sys.version_info[:3]}))
'''


def cmd_envcheck_inside(args) -> int:
    """Runs inside the container with no network (stdlib only)."""
    spec = json.loads(Path(args.spec).read_text())
    out: dict = {"class": spec["class"], "checks": {}, "at": stamp()}
    probe = subprocess.run([spec["sif_python"], "-I", "-S", "-c",
                            "import socket\ns=socket.socket(); s.settimeout(5)\n"
                            "try:\n s.connect(('1.1.1.1', 80)); print('open')\n"
                            "except OSError as e:\n print('blocked', e.errno)"],
                           capture_output=True, text=True)
    out["checks"]["network"] = probe.stdout.strip()
    port = spec["port"]
    daemon = subprocess.Popen([spec["sif_python"], "-I", "-S", spec["pymirrord"], "--root", spec["root"],
                               "--port", str(port)], stderr=open(spec["log"], "w"))
    try:
        for _ in range(150):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/simple/", timeout=2).read()
                break
            except OSError:
                time.sleep(0.2)
        index = f"http://127.0.0.1:{port}/simple"
        base = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": spec["home"], "LANG": "C.UTF-8",
                "TMPDIR": spec["home"]}
        python = spec["env_python"]
        picked = subprocess.run([python, "-c", PICK_SCRIPT, spec["files_json"]], capture_output=True, text=True,
                                env=base)
        choice = json.loads(picked.stdout.strip().splitlines()[-1]) if picked.returncode == 0 else {}
        out["checks"]["pick"] = choice or {"error": picked.stderr[-800:]}
        for key, want in (("positive", 0), ("negative", 1)):
            item = choice.get(key)
            if not item:
                out["checks"][key] = {"skipped": "no candidate"}
                continue
            dest = Path(spec["home"]) / key
            done = subprocess.run([python, "-m", "pip", "download", "--no-deps", "--disable-pip-version-check",
                                   "--no-cache-dir", "-d", str(dest), "-i", index, item[0]],
                                  capture_output=True, text=True, env=base, timeout=600)
            got = sorted(p.name for p in dest.iterdir()) if dest.exists() else []
            out["checks"][key] = {"project": item[0], "rc": done.returncode, "files": got,
                                  "ok": (done.returncode == 0 and item[1] in got) if want == 0 else done.returncode != 0,
                                  "tail": (done.stdout + done.stderr)[-600:]}
        if spec.get("tree"):
            install = shlex.split(spec["install"])[4:]
            done = subprocess.run([python, "-m", "pip", "install", "--dry-run", "--no-deps", "--no-cache-dir",
                                   "--disable-pip-version-check", *install],
                                  cwd=spec["tree"], capture_output=True, text=True, timeout=1800,
                                  env={**base, "PIP_INDEX_URL": index, "SETUPTOOLS_SCM_PRETEND_VERSION": "0.0.0.dev0"})
            served = []
            for line in Path(spec["log"]).read_text().splitlines():
                row = json.loads(line)
                if row.get("kind") == "files" and row.get("status") == 200 and row.get("method") == "GET":
                    served.append(row["path"].rsplit("/", 1)[-1])
            out["checks"]["isolated_build"] = {
                "instance": spec["instance"], "rc": done.returncode, "served": sorted(set(served)),
                "locked": spec["build_files"], "ok": done.returncode == 0 and set(spec["build_files"]) <= set(served),
                "tail": (done.stdout + done.stderr)[-1500:]}
        if spec.get("uv_task"):
            root = Path(spec["home"]) / "parser"
            root.mkdir(parents=True, exist_ok=True)
            body = PARSER_HEADER + (
                "import hashlib, json, sys\n"
                "from swebench.harness.test_spec.test_spec import make_test_spec\n"
                "spec = make_test_spec(json.load(open(sys.argv[1])))\n"
                "print(json.dumps({'env_script': hashlib.sha256('\\n'.join(spec.env_script_list).encode()).hexdigest()}))\n")
            (root / "parser.py").write_text(body)
            env = {**base, "PATH": "/root/.local/bin:/opt/miniconda3/bin:/usr/local/bin:/usr/bin:/bin",
                   "UV_CACHE_DIR": str(root / "cache"), **spec["verify_env"]}
            done = subprocess.run([spec["uv_task"], "run", "parser.py", spec["config"]], cwd=root,
                                  capture_output=True, text=True, timeout=1800, env=env)
            ghraw = []
            for line in Path(spec["log"]).read_text().splitlines():
                row = json.loads(line)
                if row.get("kind") == "ghraw":
                    ghraw.append([row.get("path"), row.get("status")])
            last = done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ""
            out["checks"]["uv_parser"] = {
                "instance": spec["instance"], "rc": done.returncode, "stdout": last, "ghraw": ghraw,
                "expected_ghraw": spec["expected_ghraw"], "env_keys": sorted(spec["verify_env"]),
                "ok": done.returncode == 0 and sorted(map(tuple, ghraw)) == sorted(map(tuple, spec["expected_ghraw"])),
                "tail": done.stderr[-1500:]}
    finally:
        daemon.terminate()
        daemon.wait(timeout=30)
    write_json(spec["result"], out)
    return 0


def cmd_envcheck(args) -> int:
    plan = json.loads(Path(args.plan).read_text())["instances"]
    lock = json.loads(Path(args.lock).read_text())
    work = Path(args.work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(Path(args.d153nel).resolve()))
    import pymirror as pm  # noqa: E402

    mirror = pm.Mirror(args.mirror, args.lock, work / "archives")
    classes: dict[tuple[str, str], list[str]] = {}
    for iid, entry in sorted(plan.items()):
        key = (".".join(entry["env"]["python"].split(".")[:2]), entry["env"]["pip"])
        classes.setdefault(key, []).append(iid)
    replica_args = argparse.Namespace(work=str(work / "replica"), uv=args.uv, sif=args.sif, tasks=args.tasks,
                                      asof_url="http://127.0.0.1:9", timeout=1800, uv_task=args.uv_task)
    replica = Replica(replica_args, plan)
    report = {"classes": {}, "started": stamp()}
    first_ghraw_done = False
    for (minor, pip), members in sorted(classes.items()):
        name = f"py{minor}-pip{pip}"
        isolated = [i for i in members if lock["instances"][i]["build"]["mode"] == "isolated"
                    and lock["instances"][i]["build"]["files"]]
        ghraw_members = [i for i in members if lock["instances"][i]["ghraw"]]
        rep = (isolated or ghraw_members or members)[0]
        facts = plan[rep]["env"]
        try:
            if pip_major_minor(pip) >= (22, 2) and int(minor.split(".")[0]) == 3 and int(minor.split(".")[1]) >= 7:
                env_path = replica.env(facts)
            else:
                env_path = replica.work / "conda" / name  # inside the container's bind
                if not (env_path / ".ready").exists():
                    specs = [f"python={facts['python']}", f"pip={pip}"]
                    specs += [f"setuptools={facts['setuptools']}"] if facts.get("setuptools") else []
                    specs += [f"wheel={facts['wheel']}"] if facts.get("wheel") else []
                    if env_path.exists():
                        shutil.rmtree(env_path)
                    replica.conda_env(env_path, specs)
                    (env_path / ".ready").write_text(stamp() + "\n")
            root = work / "roots" / rep
            if root.exists():
                shutil.rmtree(root)
            root.mkdir(parents=True)
            with tarfile.open(mirror.archive_for(rep)) as archive:
                if hasattr(tarfile, "data_filter"):
                    archive.extractall(root, filter="data")
                else:
                    archive.extractall(root)
            files_json = work / "roots" / f"{rep}.files.json"
            served = set(lock["instances"][rep]["files"]) | set(lock["parser"]["files"])
            write_json(files_json, {n: lock["files"][n] for n in sorted(served)})
            tree = None
            if rep in isolated and pip_major_minor(pip) >= (22, 2):
                tree = str(replica.tree(rep, "base"))
            home = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=work))
            spec = {"class": name, "instance": rep, "sif_python": "/opt/miniconda3/bin/python3.11",
                    "pymirrord": str(pm.daemon_path()), "root": str(root), "port": pm.DEFAULT_PORT,
                    "log": str(work / f"{name}.pymirrord.log"), "home": str(home),
                    "env_python": str(env_path / "bin" / "python"), "files_json": str(files_json),
                    "tree": tree, "install": plan[rep]["install"] or "",
                    "build_files": lock["instances"][rep]["build"]["files"],
                    "result": str(work / f"{name}.json")}
            if not first_ghraw_done and lock["instances"][rep]["ghraw"]:
                tasks = read_tasks(args.tasks)
                config = work / "roots" / f"{rep}.config.json"
                config.write_text(json.dumps(tasks[rep]["config"]))
                spec.update(uv_task=replica.uv_task, config=str(config),
                            verify_env=mirror.verify_env(pm.DEFAULT_PORT, rep, root=str(root)),
                            expected_ghraw=[[pm.normalize_url(u), lock["ghraw"][u]["status"]]
                                            for u in lock["instances"][rep]["ghraw"]])
                first_ghraw_done = True
            spec_path = work / f"{name}.spec.json"
            write_json(spec_path, spec)
            inner = ["/opt/miniconda3/bin/python3.11", "-I", "-S", str(Path(__file__).resolve()),
                     "envcheck-inside", "--spec", str(spec_path)]
            argv = ["apptainer", "exec", "--containall", "--cleanenv", "--no-home", "--net", "--network", "none",
                    "--bind", f"{work}:{work}", "--bind", f"{Path(__file__).resolve().parent}",
                    "--bind", f"{pm.daemon_path().parent}", "--pwd", str(work), args.sif, *inner]
            done = subprocess.run(argv, capture_output=True, text=True, timeout=3600)
            result = json.loads(Path(spec["result"]).read_text()) if Path(spec["result"]).exists() else {}
            result["container_rc"] = done.returncode
            result["container_tail"] = done.stderr[-1500:]
            if tree:
                shutil.rmtree(tree, ignore_errors=True)
            shutil.rmtree(home, ignore_errors=True)
        except Exception as error:  # noqa: BLE001
            result = {"error": f"{type(error).__name__}: {error}"}
        checks = result.get("checks", {})
        result["ok"] = (checks.get("network", "").startswith("blocked")
                        and all(c.get("ok", True) for k, c in checks.items() if isinstance(c, dict) and k != "pick")
                        and not result.get("error"))
        report["classes"][name] = {"instance": rep, "members": len(members), **result}
        log(f"envcheck {name} ({rep}): ok {result['ok']}")
        write_json(work / "envcheck.json", report)
    report["finished"] = stamp()
    report["ok"] = all(c.get("ok") for c in report["classes"].values())
    write_json(work / "envcheck.json", report)
    return 0 if report["ok"] else 1


# == Slurm submission with the rig's site file ==


# == recorded web replay (decision 13) ==
#
# Four mini instances run official tests that reach public hosts (the Judge
# verifies them with network public). For Work's dev verify (network none)
# their exchanges are recorded on the rig and replayed:
#
#   web-rig --phase online record   the official public verify (production
#                                   backend, mode score, the approved public
#                                   verify list), then the same with the
#                                   recorder of webreplayd.py in the verify
#                                   sandbox; gold and empty patches;
#   web-assemble                    recordings to environment/web-replay
#                                   (<instance>.json and index.json);
#   web-rig --phase replay          the dev backend (mode dev, network none,
#                                   web_replay_dir), gold and empty, and the
#                                   acceptance against the online runs.

WEB_IDS = ("sphinx-doc__sphinx-10435", "sphinx-doc__sphinx-7985", "sphinx-doc__sphinx-8269",
           "sphinx-doc__sphinx-8475")
WEB_LABELS = ("gold", "empty")
WEB_PHASES = ("online", "record", "replay")
WEB_RECORD_DIR = "/opt/d153/webrecord"
WEB_DEST = TASK_ROOT / "environment" / "web-replay"
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_STATUS = "PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS"
_SUMMARY_LINE = re.compile(rf"^({_STATUS})\s+(\S+::\S+)")
_VERBOSE_LINE = re.compile(rf"^(\S+::\S+)\s+({_STATUS})\b")


def test_statuses(log_text: str) -> dict[str, str]:
    """Per test status from pytest output: the ``-rA`` summary lines
    (``PASSED tests/x.py::test_y``) and verbose lines (``tests/x.py::test_y
    PASSED``); a test seen twice keeps the last status."""
    out: dict[str, str] = {}
    for raw in log_text.splitlines():
        line = _ANSI.sub("", raw).strip()
        match = _SUMMARY_LINE.match(line)
        if match:
            out[match.group(2)] = match.group(1)
            continue
        match = _VERBOSE_LINE.match(line)
        if match:
            out[match.group(1)] = match.group(2)
    return out


def tests_status_of(report, instance_id: str):
    """The swebench parser's ``tests_status`` of one instance (FAIL_TO_PASS,
    PASS_TO_PASS, ... with success and failure lists)."""
    return ((report or {}).get(instance_id) or {}).get("tests_status")


def read_recording(path: Path) -> list[dict]:
    rows = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return sorted(rows, key=lambda r: r.get("seq", 0))


def web_assemble_doc(instance_id: str, recordings: dict[str, list[dict]], recorded_at: str) -> dict:
    """One instance's replay archive from its recordings (label to the rows
    of the recorder's ``exchanges.jsonl``). Responses are kept per (method,
    URL) in the order they were seen, the gold run first; another run adds
    only the occurrences beyond the gold run's count. Failed connects and
    upstream errors are not replayed (the server answers them with its fixed
    error, as the recorder did) and are listed under ``recorded``."""
    table: dict[tuple[str, str], dict] = {}
    tunnels, plain, failures = set(), set(), []
    counts: dict[str, int] = {}
    labels = [l for l in WEB_LABELS if l in recordings] + sorted(set(recordings) - set(WEB_LABELS))
    for label in labels:
        seen: dict[tuple[str, str], int] = {}
        counts[label] = 0
        for row in sorted(recordings[label], key=lambda r: r.get("seq", 0)):
            if row.get("kind") == "connect" or row.get("error"):
                failures.append({"label": label, "kind": row.get("kind"), "host": row.get("host"),
                                 "port": row.get("port"), "method": row.get("method"), "url": row.get("url"),
                                 "error": row.get("error")})
                continue
            counts[label] += 1
            key = (row["method"], row["url"])
            occurrence = seen.get(key, 0)
            seen[key] = occurrence + 1
            entry = table.setdefault(key, {"method": row["method"], "url": row["url"], "responses": []})
            if occurrence >= len(entry["responses"]):
                body = base64.b64decode(row.get("body_b64") or "")
                if hashlib.sha256(body).hexdigest() != row.get("body_sha256"):
                    raise SystemExit(f"{instance_id} {label}: {key} body does not match its sha256")
                entry["responses"].append({"status": int(row["status"]), "reason": str(row["reason"]),
                                           "headers": [[str(k), str(v)] for k, v in row["headers"]],
                                           "body_b64": row.get("body_b64") or "", "body_sha256": row["body_sha256"],
                                           "source": f"{label}#{occurrence}"})
            target = f"{row['host']}:{row['port']}"
            (tunnels if row["scheme"] == "https" else plain).add(target)
    return {
        "format": 1, "kind": "d153-web-replay", "instance_id": instance_id,
        "about": "Recorded HTTP and HTTPS exchanges of the official tests of this SWE-bench Verified instance "
                 "(gold and empty patch), replayed in Work's offline dev verify by webreplayd.py; a request "
                 "outside the recording gets a fixed error (status 502). The Judge verifies this instance online.",
        "recorded": {"at": recorded_at, "labels": labels, "exchanges": counts, "not_replayed": failures},
        "tunnels": sorted(tunnels), "plain": sorted(plain),
        "exchanges": [table[key] for key in sorted(table)],
    }


def web_index(dest: Path, ids) -> dict:
    instances = {}
    for iid in sorted(ids):
        path = dest / f"{iid}.json"
        data = path.read_bytes()
        doc = json.loads(data)
        instances[iid] = {"file": path.name, "sha256": sha256_bytes(data), "size": len(data),
                          "tunnels": doc["tunnels"], "plain": doc["plain"], "exchanges": len(doc["exchanges"]),
                          "responses": sum(len(e["responses"]) for e in doc["exchanges"]),
                          "recorded_at": doc["recorded"]["at"]}
    return {"format": 1, "kind": "d153-web-replay-index",
            "about": "Recorded web replays of the mini instances whose official tests reach public hosts "
                     "(decision 13): Work's dev verify only; made by setup/build_mirror_lock.py web-assemble.",
            "server": "webreplayd.py", "instances": instances}


def _same_tests(a: dict | None, b: dict | None) -> bool:
    return bool(a) and bool(b) and a == b


def web_acceptance(runs: dict, ids) -> dict:
    """Per instance, decision 13's acceptance: online gold 1 and empty 0,
    replay gold 1 and empty 0, per test results identical between online and
    replay (every test of the run, and the parser's tests_status). The
    recording run is compared with the online run too (it ran through the
    recorder)."""
    rows, accepted, failed = {}, [], []

    def run(phase, iid, label):
        return ((runs.get(phase) or {}).get(iid) or {}).get(label) or {}

    for iid in sorted(ids):
        row: dict = {"rewards": {}, "networks": {}, "tests": {}, "differences": {}}
        for phase in WEB_PHASES:
            for label in WEB_LABELS:
                r = run(phase, iid, label)
                row["rewards"][f"{phase}.{label}"] = r.get("reward")
                row["networks"][f"{phase}.{label}"] = r.get("network")
        for label in WEB_LABELS:
            row["tests"][label] = run("online", iid, label).get("tests")
            for phase in ("record", "replay"):
                a, b = run("online", iid, label).get("tests") or {}, run(phase, iid, label).get("tests") or {}
                diff = {t: [a.get(t), b.get(t)] for t in sorted(set(a) | set(b)) if a.get(t) != b.get(t)}
                if diff:
                    row["differences"][f"{phase}.{label}"] = diff
        r = row["rewards"]
        checks = {
            "online_gold_1_empty_0": r["online.gold"] == 1.0 and r["online.empty"] == 0.0,
            "replay_gold_1_empty_0": r["replay.gold"] == 1.0 and r["replay.empty"] == 0.0,
            "replay_tests_equal_online": all(_same_tests(run("online", iid, l).get("tests"),
                                                         run("replay", iid, l).get("tests")) for l in WEB_LABELS),
            "replay_tests_status_equal_online": all(
                run("online", iid, l).get("tests_status") is not None
                and run("online", iid, l).get("tests_status") == run("replay", iid, l).get("tests_status")
                for l in WEB_LABELS),
            "record_tests_equal_online": all(_same_tests(run("online", iid, l).get("tests"),
                                                         run("record", iid, l).get("tests")) for l in WEB_LABELS),
            "networks": all(row["networks"][f"{p}.{l}"] == ("none" if p == "replay" else "public")
                            for p in WEB_PHASES for l in WEB_LABELS),
            "replay_misses_none": all(not run("replay", iid, l).get("replay_misses") for l in WEB_LABELS),
        }
        row["checks"] = checks
        row["replay_misses"] = {l: run("replay", iid, l).get("replay_misses") or [] for l in WEB_LABELS}
        row["ok"] = all(checks.values())
        (accepted if row["ok"] else failed).append(iid)
        rows[iid] = row
    return {"format": 1, "kind": "d153-web-replay-acceptance", "at": stamp(), "accepted": accepted,
            "failed": failed, "instances": rows}


def cmd_web_assemble(args) -> int:
    """Recordings of ``web-rig --phase record`` to the replay archives and
    the index; an instance whose recording run differs from the online run
    is left out (its recording is not the official behaviour)."""
    record = Path(args.record).resolve()
    dest = Path(args.dest).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    runs = json.loads((record / "results.json").read_text())["runs"]
    sys.path.insert(0, str(Path(args.tools).resolve()))
    from d153nel import pymirror as pm  # noqa: E402

    made, refused = [], {}
    for iid in args.ids or WEB_IDS:
        rows = {label: read_recording(record / "recordings" / iid / f"{label}.jsonl") for label in WEB_LABELS}
        online = {label: ((runs.get("online") or {}).get(iid) or {}).get(label) or {} for label in WEB_LABELS}
        recorded = {label: ((runs.get("record") or {}).get(iid) or {}).get(label) or {} for label in WEB_LABELS}
        problems = [f"{label}: record tests differ from online" for label in WEB_LABELS
                    if not _same_tests(online[label].get("tests"), recorded[label].get("tests"))]
        problems += [f"{label}: no recording" for label in WEB_LABELS if not (record / "recordings" / iid /
                                                                               f"{label}.jsonl").is_file()]
        if problems:
            refused[iid] = problems
            continue
        when = recorded["gold"].get("finished") or stamp()
        doc = pm.check_web_replay(web_assemble_doc(iid, rows, when), iid)
        (dest / f"{iid}.json").write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        made.append(iid)
    for stale in dest.glob("*.json"):
        if stale.name not in {f"{i}.json" for i in made} | {"index.json", "acceptance.json"}:
            stale.unlink()
    index = pm.check_web_replay_index(web_index(dest, made))
    (dest / "index.json").write_text(json.dumps(index, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    log(f"web-assemble: {made} written, refused {refused}")
    return 0 if not refused else 1


def cmd_web_rig(args) -> int:
    """Runs on the rig inside ``rig-job`` (NeMo Evaluator venv, the broker's
    endpoint environment): the phases named by ``--phase`` for the web
    replay instances, gold and empty, through NeMo Evaluator's own verify
    on the production backend. Results go to ``OUT/results.json`` (per test
    statuses, the parser's tests_status, rewards, networks), the recordings
    to ``OUT/recordings/<instance>/<label>.jsonl`` and, after a replay
    phase, the acceptance to ``OUT/acceptance.json``."""
    import asyncio

    sys.path.insert(0, str(Path(args.rig_dir).resolve()))
    sys.path.insert(0, str(Path(args.tools).resolve()))
    import nel_run  # noqa: E402
    from d153nel import backend, pymirror as pm  # noqa: E402

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    assets = Path(args.assets).resolve()
    splits = json.loads((assets / "splits.json").read_text())["datasets"]
    datasets = out / "harbor_datasets"
    target = datasets / splits["full"]["cache_dir"]
    if not target.is_dir():
        target.mkdir(parents=True)
        with tarfile.open(assets / splits["full"]["tar"]) as archive:
            archive.extractall(target, filter="data")
    os.environ.update(
        HARBOR_DATASETS_DIR=str(datasets), HARBOR_REGISTRY=str(assets / "harbor" / "registry.json"),
        HARBOR_REGISTRY_OVERRIDE_DIR=str(assets / "harbor" / "overrides"),
        HARBOR_TASK_OVERLAY_DIR=str(assets / "harbor" / "overlays"), HF_HUB_OFFLINE="1", HARBOR_TELEMETRY="0",
        D153_MIRROR_WORK=str(out / "mirror-work"))
    (out / "mirror-work").mkdir(exist_ok=True)
    ids = args.ids or list(WEB_IDS)
    results_path = out / "results.json"
    results = json.loads(results_path.read_text()) if results_path.exists() else {"runs": {}}
    daemon = Path(args.web_replay_src).resolve() / pm.WEB_REPLAY_DAEMON
    replay_dir = Path(args.web_replay_dir).resolve() if args.web_replay_dir else None

    def config(phase: str) -> dict:
        base = {"benchmark": "swe", "relay": False, "agent_network": "none", "verify_network_default": "none",
                "pins_path": str(assets / "images.json"), "records_dir": str(out / "records" / phase),
                "layers_dir": str(Path(args.layers_dir).resolve()), "mirror_dir": str(Path(args.mirror_dir).resolve())}
        if phase == "replay":
            if replay_dir is None:
                raise SystemExit("--phase replay needs --web-replay-dir")
            return {**base, "mode": "dev", "web_replay_dir": str(replay_dir)}
        return {**base, "mode": "score", "network_allowed_path": str(assets / "network-grade-allowed.json"),
                "network_grade_path": str(assets / "network-grade.json")}

    class RecordingSandbox(backend.RsiSandbox):
        """A public verify sandbox whose verify process goes through the
        recorder (the replay's own variables, pointing at the recorder)."""

        async def _start_mirror(self) -> None:
            await super()._start_mirror()
            if self.network != "public":
                raise backend.SandboxInfraError(f"{self.task}: a recording needs a public verify sandbox")
            broker = self._mgr.broker
            port = pm.web_replay_port(self._mgr.cfg.mirror_port)
            for name, data in ((pm.WEB_REPLAY_DAEMON, daemon.read_bytes()), ("pymirror.py", Path(pm.__file__).read_bytes())):
                await broker.put_file(self.env_id, f"{WEB_RECORD_DIR}/{name}", data)
            self._background["webrecord"] = await broker.start_exec(
                self.env_id, [backend.PY311, "-I", "-S", f"{WEB_RECORD_DIR}/{pm.WEB_REPLAY_DAEMON}", "record",
                              "--root", WEB_RECORD_DIR, "--port", str(port)],
                service=backend.SERVICE, cwd="/", user="root")
            ready = await self._raw([backend.PY311, "-I", "-S", "-c", backend._ready_probe(port, pm.WEB_REPLAY_READY)],
                                    timeout=180)
            if ready.exit_code != 0:
                raise backend.SandboxInfraError(f"{self.task}: the recorder did not answer on 127.0.0.1:{port}")
            self._extra_env.update(pm.web_replay_env(port, f"{WEB_RECORD_DIR}/tls/ca.pem"))

    class RecordingManager(backend.RsiSandboxManager):
        def _create(self, spec):
            return RecordingSandbox(spec, self)

    def census_misses(phase: str, iid: str) -> list[str]:
        path = out / "records" / phase / "mirror-census.jsonl"
        found = []
        for row in (json.loads(l) for l in path.read_text().splitlines() if l.strip()) if path.exists() else []:
            entry = row.get("entry") or {}
            if row.get("task") == iid and row.get("service") == "webreplayd" and entry.get("miss"):
                found.append(f"{entry.get('method') or entry.get('kind')} {entry.get('url') or entry.get('target')}")
        return found

    async def verify(env, seed, mgr, phase: str, iid: str, label: str, patch: str) -> dict:
        spec = mgr.resolve_spec(seed, base_override=seed.verify_sandbox_spec) or seed.verify_sandbox_spec
        dest = out / "runs" / phase / iid
        dest.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        sandbox = await mgr.acquire(spec)
        try:
            await sandbox.exec("mkdir -p /output /input", timeout_sec=10)
            local = dest / f"{label}-workspace.tar"
            local.write_bytes(nel_run.workspace_tar(patch))
            await sandbox.upload(local, "/input/workspace.tar")
            applied = await sandbox.exec(seed.apply_cmd, timeout_sec=600)
            result = await env.verify("", "", sandbox=sandbox, **seed.metadata)
            details = result.scoring_details or {}
            stdout = details.get("test_stdout") or ""
            (dest / f"{label}-test-stdout.log").write_text(stdout)
            (dest / f"{label}-test-stderr.log").write_text(details.get("test_stderr") or "")
            record = {"reward": result.reward, "network": sandbox.network, "apply_rc": applied.return_code,
                      "test_exit_code": details.get("test_exit_code"), "tests": test_statuses(stdout),
                      "tests_status": tests_status_of(details.get("report"), iid),
                      "env_keys": sorted(sandbox._extra_env)}
            if phase == "record":
                recording = out / "recordings" / iid / f"{label}.jsonl"
                await sandbox.download(f"{WEB_RECORD_DIR}/exchanges.jsonl", recording)
                record["recorded_rows"] = len(read_recording(recording))
            return record
        finally:
            await mgr.release(sandbox)

    async def main_async() -> None:
        from nemo_evaluator.environments.registry import get_environment

        env = get_environment(splits["full"]["nel_name"])
        names = [p.name for p in env._tasks]
        lock = asyncio.Lock()
        for phase in args.phase:
            cfg = backend.BackendConfig.from_dict(config(phase))
            manager_class = RecordingManager if phase == "record" else backend.RsiSandboxManager
            mgr = manager_class(args.concurrency, cfg)
            sem = asyncio.Semaphore(args.concurrency)
            bucket = results["runs"].setdefault(phase, {})

            async def one(iid: str, label: str) -> None:
                async with sem:
                    seed = await env.seed(names.index(iid))
                    patch = nel_run.gold_patch(Path(seed.metadata["task_dir"])) if label == "gold" else ""
                    started = time.monotonic()
                    try:
                        record = await verify(env, seed, mgr, phase, iid, label, patch)
                    except Exception as error:  # noqa: BLE001
                        record = {"error": f"{type(error).__name__}: {error}"}
                    record.update(seconds=round(time.monotonic() - started, 1), finished=stamp())
                    async with lock:
                        bucket.setdefault(iid, {})[label] = record
                        write_json(results_path, results)
                    log(f"{phase} {iid} {label}: reward {record.get('reward')} network {record.get('network')} "
                        f"tests {len(record.get('tests') or {})} {record.get('error') or ''}")

            try:
                await asyncio.gather(*(one(iid, label) for iid in ids for label in WEB_LABELS))
            finally:
                try:
                    await mgr.shutdown()
                finally:
                    mgr._sync_cleanup()
            if phase == "replay":
                for iid in ids:
                    for label in WEB_LABELS:
                        if label in bucket.get(iid, {}):
                            bucket[iid][label]["replay_misses"] = census_misses(phase, iid)
            results.setdefault("live_after", {})[phase] = {"live": sorted(mgr.live), "leaked": sorted(mgr.leaked_envs)}
            write_json(results_path, results)

    asyncio.run(main_async())
    if "replay" in args.phase:
        acceptance = web_acceptance(results["runs"], ids)
        write_json(out / "acceptance.json", acceptance)
        log(f"web acceptance: accepted {acceptance['accepted']} failed {acceptance['failed']}")
        return 0 if not acceptance["failed"] else 1
    return 0


def load_site(path: str | None) -> dict[str, str]:
    """``KEY=VALUE`` lines of the M1 rig site file (setup/m1/site.env.example);
    the filled file lives on the cluster only and is never printed."""
    candidate = path or os.environ.get("D153_M1_SITE") or str(TASK_ROOT / "setup/m1/site.env")
    values: dict[str, str] = {}
    if Path(candidate).is_file():
        for raw in Path(candidate).read_text().splitlines():
            line = raw.split("#", 1)[0].strip()
            if line and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")
    for key, value in os.environ.items():
        if key.startswith("D153_M1_") or key == "RSI_E2B_KEY_FILE":
            values[key] = value
    return values


def require_site(site: dict[str, str], key: str) -> str:
    value = site.get(key, "")
    if not value or value.startswith("<"):
        raise SystemExit(f"site value {key} is not set (see setup/m1/site.env.example)")
    return value


def cmd_rig_submit(args) -> int:
    site = load_site(args.site)
    logs = Path(args.logs)
    logs.mkdir(parents=True, exist_ok=True)
    rest = [a for a in args.job_args if a != "--"]
    lines = [
        "#!/bin/bash",
        f"#SBATCH -A {require_site(site, 'D153_M1_ACCOUNT')}",
        f"#SBATCH -p {require_site(site, 'D153_M1_PARTITION')}",
        f"#SBATCH --cpus-per-task={site.get('D153_M1_CPUS') or 2}",
        f"#SBATCH --mem={site.get('D153_M1_MEM') or '32G'}",
        f"#SBATCH --time={args.time or site.get('D153_M1_TIME') or '2:00:00'}",
        f"#SBATCH --job-name={args.name}",
        f"#SBATCH --output={logs}/slurm-%j.out",
    ]
    if site.get("D153_M1_GRES"):
        lines.append(f"#SBATCH --gres={site['D153_M1_GRES']}")
    if args.after:
        lines.append(f"#SBATCH --dependency=afterany:{args.after}")
    lines += ["set -u", "export CUDA_VISIBLE_DEVICES=", "export PYTHONDONTWRITEBYTECODE=1",
              f"cd {shlex.quote(str(Path.cwd()))}",
              "exec " + " ".join(shlex.quote(a) for a in [sys.executable, "-B", str(Path(__file__).resolve()), *rest])]
    script = logs / f"{args.name}.sbatch"
    script.write_text("\n".join(lines) + "\n")
    argv = ["sbatch", *(["--test-only"] if args.test_only else []), str(script)]
    done = subprocess.run(argv, capture_output=True, text=True)
    sys.stdout.write(done.stdout)
    sys.stderr.write(done.stderr)
    return done.returncode


# == command line ==


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    tasks_default = str(TASK_ROOT / "tests/assets/harbor/swebench-verified@1.0.tar")
    splits_default = str(TASK_ROOT / "tests/assets/splits.json")
    lock_default = str(TASK_ROOT / "environment/locks/verify-mirror.lock")

    p = sub.add_parser("plan")
    p.add_argument("--tasks", default=tasks_default)
    p.add_argument("--splits", default=splits_default)
    p.add_argument("--configs", required=True, help="image config JSONs, <instance>.json")
    p.add_argument("--dockerfiles", nargs="+", required=True, help="dirs of <instance>.Dockerfile, in preference order")
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("build-census")
    p.add_argument("--plan", required=True)
    p.add_argument("--cache", required=True)
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_build_census)

    p = sub.add_parser("ghraw")
    p.add_argument("--tasks", default=tasks_default)
    p.add_argument("--uv", default="uv")
    p.add_argument("--ids", help="JSON list of instance ids (default all)")
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_ghraw)

    p = sub.add_parser("asof-serve")
    p.add_argument("--cutoff", default=CUTOFF)
    p.add_argument("--cache", required=True)
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--log")
    p.add_argument("--upstream", default=UPSTREAM)
    p.add_argument("--census", action="store_true", help="also tunnel and log CONNECT and plain http proxying")
    p.set_defaults(func=cmd_asof_serve)

    p = sub.add_parser("replica")
    p.add_argument("--plan", required=True)
    p.add_argument("--build-census", required=True)
    p.add_argument("--tasks", default=tasks_default)
    p.add_argument("--work", required=True)
    p.add_argument("--uv", required=True, help="a recent uv (venvs and Python installs)")
    p.add_argument("--uv-task", required=True, help="uv 0.7.13, the task images' uv")
    p.add_argument("--sif", help="an image SIF (jammy, glibc 2.35) to run pip and uv in")
    p.add_argument("--asof-url", help="use a running as of T index instead of an in process one")
    p.add_argument("--asof-cache", default="asof-cache")
    p.add_argument("--only", help="JSON list of instance ids")
    p.add_argument("--all", action="store_true", help="every instance with an install command")
    p.add_argument("--jobs", type=int, default=3)
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--skip-parser", action="store_true")
    p.add_argument("--parser-python", nargs="*", help="more CPython versions (standalone builds) for the parser closure check")
    p.set_defaults(func=cmd_replica)

    p = sub.add_parser("assemble")
    p.add_argument("--plan", required=True)
    p.add_argument("--build-census", required=True)
    p.add_argument("--ghraw", required=True)
    p.add_argument("--replica", required=True)
    p.add_argument("--asof-log", nargs="+", required=True)
    p.add_argument("--asof-cache", nargs="+", required=True)
    p.add_argument("--census", nargs="*")
    p.add_argument("--out", default=lock_default)
    p.set_defaults(func=cmd_assemble)

    p = sub.add_parser("fetch")
    p.add_argument("--lock", default=lock_default)
    p.add_argument("--out", required=True)
    p.add_argument("--asof-cache", nargs="*")
    p.add_argument("--ghraw", nargs="*")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("check")
    p.add_argument("--lock", default=lock_default)
    p.add_argument("--splits", default=splits_default)
    p.add_argument("--tasks", default=tasks_default)
    p.add_argument("--mirror")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("rig-accept")
    p.add_argument("--ids", required=True, help="JSON list of instance ids")
    p.add_argument("--out", required=True)
    p.add_argument("--work", required=True)
    p.add_argument("--mirror", required=True)
    p.add_argument("--lock", default=lock_default)
    p.add_argument("--assets", default=str(TASK_ROOT / "tests/assets"))
    p.add_argument("--rig-dir", required=True, help="setup/m1 of the rig (WP17)")
    p.add_argument("--d153nel", default=str(TASK_ROOT / "environment/tools/d153nel"))
    p.add_argument("--l-task-dir", required=True, help="uv 0.7.13 installer and archive (the rig's L_task stand in)")
    p.add_argument("--registry", choices=("mirror", "docker"), default="mirror")
    p.add_argument("--concurrency", type=int, default=4)
    p.add_argument("--lifetime", type=int, default=3300)
    p.add_argument("--stop-after", type=float, default=5100, help="start no verify after this many seconds")
    p.add_argument("--instances-in-flight", type=int, default=3)
    p.set_defaults(func=cmd_rig_accept)

    p = sub.add_parser("rig-job")
    p.add_argument("--rig-dir", required=True)
    p.add_argument("--rig-work", required=True, help="the rig's work directory (venvs)")
    p.add_argument("--runs", required=True)
    p.add_argument("--logs", required=True)
    p.add_argument("--deadline-sec", type=float, default=6600)
    p.add_argument("--python", help="interpreter of the step (default the rig's NEL venv)")
    p.add_argument("--phase", choices=("judge", "work"), default="judge", help="the broker's sandbox grant")
    p.add_argument("step", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_rig_job)

    p = sub.add_parser("web-rig")
    p.add_argument("--phase", nargs="+", choices=WEB_PHASES, required=True)
    p.add_argument("--ids", nargs="*", help=f"instance ids (default {' '.join(WEB_IDS)})")
    p.add_argument("--out", required=True)
    p.add_argument("--assets", default=str(TASK_ROOT / "tests/assets"))
    p.add_argument("--tools", default=str(TASK_ROOT / "environment/tools"), help="the directory holding d153nel")
    p.add_argument("--rig-dir", required=True, help="setup/m1 of the rig (WP17)")
    p.add_argument("--layers-dir", required=True)
    p.add_argument("--mirror-dir", required=True)
    p.add_argument("--web-replay-src", default=str(WEB_DEST), help="the directory holding webreplayd.py")
    p.add_argument("--web-replay-dir", help="replay: the assembled replay directory")
    p.add_argument("--concurrency", type=int, default=4)
    p.set_defaults(func=cmd_web_rig)

    p = sub.add_parser("web-assemble")
    p.add_argument("--record", required=True, help="the OUT of web-rig --phase online record")
    p.add_argument("--dest", default=str(WEB_DEST))
    p.add_argument("--tools", default=str(TASK_ROOT / "environment/tools"))
    p.add_argument("--ids", nargs="*")
    p.set_defaults(func=cmd_web_assemble)

    p = sub.add_parser("envcheck")
    p.add_argument("--plan", required=True)
    p.add_argument("--lock", default=lock_default)
    p.add_argument("--mirror", required=True)
    p.add_argument("--tasks", default=tasks_default)
    p.add_argument("--work", required=True)
    p.add_argument("--uv", required=True)
    p.add_argument("--uv-task", required=True)
    p.add_argument("--sif", required=True)
    p.add_argument("--d153nel", default=str(TASK_ROOT / "environment/tools/d153nel"))
    p.set_defaults(func=cmd_envcheck)

    p = sub.add_parser("envcheck-inside")
    p.add_argument("--spec", required=True)
    p.set_defaults(func=cmd_envcheck_inside)

    p = sub.add_parser("rig-submit")
    p.add_argument("--site", help="the rig site file (default D153_M1_SITE)")
    p.add_argument("--logs", required=True)
    p.add_argument("--name", default="d153-wp5")
    p.add_argument("--time")
    p.add_argument("--test-only", action="store_true")
    p.add_argument("--after", help="start after this job ends (afterany)")
    p.add_argument("job_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_rig_submit)

    p = sub.add_parser("sample")
    p.add_argument("--lock", default=lock_default)
    p.add_argument("--splits", default=splits_default)
    p.add_argument("--exclude-from", nargs="*")
    p.add_argument("--exclude", nargs="*")
    p.add_argument("--n", type=int, default=30)
    p.add_argument("--seed", default="d153-wp5")
    p.add_argument("--out")
    p.set_defaults(func=cmd_sample)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
