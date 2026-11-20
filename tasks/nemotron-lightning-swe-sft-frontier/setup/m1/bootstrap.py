#!/usr/bin/env python3
"""Prepare the cluster work directory for the M1 rig (login node, light).

Everything lands below ``D153_M1_WORKDIR``; nothing else is touched:

* ``bin/uv``: uv at the pinned version (sha256 checked);
* ``dl/``: the Harbor 0.3.0 wheel, the uv 0.7.13 archive and its installer
  script (each sha256 checked) for the rig's L_task stand in;
* ``src/nel``: NeMo Evaluator at the pinned commit (cloned unless
  ``sync.py`` copied it);
* ``venv/harness``: the harness at the commit of ``pins.json`` (the bundled
  one) with the ``e2b`` extra, from its
  own ``uv.lock`` (``uv sync --frozen --extra e2b --no-dev``);
* ``venv/nel``: NeMo Evaluator with the Harbor 0.3.0 wheel, dependencies
  resolved with ``--exclude-newer`` at the cutoff T (as the design's Judge
  venv; WP10 owns the real lock);
* ``dl/verify-mirror``: the rig's stand in for the WP5 verify mirror (the
  parser closure of the SWE-bench Verified ``test.sh`` for Python 3.11 and
  the build tools for the testbed Python, resolved at T) with a PEP 503
  index.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import PINS, load_site, log, require, sha256_file, write_json  # noqa: E402


def run(argv, **kwargs):
    log("$ " + " ".join(str(a) for a in argv))
    return subprocess.run([str(a) for a in argv], check=True, **kwargs)


def fetch(url: str, dest: Path, sha256: str | None) -> Path:
    if dest.exists() and (sha256 is None or sha256_file(dest) == sha256):
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    log(f"download {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "curl/8.0 (d153-m1-rig)"})
    with urllib.request.urlopen(request, timeout=120) as response, open(tmp, "wb") as out:
        shutil.copyfileobj(response, out)
    got = sha256_file(tmp)
    if sha256 is not None and got != sha256:
        tmp.unlink()
        raise SystemExit(f"sha256 mismatch for {url}: {got} != {sha256}")
    os.replace(tmp, dest)
    return dest


def ensure_uv(work: Path) -> Path:
    pin = PINS["uv_host"]
    archive = fetch(pin["url"], work / "dl" / f"uv-{pin['version']}-x86_64.tar.gz", pin["sha256"])
    uv = work / "bin" / "uv"
    if not uv.exists():
        uv.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive) as tar:
            member = tar.getmember("uv-x86_64-unknown-linux-gnu/uv")
            with tar.extractfile(member) as source, open(uv, "wb") as out:
                shutil.copyfileobj(source, out)
        uv.chmod(0o755)
    return uv


def ensure_downloads(work: Path) -> dict:
    harbor = PINS["harbor_wheel"]
    wheel = fetch(harbor["url"], work / "dl" / "harbor-0.3.0-py3-none-any.whl", harbor["sha256"])
    task = PINS["uv_task"]
    l_task = work / "dl" / "l_task"
    fetch(task["url"], l_task / "uv-x86_64-unknown-linux-gnu.tar.gz", task["sha256"])
    installer = fetch(task["installer_url"], l_task / "uv-installer-0.7.13.sh", task["installer_sha256"])
    return {"harbor_wheel": str(wheel), "l_task": str(l_task), "installer": str(installer)}


def ensure_nel(work: Path) -> Path:
    src = work / "src" / "nel"
    commit = PINS["nel"]["commit"]
    if (src / "pyproject.toml").exists():
        return src
    clone = work / "src" / "nel.git"
    if not clone.exists():
        run(["git", "clone", "--filter=blob:none", "--no-checkout", PINS["nel"]["repo"], clone])
    run(["git", "-C", clone, "fetch", "origin", commit])
    src.mkdir(parents=True, exist_ok=True)
    archive = subprocess.Popen(["git", "-C", str(clone), "archive", commit], stdout=subprocess.PIPE)
    run(["tar", "-x", "-C", src], stdin=archive.stdout)
    if archive.wait() != 0:
        raise SystemExit("git archive of NeMo Evaluator failed")
    return src


def ensure_venvs(work: Path, uv: Path, python: str, downloads: dict) -> dict:
    env = dict(os.environ, UV_CACHE_DIR=str(work / "cache" / "uv"), UV_PYTHON_DOWNLOADS="never")
    harness = work / "src" / "harness"
    venv_h = work / "venv" / "harness"
    if not (venv_h / "bin" / "python").exists():
        run([uv, "sync", "--frozen", "--extra", "e2b", "--no-dev", "--python", python,
             "--project", harness], env=dict(env, UV_PROJECT_ENVIRONMENT=str(venv_h)))
    venv_n = work / "venv" / "nel"
    if not (venv_n / "bin" / "python").exists():
        run([uv, "venv", "--python", python, venv_n], env=env)
        run([uv, "pip", "install", "--python", venv_n / "bin" / "python",
             "--exclude-newer", PINS["cutoff_T"],
             f"{work / 'src' / 'nel'}[harbor]", downloads["harbor_wheel"]], env=env)
    freeze_h = subprocess.run([uv, "pip", "freeze", "--python", venv_h / "bin" / "python"],
                              env=env, capture_output=True, text=True, check=True).stdout
    freeze_n = subprocess.run([uv, "pip", "freeze", "--python", venv_n / "bin" / "python"],
                              env=env, capture_output=True, text=True, check=True).stdout
    (work / "venv" / "harness.freeze.txt").write_text(freeze_h)
    (work / "venv" / "nel.freeze.txt").write_text(freeze_n)
    return {"harness": str(venv_h), "nel": str(venv_n),
            "harness_e2b": [l for l in freeze_h.splitlines() if l.startswith("e2b==")],
            "nel_harbor": [l for l in freeze_n.splitlines() if l.lower().startswith(("harbor", "litellm", "nemo"))]}


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def ensure_verify_mirror(work: Path, uv: Path, python: str) -> dict:
    """Rig stand in for the WP5 mirror; files from PyPI, resolved at T."""
    spec = PINS["verify_mirror"]
    root = work / "dl" / "verify-mirror"
    files = root / "files"
    files.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, UV_CACHE_DIR=str(work / "cache" / "uv"), UV_PYTHON_DOWNLOADS="never")
    pip_venv = work / "venv" / "mirror-tool"
    if not (pip_venv / "bin" / "python").exists():
        run([uv, "venv", "--python", python, "--seed", pip_venv], env=env)
    report = {}
    for label, reqs, pyver in (
        ("parser", spec["parser_requirements"], spec["parser_python"]),
        ("build", spec["build_requirements"], spec["build_python"]),
    ):
        lock = root / f"{label}.lock.txt"
        if not lock.exists():
            try:
                run([uv, "pip", "compile", "-", "--python-version", pyver,
                     "--python-platform", "x86_64-manylinux_2_17", "--exclude-newer", PINS["cutoff_T"],
                     "--no-header", "--no-annotate", "-o", lock],
                    env=env, input="\n".join(reqs).encode())
            except subprocess.CalledProcessError:
                # uv does not resolve for very old interpreters: let pip pick
                # the newest files whose Requires-Python admits the target.
                log(f"uv cannot resolve for Python {pyver}; pip resolves {reqs} instead")
                lock.write_text("\n".join(reqs) + "\n")
        run([pip_venv / "bin" / "python", "-m", "pip", "download", "--no-deps", "--dest", files,
             "--python-version", pyver, "--platform", "manylinux2014_x86_64",
             "--platform", "manylinux_2_17_x86_64", "--platform", "manylinux_2_28_x86_64",
             "--platform", "linux_x86_64", "--platform", "any",
             "--only-binary=:all:", "-r", lock], env=env)
        report[label] = lock.read_text().split()
    simple = root / "simple"
    if simple.exists():
        shutil.rmtree(simple)
    projects: dict[str, list[Path]] = {}
    for path in sorted(files.iterdir()):
        name = path.name
        if name.endswith(".whl"):
            project = name.split("-")[0]
        elif name.endswith((".tar.gz", ".zip")):
            project = name.rsplit("-", 1)[0]
        else:
            continue
        projects.setdefault(_normalize(project), []).append(path)
    simple.mkdir()
    index = ["<!DOCTYPE html><html><body>"]
    for project, paths in sorted(projects.items()):
        (simple / project).mkdir()
        links = []
        for path in paths:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            links.append(f'<a href="../../files/{html.escape(path.name)}#sha256={digest}">{html.escape(path.name)}</a><br/>')
        (simple / project / "index.html").write_text(
            "<!DOCTYPE html><html><body>" + "".join(links) + "</body></html>\n")
        index.append(f'<a href="{project}/">{project}</a><br/>')
    (simple / "index.html").write_text("".join(index) + "</body></html>\n")
    manifest = {path.name: sha256_file(path) for path in sorted(files.iterdir())}
    write_json(root / "manifest.json", {"files": manifest, "locks": report, "cutoff_T": PINS["cutoff_T"]})
    return {"files": len(manifest), "bytes": sum(p.stat().st_size for p in files.iterdir())}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--python", default=shutil.which("python3.12") or "python3")
    parser.add_argument("--skip-mirror", action="store_true")
    args = parser.parse_args(argv)
    site = load_site()
    work = Path(require(site, "D153_M1_WORKDIR"))
    for sub in ("bin", "dl", "src", "runs", "logs", "venv", "cache"):
        (work / sub).mkdir(parents=True, exist_ok=True)
    uv = ensure_uv(work)
    downloads = ensure_downloads(work)
    ensure_nel(work)
    venvs = ensure_venvs(work, uv, args.python, downloads)
    mirror = None if args.skip_mirror else ensure_verify_mirror(work, uv, args.python)
    state = {"uv": str(uv), "downloads": downloads, "venvs": venvs, "mirror": mirror}
    write_json(work / "bootstrap.json", state)
    print(json.dumps(state, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
