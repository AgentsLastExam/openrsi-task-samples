#!/usr/bin/env python3
"""Image pins of d153 (work package 9, interface I12).

Writes, relative to the task root:

  tests/assets/images.json          pins of the 500 SWE-bench Verified tasks and the 89 TB2.1 tasks
  environment/swebench/images.json  the same entries for the 50 mini tasks only (Work visible)
  environment/swebench/benchmark-images.json
                                    the keyed form of all 589 (Work visible): the sha256 of every
                                    image digest and repository path (tests/integrity.py
                                    benchmark_image_keys), so validate-candidate runs the Judge's
                                    benchmark image rule without the table
  images.manifest                   one `registry/name@sha256:<digest>` line per template image
  setup/image-users.json            with --users only: each pinned image config's User (WP-v3-7)

images.json maps a task name to

  {ref, index_digest, amd64_digest, env, workdir, kind, source_tag, template}

* kind is "swe" (500), "tb" (87) or "derived" (2: qemu-startup and
  qemu-alpine-ssh, which run from derived images with apt sources on
  archive.debian.org, decision 7).
* index_digest is the digest the tag resolves to on the registry (an OCI
  index for every SWE-bench image and 4 TB2.1 images, a single manifest for
  the other 85 TB2.1 images); amd64_digest is the linux/amd64 manifest;
  ref pins index_digest on mirror.gcr.io.  Two SWE-bench images share one
  amd64 manifest (499 distinct), while their index digests differ, so the
  refs and the templates are 500 distinct.  A derived entry's ref pins its
  digest on the public registry its record names (setup/qemu-derived.json).
* env and workdir are Env and WorkingDir of the image config.
* source_tag is the tag the task files name (Dockerfile FROM for SWE-bench,
  task.toml docker_image for TB2.1); the task files stay byte identical.
* template is the image's identity key: the template name the bundled
  RSI-Harness gives it under the E2B recipe, prefix d153 at 4 vCPU and 8192
  MiB (`template_name` of src/rsi_harness/runtime/sandbox_remote.py with
  the recipe and `template_shape` of sandbox_e2b.py, loaded from the files'
  own source); the image gate's deny list keys on it. It is null while a
  derived image is pending. On Daytona (decision 2 of V3_PLAN.md) the
  broker names each image's template in its memory only, from the same
  function with the shape (4 vCPU, 8 GiB, 10 GiB) and the recipe
  `RECIPE-us` of sandbox_daytona.py (`load_daytona_functions`); those
  names are never stored, and images.manifest states their model.
* a derived entry also carries "upstream" {ref, index_digest, amd64_digest}
  with the official pins.  Until setup/qemu_derive.py has pushed the derived
  images, ref, index_digest, amd64_digest and template are null and the
  backend must refuse those two tasks; env and workdir are the upstream
  config's (the derivation appends one layer that rewrites apt sources).
  Rerun with --derived FILE, FILE = {task: {ref, index_digest, amd64_digest,
  env, workdir}} (setup/qemu-derived.json, written by setup/qemu_derive.py),
  to fill them in; a later run without --derived keeps the filled pins.

The SWE-bench digests are the post rebuild ones (images built 2026-08-13 and
2026-08-16) of swebench_layers.csv; the TB2.1 digests are tb21_tasks.csv's.
Every digest is checked through saved registry bodies: the index body hashes
to index_digest and lists amd64_digest for linux/amd64, the amd64 manifest
hashes to amd64_digest, the config blob hashes to the manifest's config
digest.  Sources are named in the JSON file given with --sources (see
setup/gen_assets.py), with these keys:

  swe_layers_csv    swebench_layers.csv (per image and layer, 5000 rows)
  tb21_csv          tb21_tasks.csv (89 rows)
  swe_registry_dir  dir with mirror_manifests/<id>.index.json, <id>.amd64.json and configs/<id>.json
  tb_registry_dir   dir with <task>.amd64.json, <task>.config.json and, for an index, <task>.index.json

--users REPORT (the report of `setup/image_survey.py users`: anonymous
registry reads of every pinned amd64 manifest and its config blob, both
digest checked) writes setup/image-users.json, needing no sources: for each
pin, its amd64_digest, the config digest read and the config's User ("" when
unset), by digest only (no registry namespace). Every row must name the
pin's own ref and amd64_digest, be linux/amd64 and hold no ":" in its User
(the bundled remote backends of
RSI-Harness ede1e7c, since b30cbe3, refuse a user:group User); setup/static_check.py
checks the record against images.json. The record stays outside
images.json, so the Judge's protocol identity, the image gate's deny list
(which pins the sha256 of images.json) and Work's files keep their bytes.

Usage:
  python setup/gen_pins.py --sources SOURCES.json [--derived FILE]            write
  python setup/gen_pins.py --sources SOURCES.json [--derived FILE] --check    compare
  python setup/gen_pins.py --users REPORT [--check]                           the users record
"""

