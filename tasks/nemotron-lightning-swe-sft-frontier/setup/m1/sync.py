#!/usr/bin/env python3
"""Copy the rig and its pinned source trees from the laptop to the cluster
work directory (M1 rig). Runs on the laptop; uses ssh and rsync only.

Copies:
* ``setup/m1`` (this directory, including the uncommitted ``site.env``)
  to ``<work>/repo/setup/m1``;
* the harness tree at the pinned commit (``git archive`` of
  ``D153_M1_HARNESS_SRC`` when it is a git checkout, else the repo's own
  ``RSI-Harness`` directory) to ``<work>/src/harness``;
* the Gym recipe layout (``D153_M1_GYM_SRC``, else
  ``environment/tools/d153nel/gym``) to ``<work>/src/gym``;
* NeMo Evaluator at the pinned commit when ``D153_M1_NEL_SRC`` is a git
  checkout (otherwise ``bootstrap.py`` clones it on the cluster);
* the OpenHands runtime pins (``D153_M1_OH_PINS``, else
  ``environment/locks/oh-runtime.lock``) to ``<work>/src/oh-runtime.pins``;
* the branch files the full path trials read (``TASK_FILES``: the d153nel
  library, ``layers.json``, the locks and the benchmark assets) to the same
  task root relative paths below ``<work>/repo``;
* when ``D153_M1_LITELLM_MAP_SRC`` names it, litellm's model cost map at the
  cutoff (T7) to ``litellm-map-at-T.json`` in the rig data directory
  (``D153_M1_RIGDATA``, default ``<work>/rigdata``).
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import HERE, PINS, TASK_ROOT, load_site, log, require  # noqa: E402


def run(argv, **kwargs):
    log("$ " + " ".join(shlex.quote(str(a)) for a in argv))
    return subprocess.run(argv, check=True, **kwargs)


def remote(host, command):
    return run(["ssh", "-o", "BatchMode=yes", host, command])


def archive_to(host, repo: Path, commit: str, dest: str):
    remote(host, f"rm -rf {shlex.quote(dest)}.new && mkdir -p {shlex.quote(dest)}.new")
    archive = subprocess.Popen(["git", "-C", str(repo), "archive", "--format=tar", commit], stdout=subprocess.PIPE)
    log(f"$ git -C {repo} archive {commit} | ssh {host} tar -x -C {dest}.new")
    subprocess.run(
        ["ssh", "-o", "BatchMode=yes", host, f"tar -x -C {shlex.quote(dest)}.new"],
        stdin=archive.stdout, check=True,
    )
    if archive.wait() != 0:
        raise SystemExit(f"git archive {commit} failed in {repo}")
    remote(host, f"rm -rf {shlex.quote(dest)} && mv {shlex.quote(dest)}.new {shlex.quote(dest)}")


TASK_FILES = (
    "environment/tools/d153nel",
    "environment/runtime/layers.json",
    "environment/locks/verify-mirror.lock",
    "environment/locks/oh-runtime.lock",
    "tests/assets/images.json",
    "tests/assets/splits.json",
    "tests/assets/network-grade.json",
    "tests/assets/network-grade-allowed.json",
    "tests/assets/harbor",
)


def sync_task_files(host: str, work: str) -> None:
    """The branch files of ``TASK_FILES`` at their task root relative paths."""
    missing = [rel for rel in TASK_FILES if not (TASK_ROOT / rel).exists()]
    if missing:
        raise SystemExit(f"task files missing in the tree: {missing}")
    run(["rsync", "-a", "-R", "--delete", "--exclude", "__pycache__", "--exclude", "*.pyc",
         *[f"./{rel}" for rel in TASK_FILES], f"{host}:{work}/repo/"], cwd=str(TASK_ROOT))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--code-only", action="store_true", help="only setup/m1")
    args = parser.parse_args(argv)
    site = load_site()
    host = require(site, "D153_M1_SSH_HOST")
    work = require(site, "D153_M1_WORKDIR")
    remote(host, f"mkdir -p {shlex.quote(work)}/repo/setup {shlex.quote(work)}/src && chmod 700 {shlex.quote(work)}")
    run(["rsync", "-a", "--delete", "--exclude", "__pycache__", "--exclude", "*.pyc",
         "--exclude", "site.env", f"{HERE}/", f"{host}:{work}/repo/setup/m1/"])
    # The site file goes beside the rig on the cluster only (keep it mode 600).
    site_file = Path(os.environ.get("D153_M1_SITE") or HERE / "site.env")
    if site_file.is_file():
        run(["rsync", "-a", str(site_file), f"{host}:{work}/repo/setup/m1/site.env"])
    sync_task_files(host, work)
    litellm_map = site.get("D153_M1_LITELLM_MAP_SRC")
    if litellm_map:
        rigdata = site.get("D153_M1_RIGDATA") or f"{work}/rigdata"
        remote(host, f"mkdir -p {shlex.quote(rigdata)}")
        run(["rsync", "-a", litellm_map, f"{host}:{rigdata}/litellm-map-at-T.json"])
    if args.code_only:
        return 0
    harness = Path(site.get("D153_M1_HARNESS_SRC") or TASK_ROOT.parent / "RSI-Harness")
    if (harness / ".git").exists():
        archive_to(host, harness, PINS["harness"]["commit"], f"{work}/src/harness")
    else:
        run(["rsync", "-a", "--delete", f"{harness}/", f"{host}:{work}/src/harness/"])
    gym = Path(site.get("D153_M1_GYM_SRC") or TASK_ROOT / "environment/tools/d153nel/gym")
    if not gym.is_dir():
        raise SystemExit(f"Gym recipe layout not found: {gym}")
    run(["rsync", "-a", "-m", "--delete", "--include", "*/",
         "--include", "nemotron_recipes/lightning-3.5/instruct/nemo-evaluator/**",
         "--exclude", "*", f"{gym}/", f"{host}:{work}/src/gym/"])
    nel = site.get("D153_M1_NEL_SRC")
    if nel and (Path(nel) / ".git").exists():
        archive_to(host, Path(nel), PINS["nel"]["commit"], f"{work}/src/nel")
    pins = Path(site.get("D153_M1_OH_PINS") or TASK_ROOT / "environment/locks/oh-runtime.lock")
    if pins.is_file():
        run(["rsync", "-a", str(pins), f"{host}:{work}/src/oh-runtime.pins"])
    else:
        log(f"no OpenHands pins at {pins}; the recording installs float")
    return 0


if __name__ == "__main__":
    sys.exit(main())
