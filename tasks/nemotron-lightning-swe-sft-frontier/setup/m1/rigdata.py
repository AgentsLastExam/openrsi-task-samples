#!/usr/bin/env python3
"""Rig data for the full path trials (M1 rig, standard library only).

The d153 backend reads two artifact directories that are too large for git
and live on operator storage (DESIGN_v3 13.3 item 2, I14):

* ``layers_dir`` (WP4): ``layers.json`` beside the layer artifacts it names
  (the uv installers and archives, the CPython archive, the psf wheels and
  ``l_agent.tar.gz``);
* ``mirror_dir`` (WP5): ``verify-mirror.lock`` beside ``files/``,
  ``ghraw/`` and, when present, ``python/``.

The rig builds both from the branch's own documents (the committed
``environment/runtime/layers.json`` and ``environment/locks/verify-mirror.lock``)
and the artifacts built by the owning work packages (site values
``D153_M1_LAYERS_SRC`` and ``D153_M1_MIRROR_SRC``): every layer artifact is
checked by size and sha256 against the committed ``layers.json`` before it
is linked in, and the mirror's files are checked against the committed lock
by ``pymirror`` itself whenever an instance archive is built. Nothing is
copied out of the source directories; the rig directories hold symbolic
links plus the two committed documents.

    python3 rigdata.py prepare      # prints the two directories as JSON
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import TASK_ROOT, load_site, log, require, sha256_file, write_json  # noqa: E402

LAYERS_JSON = TASK_ROOT / "environment" / "runtime" / "layers.json"
MIRROR_LOCK = TASK_ROOT / "environment" / "locks" / "verify-mirror.lock"
MIRROR_PARTS = ("files", "ghraw", "python")


class RigDataError(RuntimeError):
    pass


def layer_artifacts(doc: dict) -> dict[str, dict]:
    """Every artifact any layer names, by name (identical entries merge)."""
    found: dict[str, dict] = {}
    for layer in doc.get("layers", []):
        for item in layer.get("artifacts", []):
            known = found.setdefault(item["name"], item)
            if (known["sha256"], known["size"]) != (item["sha256"], item["size"]):
                raise RigDataError(f"layers.json names {item['name']} with two different digests")
    return found


def _link(target: Path, link: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.exists():
        if link.is_symlink() and Path(os.readlink(link)) == target:
            return
        if link.is_dir() and not link.is_symlink():
            shutil.rmtree(link)
        else:
            link.unlink()
    link.symlink_to(target)


def prepare_layers(source: Path, dest: Path, layers_json: Path = LAYERS_JSON) -> dict:
    """``dest/layers.json`` (the committed bytes) and one link per artifact
    into ``source``, each checked by size and sha256 first."""
    doc = json.loads(layers_json.read_bytes())
    checked = {}
    for name, item in sorted(layer_artifacts(doc).items()):
        path = (source / name).resolve()
        if not path.is_file():
            raise RigDataError(f"layer artifact missing in the source directory: {name}")
        if path.stat().st_size != item["size"] or sha256_file(path) != item["sha256"]:
            raise RigDataError(f"layer artifact {name} differs from the committed layers.json")
        _link(path, dest / name)
        checked[name] = item["sha256"]
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(layers_json, dest / "layers.json")
    return {"dir": str(dest), "layers_json_sha256": sha256_file(dest / "layers.json"),
            "artifacts": checked}


def prepare_mirror(source: Path, dest: Path, lock: Path = MIRROR_LOCK) -> dict:
    """``dest/verify-mirror.lock`` (the committed bytes) and links to the
    source's ``files``, ``ghraw`` and ``python`` directories; ``pymirror``
    checks every file it serves against that lock."""
    dest.mkdir(parents=True, exist_ok=True)
    parts = {}
    for part in MIRROR_PARTS:
        target = (source / part).resolve()
        if target.is_dir():
            _link(target, dest / part)
            parts[part] = sum(1 for p in target.rglob("*") if p.is_file())
        elif part != "python":
            raise RigDataError(f"mirror source has no {part}/ directory")
    shutil.copyfile(lock, dest / "verify-mirror.lock")
    return {"dir": str(dest), "lock_sha256": sha256_file(dest / "verify-mirror.lock"), "parts": parts}


def rig_dirs(site: dict | None = None) -> dict[str, Path]:
    site = load_site() if site is None else site
    work = Path(require(site, "D153_M1_WORKDIR"))
    base = Path(site.get("D153_M1_RIGDATA") or work / "rigdata")
    return {"base": base, "layers": base / "layers", "mirror": base / "mirror",
            "mirror_work": base / "mirror-work", "litellm_map": base / "litellm-map-at-T.json"}


def prepare(site: dict | None = None) -> dict:
    site = load_site() if site is None else site
    dirs = rig_dirs(site)
    report = {
        "layers": prepare_layers(Path(require(site, "D153_M1_LAYERS_SRC")), dirs["layers"]),
        "mirror": prepare_mirror(Path(require(site, "D153_M1_MIRROR_SRC")), dirs["mirror"]),
    }
    dirs["mirror_work"].mkdir(parents=True, exist_ok=True)
    write_json(dirs["base"] / "rigdata.json", report)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("prepare",))
    parser.parse_args(argv)
    report = prepare()
    log(f"rig data ready: layers {len(report['layers']['artifacts'])} artifacts, mirror {report['mirror']['parts']}")
    print(json.dumps({k: v["dir"] for k, v in report.items()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