from __future__ import annotations

import argparse
import ast
import csv
import hashlib
import importlib.util
import json
import os
import sys
import tarfile
import tomllib
from pathlib import Path

TASK_ROOT = Path(__file__).resolve().parents[1]
HARNESS_E2B = "RSI-Harness/src/rsi_harness/runtime/sandbox_e2b.py"  # relative to the repo root
HARNESS_DAYTONA = "RSI-Harness/src/rsi_harness/runtime/sandbox_daytona.py"

IMAGES = "tests/assets/images.json"
MINI_IMAGES = "environment/swebench/images.json"
BENCHMARK_KEYS = "environment/swebench/benchmark-images.json"
MANIFEST = "images.manifest"
USERS = "setup/image-users.json"
SPLITS = "tests/assets/splits.json"
SWE_TAR = "tests/assets/harbor/swebench-verified@1.0.tar"
TB_TAR = "tests/assets/harbor/terminal-bench-2-1.tar"

REGISTRY = "mirror.gcr.io"
PREFIX = "d153"
CPUS = 4
MEMORY_MB = 8192
DISK_MB = 10240
DAYTONA_TARGET = "us"
DERIVED = ("qemu-alpine-ssh", "qemu-startup")


def sha256_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def load_template_functions(path: Path) -> tuple:
    """`template_shape`, `template_name` and `RECIPE` of the harness, executed
    from the harness files' own source (the modules import docker and the
    whole runtime, which an offline checkout does not have). `path` is the
    E2B module: `template_shape`, `RECIPE` and `MEMORY_STEP_MB` are its own;
    `template_name` is the shared remote backend module's beside it
    (sandbox_remote.py, (prefix, image, shape, recipe) since harness
    4e59f4e), returned as (prefix, image, cpu_count, memory_mb) with the E2B
    recipe, which gives the names harness 6ff60ae gave."""
    def pick(source: Path, wanted_defs: set, wanted_names: set) -> list:
        tree = ast.parse(source.read_text(), filename=str(source))
        body = []
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in wanted_defs:
                body.append(node)
            elif isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id in wanted_names for t in node.targets
            ):
                body.append(node)
        found = {n.name for n in body if isinstance(n, ast.FunctionDef)} | {
            t.id for n in body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)
        }
        if found != wanted_defs | wanted_names:
            raise SystemExit(f"{source}: missing {sorted(wanted_defs | wanted_names - found)}")
        return body

    body = pick(path, {"template_shape"}, {"RECIPE", "MEMORY_STEP_MB"})
    body += pick(path.with_name("sandbox_remote.py"), {"template_name"}, set())
    module = ast.Module(body=body, type_ignores=[])
    namespace: dict = {}
    exec("import hashlib, math\nfrom typing import Any, Sequence", namespace)
    exec(compile(module, str(path), "exec"), namespace)
    remote_name, recipe = namespace["template_name"], namespace["RECIPE"]

    def template_name(prefix: str, image: str, cpu_count: int, memory_mb: int) -> str:
        return remote_name(prefix, image, (cpu_count, memory_mb), recipe)

    return namespace["template_shape"], template_name, recipe


