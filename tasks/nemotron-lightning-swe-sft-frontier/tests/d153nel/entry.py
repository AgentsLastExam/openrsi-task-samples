#!/usr/bin/env python3
"""NeMo Evaluator process entry of one d153 shard (DESIGN_v3 2.5).

    /opt/venvs/nel/bin/python <d153nel>/entry.py eval run <config.yaml> [--resume]

Steps, in this process:

1. load the ``d153nel`` package from this directory by its file location
   and drop the script's own directory from ``sys.path``, so neither the
   library's modules nor the other files beside it (``/tests`` or
   ``environment/tools``) become top level module names;
2. ``register.install(<d153nel>/nel-pins.json)``: hash every pinned NeMo
   Evaluator, Harbor and recipe file, refuse to start on drift, then
   install hooks H1 to H4;
3. accept only a config written by ``configgen`` for the same pins (its
   ``_d153`` block) that runs the local executor, because only the local
   executor runs the evaluation in this process, where the hooks are
   installed (``nemo_evaluator/executors/local_executor.py``);
4. change to the ``gym/`` directory so the recipe's Gym relative
   ``instruction_template`` resolves unchanged;
5. call NeMo Evaluator's own CLI main with ``eval run <config> [--resume]``.

Any other argument is refused, and every failure exits nonzero.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PINS = HERE / "nel-pins.json"
GYM = HERE / "gym"
USAGE = "usage: entry.py eval run <config.yaml> [--resume]"


def parse_args(argv: list[str]) -> tuple[Path, bool]:
    if len(argv) < 3 or argv[0] != "eval" or argv[1] != "run":
        raise SystemExit(USAGE)
    config, rest = argv[2], argv[3:]
    if config.startswith("-") or any(arg != "--resume" for arg in rest) or len(rest) > 1:
        raise SystemExit(USAGE)
    path = Path(config).resolve()
    if not path.is_file():
        raise SystemExit(f"entry: config file not found: {path}")
    return path, bool(rest)


def check_config(path: Path, pins_sha256: str | None = None) -> dict:
    """Refuse a config that configgen did not write for these pins, or one
    that would leave this process (only the local executor runs the hooks)."""
    import yaml

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit("entry: the config is not a mapping")
    provenance = raw.get("_d153")
    if not isinstance(provenance, dict) or provenance.get("generator") != "d153nel.configgen":
        raise SystemExit("entry: refusing a config that configgen did not write (no _d153 block)")
    if pins_sha256 is not None and provenance.get("pins_sha256") != pins_sha256:
        raise SystemExit("entry: the config was generated for other pins than the installed nel-pins.json")
    cluster = raw.get("cluster") or {}
    if cluster.get("type", "local") != "local":
        raise SystemExit(f"entry: refusing cluster type {cluster.get('type')!r}; only the local executor runs the hooks")
    benches = raw.get("benchmarks") or []
    if len(benches) != 1 or (benches[0].get("sandbox") or {}).get("type") != "docker":
        raise SystemExit("entry: the config must hold one benchmark with the d153 docker sandbox block")
    return provenance


def load_package() -> str:
    """Import ``d153nel`` from this directory without adding any directory
    to ``sys.path``; refuse a different package already loaded under the name."""
    name = HERE.name
    sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != HERE]
    existing = sys.modules.get(name)
    if existing is not None:
        paths = [Path(p).resolve() for p in getattr(existing, "__path__", [])]
        if paths != [HERE]:
            raise SystemExit(f"entry: another {name} package is loaded from {paths}")
        return name
    spec = importlib.util.spec_from_file_location(name, HERE / "__init__.py", submodule_search_locations=[str(HERE)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return name


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    config, resume = parse_args(args)
    package = load_package()
    register = importlib.import_module(f"{package}.register")
    report = register.install(PINS)
    check_config(config, report["pins_sha256"])
    os.chdir(GYM)
    from nemo_evaluator.cli.main import cli

    nel_args = ["eval", "run", str(config)] + (["--resume"] if resume else [])
    return cli.main(args=nel_args, prog_name="nel", standalone_mode=True)


if __name__ == "__main__":
    sys.exit(main())
