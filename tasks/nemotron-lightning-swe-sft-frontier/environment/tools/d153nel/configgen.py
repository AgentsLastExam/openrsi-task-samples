#!/usr/bin/env python3
"""NeMo Evaluator config of one d153 shard (interface I7, DESIGN_v3 2.5).

``make_config(benchmark, dataset, repeats, shard, output_dir, served_name)``
starts from the bytes of the Gym recipe copy under ``gym/`` (checked against
``nel-pins.json``) and changes only these keys:

* ``services.nemotron.url``: the local engine, ``http://127.0.0.1:8000/v1/chat/completions``;
* ``services.nemotron.model``: the served name;
* ``services.nemotron.api_key``: a fixed placeholder (not a secret; the
  engine runs without an API key);
* ``services.nemotron.proxy.interceptors``: the recipe's list plus one
  entry ``d153_ledger_tag`` at the end;
* ``benchmarks[0]``: the playbook is inlined with NeMo Evaluator's own
  playbook resolution (a sandbox type override on top of a playbook does not
  validate), then ``name`` becomes the dataset's NeMo Evaluator name,
  ``repeats`` the requested count and ``sandbox`` a ``docker`` block with
  the recipe's concurrency, the playbook's ``stateful`` value, 4 CPUs and
  8 GiB, which hook H1 turns into the d153 sandbox backend;
* ``output.dir``: the absolute output directory.

The recipe's ``defaults`` base file is referenced by its absolute path in the
same Gym layout, so NeMo Evaluator's own composer resolves the system prompt
from the identical bytes. A top level ``_d153`` block records provenance;
NeMo Evaluator strips underscore keys before validation. Shards run with the
``gym/`` directory as working directory (``entry.py`` changes to it) so the
recipe's Gym relative ``instruction_template`` resolves unchanged.

Run it with the NeMo Evaluator venv's Python (it uses PyYAML and NeMo
Evaluator's playbook resolution):

    python configgen.py --benchmark swe --dataset heldout --repeats 1 --shard 0 --output-dir DIR
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib
import importlib.util
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
GYM = HERE / "gym"
RECIPE_DIR = "nemotron_recipes/lightning-3.5/instruct/nemo-evaluator"
SERVICE = "nemotron"
MODEL_URL = "http://127.0.0.1:8000/v1/chat/completions"
SERVED_NAME = "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16"
API_KEY_PLACEHOLDER = "d153-placeholder-key"
LEDGER_TAG = "d153_ledger_tag"
DOCKER_CPUS = 4.0
DOCKER_MEMORY = "8g"
CONFIG_NAME = "d153-nel-config.yaml"
SHARED_SANDBOX_KEYS = ("capture_cmd", "verify_timeout", "stateful", "scrub_git_history")

BENCHMARKS = {
    "swe": {
        "recipe": f"{RECIPE_DIR}/swebench-verified.yaml",
        "playbook": "swebench_verified",
        "datasets": {
            "full": "harbor://swebench-verified@1.0",
            "heldout": "harbor://swebench-verified-heldout@1.0",
            "mini": "harbor://swebench-verified-mini@1.0",
        },
    },
    "tb": {
        "recipe": f"{RECIPE_DIR}/terminal-bench-2.1.yaml",
        "playbook": "terminal_bench_2_1",
        "datasets": {"tb21": "harbor://terminal-bench/terminal-bench-2-1"},
    },
}

# Resolved config paths that may differ from the recipe plus playbook
# resolution (DESIGN_v3 2.5); the WP1 test compares everything else.
ALLOWED_DIFFERENCES = (
    ("services", SERVICE, "url"),
    ("services", SERVICE, "model"),
    ("services", SERVICE, "api_key"),
    ("services", SERVICE, "proxy", "interceptors"),
    ("benchmarks", 0, "name"),
    ("benchmarks", 0, "repeats"),
    ("benchmarks", 0, "sandbox"),
    ("output", "dir"),
)


class ConfigError(ValueError):
    pass


def _package_module(name: str):
    """A sibling module; as a script, the package is loaded by file location
    (no directory is added to ``sys.path``)."""
    package = __package__ or ""
    if not package:
        package = HERE.name
        sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != HERE]
        if package not in sys.modules:
            spec = importlib.util.spec_from_file_location(package, HERE / "__init__.py",
                                                          submodule_search_locations=[str(HERE)])
            module = importlib.util.module_from_spec(spec)
            sys.modules[package] = module
            spec.loader.exec_module(module)
    return importlib.import_module(f"{package}.{name}")


def dataset_name(benchmark: str, dataset: str) -> str:
    """NeMo Evaluator benchmark name for a split key or a name itself."""
    if benchmark not in BENCHMARKS:
        raise ConfigError(f"unknown benchmark {benchmark!r}")
    table = BENCHMARKS[benchmark]["datasets"]
    if dataset in table:
        return table[dataset]
    if dataset in table.values():
        return dataset
    raise ConfigError(f"dataset {dataset!r} is not one of {sorted(table)} for {benchmark}")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_raw(benchmark: str, dataset: str, repeats: int, shard: int, output_dir: str | os.PathLike,
              served_name: str = SERVED_NAME, *, pins_path: str | os.PathLike | None = None) -> dict:
    """The generated config as a dict (before YAML), after the pin check."""
    import yaml

    register = _package_module("register")
    pins_path = Path(pins_path) if pins_path is not None else HERE / "nel-pins.json"
    report = register.verify_pins(pins_path)
    pins = register.load_pins(pins_path)
    import nemo_evaluator.config.eval_config as eval_config

    register._check_origin(eval_config, report["nel"]["root"])
    spec = BENCHMARKS.get(benchmark)
    if spec is None:
        raise ConfigError(f"unknown benchmark {benchmark!r}")
    name = dataset_name(benchmark, dataset)
    if not isinstance(repeats, int) or isinstance(repeats, bool) or repeats < 1:
        raise ConfigError(f"repeats must be a positive integer, got {repeats!r}")
    if not isinstance(shard, int) or isinstance(shard, bool) or shard < 0:
        raise ConfigError(f"shard must be a non negative integer, got {shard!r}")
    if not served_name:
        raise ConfigError("served_name is empty")

    recipe_path = GYM / spec["recipe"]
    recipe_bytes = recipe_path.read_bytes()
    if _sha256(recipe_bytes) != pins["gym"]["files"].get(spec["recipe"]):
        raise ConfigError(f"recipe {spec['recipe']} differs from its pin")
    playbook_rel = f"playbooks/{spec['playbook']}.yaml"
    playbook_path = Path(report["nel"]["root"]) / playbook_rel
    playbook_sha = _sha256(playbook_path.read_bytes())
    if playbook_sha != pins["nel"]["files"].get(playbook_rel):
        raise ConfigError(f"playbook {playbook_rel} differs from its pin")

    recipe = yaml.safe_load(recipe_bytes)
    if not isinstance(recipe, dict):
        raise ConfigError("recipe is not a mapping")
    cluster = recipe.get("cluster") or {}
    if cluster.get("type", "local") != "local":
        raise ConfigError(f"recipe cluster type {cluster.get('type')!r} is not local")
    services = recipe.get("services") or {}
    if list(services) != [SERVICE]:
        raise ConfigError(f"recipe services {list(services)} are not exactly [{SERVICE!r}]")
    benches = recipe.get("benchmarks") or []
    if len(benches) != 1 or benches[0].get("playbook") != spec["playbook"]:
        raise ConfigError("recipe must have one benchmark on its playbook")

    raw = copy.deepcopy(recipe)
    defaults = raw.get("defaults")
    if defaults is not None:
        rewritten = []
        for entry in defaults:
            if isinstance(entry, dict) and "_base_" in entry:
                base = (recipe_path.parent / entry["_base_"]).resolve()
                if not base.is_file() or GYM.resolve() not in base.parents:
                    raise ConfigError(f"recipe base {entry['_base_']!r} is not in the Gym layout")
                entry = {**entry, "_base_": str(base)}
            rewritten.append(entry)
        raw["defaults"] = rewritten

    service = raw["services"][SERVICE]
    service["url"] = MODEL_URL
    service["model"] = served_name
    service["api_key"] = API_KEY_PLACEHOLDER
    proxy = service.get("proxy") or {}
    interceptors = list(proxy.get("interceptors") or [])
    if not interceptors or any(isinstance(i, dict) and i.get("name") == LEDGER_TAG for i in interceptors):
        raise ConfigError("recipe interceptor list is empty or already names the ledger tag")
    proxy["interceptors"] = interceptors + [{"name": LEDGER_TAG}]
    service["proxy"] = proxy

    entry = eval_config._resolve_playbooks({"benchmarks": [copy.deepcopy(benches[0])]})["benchmarks"][0]
    merged_sandbox = entry.get("sandbox") or {}
    if "concurrency" not in merged_sandbox:
        raise ConfigError("recipe plus playbook names no sandbox concurrency")
    docker = {"type": "docker", "concurrency": merged_sandbox["concurrency"],
              "cpus": DOCKER_CPUS, "memory": DOCKER_MEMORY,
              "stateful": bool(merged_sandbox.get("stateful", False))}
    for key in SHARED_SANDBOX_KEYS:
        if key in merged_sandbox and key != "stateful":
            docker[key] = merged_sandbox[key]
    entry["name"] = name
    entry["repeats"] = repeats
    entry["sandbox"] = docker
    raw["benchmarks"] = [entry]
    raw.setdefault("output", {})["dir"] = str(Path(output_dir).resolve())

    provenance = {
        "format": 1,
        "generator": "d153nel.configgen",
        "benchmark": benchmark,
        "dataset": name,
        "repeats": repeats,
        "shard": shard,
        "served_name": served_name,
        "recipe": spec["recipe"],
        "recipe_sha256": _sha256(recipe_bytes),
        "playbook": playbook_rel,
        "playbook_sha256": playbook_sha,
        "pins_sha256": report["pins_sha256"],
        "gym_commit": pins["gym"]["commit"],
        "nel_commit": pins["nel"]["commit"],
    }
    return {"_d153": provenance, **raw}


def make_config(benchmark: str, dataset: str, repeats: int, shard: int, output_dir: str | os.PathLike,
                served_name: str = SERVED_NAME, *, out_path: str | os.PathLike | None = None,
                pins_path: str | os.PathLike | None = None) -> Path:
    """Write the shard config (YAML) and return its path."""
    import yaml

    raw = build_raw(benchmark, dataset, repeats, shard, output_dir, served_name, pins_path=pins_path)
    path = Path(out_path) if out_path is not None else Path(output_dir) / CONFIG_NAME
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True, default_flow_style=False, width=1 << 20)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--benchmark", required=True, choices=sorted(BENCHMARKS))
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--repeats", required=True, type=int)
    parser.add_argument("--shard", required=True, type=int)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--served-name", default=SERVED_NAME)
    parser.add_argument("--out")
    args = parser.parse_args(argv)
    path = make_config(args.benchmark, args.dataset, args.repeats, args.shard, args.output_dir,
                       args.served_name, out_path=args.out)
    print(json.dumps({"config": str(path)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