def load_daytona_functions(path: Path) -> tuple:
    """`sandbox_shape` and `RECIPE` of the harness's Daytona module and the
    shared `template_name`, from the files' own source: (shape, name,
    recipe) with name(prefix, image, shape) under "<RECIPE>-<target>"."""
    namespace: dict = {}
    exec("import hashlib, math\nfrom typing import Any, Sequence", namespace)
    for source, wanted in ((path, {"sandbox_shape", "RECIPE"}), (path.with_name("sandbox_remote.py"), {"template_name"})):
        tree = ast.parse(source.read_text(), filename=str(source))
        body = [n for n in tree.body
                if (isinstance(n, ast.FunctionDef) and n.name in wanted)
                or (isinstance(n, ast.Assign) and any(isinstance(x, ast.Name) and x.id in wanted for x in n.targets))]
        if len(body) != len(wanted):
            raise SystemExit(f"{source}: missing one of {sorted(wanted)}")
        exec(compile(ast.Module(body=body, type_ignores=[]), str(source), "exec"), namespace)
    recipe = f"{namespace['RECIPE']}-{DAYTONA_TARGET}"

    def template_name(prefix: str, image: str, shape: tuple) -> str:
        return namespace["template_name"](prefix, image, shape, recipe)

    return namespace["sandbox_shape"], template_name, recipe


def tar_files(path: Path, wanted) -> dict[str, bytes]:
    out = {}
    with tarfile.open(path, mode="r:") as tar:
        for member in tar:
            if member.isreg() and wanted(member.name):
                out[member.name] = tar.extractfile(member).read()
    return out


def dockerfile_from(text: str) -> list[str]:
    return [line.split()[1] for line in text.splitlines() if line.strip().upper().startswith("FROM ")]


def dockerfile_workdir(text: str) -> str | None:
    workdir = None
    for line in text.splitlines():
        s = line.strip()
        if s.upper().startswith("WORKDIR "):
            workdir = s.split(None, 1)[1].strip()
    return workdir


def config_of(manifest: bytes, config: bytes, where: str) -> dict:
    digest = json.loads(manifest)["config"]["digest"]
    if sha256_digest(config) != digest:
        raise SystemExit(f"{where}: config blob does not hash to {digest}")
    return json.loads(config).get("config") or {}


def amd64_entry(index: bytes, where: str) -> str:
    entries = [
        e["digest"]
        for e in json.loads(index).get("manifests", [])
        if (e.get("platform") or {}).get("os") == "linux" and (e.get("platform") or {}).get("architecture") == "amd64"
    ]
    if len(entries) != 1:
        raise SystemExit(f"{where}: index lists {len(entries)} linux/amd64 manifests")
    return entries[0]


