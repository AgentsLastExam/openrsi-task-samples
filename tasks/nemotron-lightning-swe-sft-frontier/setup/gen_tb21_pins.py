#!/usr/bin/env python3
"""Write or check ``tests/assets/tb21-pins.json`` (V3_PLAN.md, Judge design
item 2; WP-v3-5): the pins ``tests/tbrun.py`` checks before the Judge's
Terminal-Bench 2.1 phase runs any trial.

* ``harbor``: Harbor 0.23.0's package files, as the digest of sorted
  ``path<TAB>sha256`` lines over the files below ``harbor/`` that the
  pinned wheel's ``RECORD`` lists (the wheel of ``environment/rl/rl-pins.json``
  ``aes_venv.harbor``, checked by its sha256); an installed copy gives the
  same digest over its files without bytecode.
* ``autoenvscaling``: the sha256 of every AutoEnvScaling file of the
  Judge's agent path (``PiAgent``, ``agent_config`` and what they import),
  read from the vendored archive of ``720d5d9``
  (``environment/rl/autoenvscaling.tar.gz``; the d153 patch does not touch
  them).
* ``environment``: the sha256 of the Judge's copy of the d153 environment
  (``tests/tbenv/d153rl``), which must equal Work's
  (``environment/tools/rl/d153rl``) byte for byte.
* ``sandbox_python``: the bundled CPython 3.11 of ``environment/bootstrap.json``
  that relayd runs on in an image without ``/opt/miniconda3/bin/python3.11``.

Usage::

    python3 setup/gen_tb21_pins.py --harbor-wheel harbor-0.23.0-py3-none-any.whl   # write
    python3 setup/gen_tb21_pins.py --check [--harbor-wheel WHEEL]                   # check

Without a wheel, ``--check`` checks everything but the Harbor digest, which it
takes from the file. Exit 0 when the file matches, 1 otherwise, 2 on a usage
error.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import sys
import tarfile
import zipfile
from pathlib import Path

TASK = Path(__file__).resolve().parents[1]
TESTS = TASK / "tests"
ENV = TASK / "environment"
TARGET = TESTS / "assets" / "tb21-pins.json"
AES_FILES = (
    "autoenvscaling/__init__.py",
    "autoenvscaling/evals/__init__.py",
    "autoenvscaling/evals/endpoint.py",
    "autoenvscaling/evals/harbor_results.py",
    "autoenvscaling/evals/pi_agent.py",
    "autoenvscaling/evals/scoring.py",
    "autoenvscaling/evals/terminal_bench.py",
)


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = keep
    return module


def harbor_pin(wheel: Path, rl_pins: dict) -> dict:
    want = rl_pins["aes_venv"]["harbor"]
    data = wheel.read_bytes()
    if hashlib.sha256(data).hexdigest() != want["sha256"]:
        raise SystemExit(f"{wheel.name} is not the pinned Harbor wheel ({want['sha256'][:12]})")
    tbrun = _load("d153_tbrun_pins", TESTS / "tbrun.py")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        record = archive.read(f"harbor-{want['version']}.dist-info/RECORD").decode()
    digest, count = tbrun.record_lines(record)
    return {"version": want["version"], "wheel_sha256": want["sha256"], "files_sha256": digest, "files": count}


def aes_pin(rl_pins: dict) -> dict:
    pin = rl_pins["autoenvscaling"]
    archive_path = ENV / "rl" / pin["archive"]
    if hashlib.sha256(archive_path.read_bytes()).hexdigest() != pin["sha256"]:
        raise SystemExit("environment/rl/autoenvscaling.tar.gz differs from rl-pins.json")
    files = {}
    with tarfile.open(archive_path) as archive:
        for rel in AES_FILES:
            stream = archive.extractfile(f"autoenvscaling/{rel}")
            if stream is None:
                raise SystemExit(f"{rel} is not a file of the vendored AutoEnvScaling archive")
            files[rel] = hashlib.sha256(stream.read()).hexdigest()
    return {"commit": pin["commit"], "archive_sha256": pin["sha256"],
            "pi_agent": "autoenvscaling.evals.pi_agent:PiAgent",
            "agent_config": "autoenvscaling.evals.terminal_bench:agent_config", "files": files}


def environment_pin() -> dict:
    files = {}
    for name in ("__init__.py", "harbor_env.py", "modelrelay.py"):
        judge = (TESTS / "tbenv" / "d153rl" / name).read_bytes()
        work = (ENV / "tools" / "rl" / "d153rl" / name).read_bytes()
        if judge != work:
            raise SystemExit(f"tests/tbenv/d153rl/{name} differs from environment/tools/rl/d153rl/{name}")
        files[name] = hashlib.sha256(judge).hexdigest()
    return {"source": "environment/tools/rl/d153rl", "copy": "tests/tbenv/d153rl", "files": files}


def build(harbor: dict) -> dict:
    rl_pins = json.loads((ENV / "rl" / "rl-pins.json").read_text())
    bootstrap = json.loads((ENV / "bootstrap.json").read_text())
    return {
        "format": 1,
        "about": "The pins tests/tbrun.py checks before the Judge's Terminal-Bench 2.1 phase runs a trial "
                 "(V3_PLAN.md, Judge design item 2): Harbor 0.23.0's package files (the pinned wheel's RECORD), "
                 "the AutoEnvScaling files of the agent path at 720d5d9, the Judge's copy of the d153 "
                 "environment and the relay's bundled CPython 3.11. Written by setup/gen_tb21_pins.py.",
        "harbor": harbor,
        "autoenvscaling": aes_pin(rl_pins),
        "environment": environment_pin(),
        "sandbox_python": bootstrap["sandbox_python"],
    }


def encode(data: dict) -> bytes:
    return (json.dumps(data, indent=1) + "\n").encode()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--harbor-wheel", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    rl_pins = json.loads((ENV / "rl" / "rl-pins.json").read_text())
    if args.harbor_wheel:
        harbor = harbor_pin(args.harbor_wheel, rl_pins)
    elif args.check and TARGET.is_file():
        harbor = json.loads(TARGET.read_text())["harbor"]
    else:
        print("writing the pins needs --harbor-wheel", file=sys.stderr)
        return 2
    encoded = encode(build(harbor))
    if args.check:
        same = TARGET.is_file() and TARGET.read_bytes() == encoded
        print(json.dumps({"status": "match" if same else "differs", "harbor_checked": bool(args.harbor_wheel)}))
        return 0 if same else 1
    TARGET.write_bytes(encoded)
    print(json.dumps({"status": "written", "harbor_files": harbor["files"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