def swe_pins(sources: dict, ids: list[str], froms: dict[str, str]) -> dict[str, dict]:
    rows = {}
    for row in csv.DictReader(open(sources["swe_layers_csv"], newline="")):
        if row["layer_index"] == "0":
            rows[row["instance_id"]] = row
    if sorted(rows) != ids:
        raise SystemExit("swe_layers_csv ids differ from the 500 task dirs")
    reg = Path(sources["swe_registry_dir"])
    pins = {}
    for iid in ids:
        row = rows[iid]
        index = (reg / "mirror_manifests" / f"{iid}.index.json").read_bytes()
        amd64 = (reg / "mirror_manifests" / f"{iid}.amd64.json").read_bytes()
        config = (reg / "configs" / f"{iid}.json").read_bytes()
        if sha256_digest(index) != row["index_digest"]:
            raise SystemExit(f"{iid}: saved index does not hash to the CSV index digest")
        if amd64_entry(index, iid) != row["amd64_manifest_digest"] or sha256_digest(amd64) != row["amd64_manifest_digest"]:
            raise SystemExit(f"{iid}: amd64 manifest differs from the CSV")
        cfg = config_of(amd64, config, iid)
        tag = froms[iid]
        repo, _, label = tag.rpartition(":")
        expect = "swebench/sweb.eval.x86_64." + iid.lower().replace("__", "_1776_")
        if (repo, label) != (expect, "latest"):
            raise SystemExit(f"{iid}: Dockerfile FROM {tag} is not {expect}:latest")
        pins[iid] = {
            "ref": f"{REGISTRY}/{repo}@{row['index_digest']}",
            "index_digest": row["index_digest"],
            "amd64_digest": row["amd64_manifest_digest"],
            "env": cfg.get("Env") or [],
            "workdir": cfg.get("WorkingDir") or "",
            "kind": "swe",
            "source_tag": tag,
        }
    return pins


def tb_pins(sources: dict, ids: list[str], tomls: dict[str, dict], workdirs: dict[str, str | None]) -> dict[str, dict]:
    rows = {row["task"]: row for row in csv.DictReader(open(sources["tb21_csv"], newline=""))}
    if sorted(rows) != ids:
        raise SystemExit("tb21_csv tasks differ from the 89 task dirs")
    reg = Path(sources["tb_registry_dir"])
    pins = {}
    for task in ids:
        row = rows[task]
        tag = row["docker_image"]
        if tomls[task].get("environment", {}).get("docker_image") != tag:
            raise SystemExit(f"{task}: task.toml docker_image differs from the CSV")
        top = row["hub_tag_digest"]
        amd = row["amd64_manifest_digest"]
        amd64 = (reg / f"{task}.amd64.json").read_bytes()
        if row["digest_kind"] == "index":
            index = (reg / f"{task}.index.json").read_bytes()
            if sha256_digest(index) != top or amd64_entry(index, task) != amd:
                raise SystemExit(f"{task}: saved index differs from the CSV")
        elif row["digest_kind"] != "manifest" or top != amd:
            raise SystemExit(f"{task}: CSV digest kind {row['digest_kind']} with tag {top} and amd64 {amd}")
        if sha256_digest(amd64) != amd:
            raise SystemExit(f"{task}: saved amd64 manifest does not hash to the CSV digest")
        cfg = config_of(amd64, (reg / f"{task}.config.json").read_bytes(), task)
        if cfg.get("WorkingDir") != row["workdir"] or workdirs[task] != row["workdir"]:
            raise SystemExit(f"{task}: workdir differs between config, Dockerfile and CSV")
        repo = tag.rpartition(":")[0]
        pin = {
            "ref": f"{REGISTRY}/{repo}@{top}",
            "index_digest": top,
            "amd64_digest": amd,
            "env": cfg.get("Env") or [],
            "workdir": cfg.get("WorkingDir") or "",
            "kind": "tb",
            "source_tag": tag,
        }
        if task in DERIVED:
            pin = {
                "ref": None,
                "index_digest": None,
                "amd64_digest": None,
                "env": pin["env"],
                "workdir": pin["workdir"],
                "kind": "derived",
                "source_tag": tag,
                "upstream": {k: pin[k] for k in ("ref", "index_digest", "amd64_digest")},
            }
        pins[task] = pin
    return pins


def apply_derived(pins: dict[str, dict], derived: dict) -> None:
    if sorted(derived) != sorted(DERIVED):
        raise SystemExit(f"--derived must name exactly {list(DERIVED)}")
    for task, d in derived.items():
        for key in ("ref", "index_digest", "amd64_digest"):
            value = d.get(key)
            if not isinstance(value, str) or (key != "ref" and not value.startswith("sha256:")):
                raise SystemExit(f"--derived {task}: bad {key}")
        if not d["ref"].endswith("@" + d["index_digest"]):
            raise SystemExit(f"--derived {task}: ref must pin index_digest")
        if not isinstance(d.get("env"), list) or not isinstance(d.get("workdir"), str):
            raise SystemExit(f"--derived {task}: env and workdir of the derived image config are required")
        pins[task].update({k: d[k] for k in ("ref", "index_digest", "amd64_digest", "env", "workdir")})


def users_record(pins: dict[str, dict], report: dict) -> bytes:
    """setup/image-users.json from an image_survey users report (see the module docstring)."""
    if report.get("format") != 1 or report.get("survey") != "users":
        raise SystemExit("--users: not an image_survey users report of format 1")
    rows = {r.get("task"): r for r in report.get("rows") or () if isinstance(r, dict)}
    pinned = {task: pin for task, pin in pins.items() if pin.get("ref")}
    if sorted(rows) != sorted(pinned):
        raise SystemExit(f"--users: the report covers {len(rows)} images, the pins {len(pinned)}")
    users = {}
    for task, pin in pinned.items():
        row = rows[task]
        if row.get("error") or not str(row.get("config_digest", "")).startswith("sha256:"):
            raise SystemExit(f"--users {task}: no config read in the report")
        if row.get("amd64_digest") != pin.get("amd64_digest") or row.get("ref") != pin.get("ref"):
            raise SystemExit(f"--users {task}: the report read another image than the pin")
        if (row.get("os"), row.get("architecture")) != ("linux", "amd64"):
            raise SystemExit(f"--users {task}: config is {row.get('os')}/{row.get('architecture')}")
        user = row.get("user")
        if not isinstance(user, str) or ":" in user:
            raise SystemExit(f"--users {task}: user {user!r} (a user:group User is refused by the harness)")
        # by digest only: the record names no registry namespace (static_check NAMESPACE_FILES)
        users[task] = {"amd64_digest": pin["amd64_digest"], "config_digest": row["config_digest"], "user": user}
    record = {"format": 1, "generator": "setup/gen_pins.py --users, from setup/image_survey.py users",
              "measured_utc": report.get("measured_utc"), "images": len(users), "users": users}
    return (json.dumps(record, indent=1, sort_keys=True) + "\n").encode()


def build(sources: dict, root: Path, derived: dict | None) -> dict[str, bytes]:
    splits = json.loads((root / SPLITS).read_text())["datasets"]
    swe_ids, tb_ids, mini = splits["full"]["ids"], splits["tb21"]["ids"], splits["mini"]["ids"]

    swe_docker = tar_files(root / SWE_TAR, lambda n: n.endswith("/environment/Dockerfile") and n.count("/") == 2)
    froms = {}
    for name, data in swe_docker.items():
        found = dockerfile_from(data.decode())
        if len(found) != 1:
            raise SystemExit(f"{name}: expected one FROM line")
        froms[name.split("/", 1)[0]] = found[0]
    tb_files = tar_files(
        root / TB_TAR, lambda n: n.count("/") in (1, 2) and (n.endswith("/task.toml") or n.endswith("/environment/Dockerfile"))
    )
    tomls = {n.split("/", 1)[0]: tomllib.loads(d.decode()) for n, d in tb_files.items() if n.endswith("/task.toml")}
    workdirs = {
        n.split("/", 1)[0]: dockerfile_workdir(d.decode()) for n, d in tb_files.items() if n.endswith("/Dockerfile")
    }

    pins = swe_pins(sources, swe_ids, froms)
    pins.update(tb_pins(sources, tb_ids, tomls, workdirs))
    if derived is not None:
        apply_derived(pins, derived)

    shape, name, recipe = load_template_functions(root.parent / HARNESS_E2B)
    cpu_count, memory_mb = shape(CPUS, MEMORY_MB)
    for pin in pins.values():
        pin["template"] = name(PREFIX, pin["ref"], cpu_count, memory_mb) if pin["ref"] else None

    refs = [p["ref"] for p in pins.values() if p["ref"]]
    templates = [p["template"] for p in pins.values() if p["template"]]
    if len(set(refs)) != len(refs) or len(set(templates)) != len(templates):
        raise SystemExit("two tasks share an image ref or a template")
    d_shape, d_name, d_recipe = load_daytona_functions(root.parent / HARNESS_DAYTONA)
    disk_shape = tuple(d_shape(CPUS, MEMORY_MB, DISK_MB))
    if len({d_name(PREFIX, ref, disk_shape) for ref in refs}) != len(refs):
        raise SystemExit("two tasks share a Daytona template name")

    images = json.dumps(pins, indent=2) + "\n"
    mini_images = json.dumps({t: pins[t] for t in mini}, indent=2) + "\n"
    lines = [
        "# Template images of d153: 500 SWE-bench Verified tasks, then 89 Terminal-Bench 2.1 tasks",
        "# (2 of them from derived qemu images), pinned by digest on mirror.gcr.io (the derived",
        "# images on the public registry of setup/qemu-derived.json); generated by",
        "# setup/gen_pins.py from tests/assets/images.json. One `name@sha256:<digest>` per line.",
        f"# E2B templates: prefix {PREFIX}, {cpu_count} vCPU, {memory_mb} MiB, recipe {recipe}.",
        f"# Daytona templates (broker memory only): prefix {PREFIX}, {disk_shape[0]} vCPU,"
        f" {disk_shape[1]} GiB, {disk_shape[2]} GiB disk, recipe {d_recipe}.",
    ]
    for task, pin in pins.items():
        if pin["ref"]:
            lines.append(pin["ref"])
        else:
            lines.append(f"# pending derived image for {task} (upstream {pin['upstream']['ref']})")
    manifest = "\n".join(lines) + "\n"
    return {IMAGES: images.encode(), MINI_IMAGES: mini_images.encode(), MANIFEST: manifest.encode(),
            BENCHMARK_KEYS: benchmark_keys(root, pins)}


def benchmark_keys(root: Path, pins: dict) -> bytes:
    """benchmark-images.json of a pin table, by the Judge's own function (tests/integrity.py)."""
    spec = importlib.util.spec_from_file_location("_d153_gen_pins_integrity", root / "tests" / "integrity.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.benchmark_image_keys_bytes(pins)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--sources", type=Path, help="JSON file naming the sources")
    parser.add_argument("--derived", type=Path, help="JSON pins of the two derived qemu images")
    parser.add_argument("--users", type=Path, help="an image_survey users report: write setup/image-users.json")
    parser.add_argument("--root", type=Path, default=TASK_ROOT, help="task root (default: this checkout)")
    parser.add_argument("--check", action="store_true", help="regenerate in memory and compare with the files")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.users is not None:
        if args.sources is not None or args.derived is not None:
            parser.error("--users takes no --sources or --derived")
        outputs = {USERS: users_record(json.loads((root / IMAGES).read_text()), json.loads(args.users.read_text()))}
    elif args.sources is None:
        parser.error("--sources is required (or --users)")
    else:
        sources = json.loads(args.sources.read_text())
        derived = json.loads(args.derived.read_text()) if args.derived else None
        if derived is None and (root / IMAGES).is_file():
            current = json.loads((root / IMAGES).read_text())
            filled = {t: current[t] for t in DERIVED if t in current and current[t].get("ref")}
            if filled:
                derived = filled  # keep derived pins already written
        outputs = build(sources, root, derived)
    if args.check:
        bad = [p for p, d in outputs.items() if not (root / p).is_file() or (root / p).read_bytes() != d]
        for p in bad:
            print("DIFFERS", p)
        print("check:", "ok" if not bad else f"{len(bad)} files differ")
        return 1 if bad else 0
    for path, data in outputs.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
        print(f"{len(data):>10}  {hashlib.sha256(data).hexdigest()[:16]}  {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
