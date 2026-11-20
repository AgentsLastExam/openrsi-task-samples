"""Tests of the benchmark assets and image pins (work package 9).

Run from the task root: `python -m pytest setup/tests/test_assets.py`.

Everything here runs offline on the files of this checkout.  A few checks
need inputs that are not in the repository and are skipped without them:

* D153_NEL_PYTHON: a Python with NeMo Evaluator 230c8411 installed (in the
  task SIF, /opt/venvs/nel/bin/python is used when present).  It runs NEL's
  own Harbor loader on every dataset with network and subprocesses blocked.
* D153_HARNESS_PYTHON: a Python that can import the bundled RSI-Harness
  (with its dependencies); template names are then also compared with the
  imported module.
* D153_ASSET_SOURCES: the sources JSON of setup/gen_assets.py and
  setup/gen_pins.py; the generators are rerun in check mode, the pins are
  compared row by row with swebench_layers.csv and tb21_tasks.csv, and the
  git tree ids below are recomputed in the clones.
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import tokenize
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REPO = ROOT.parent
ASSETS = ROOT / "tests" / "assets"
HARBOR = ASSETS / "harbor"

# Facts anyone can recompute with `git rev-parse <commit>:<path>`.
SWE_COMMIT = "86723674f04e4209ac479d0fb75d9d9f44b4377e"
SWE_TREE = "a7a1bf388872b81824b35554c27b5e8a1fc273e9"  # 86723674:datasets/swebench-verified
TB_COMMIT = "c5ee500c185224c97cd6caff7866a990a0057f41"
TB_TREE = "2f0f5fdc68f0befd9b4745386eb8698264b00d8a"  # c5ee500c:tasks
NEL_COMMIT = "230c8411fff82fa581195b7d088d7fb67d3bc98c"
# git blob ids at NEL 230c8411 (`git ls-tree -r 230c8411 harbor_datasets/`)
NEL_BLOBS = {
    "psf__requests-1724/environment/Dockerfile": "ffe07fd0af1a8882253c2944b2d520b704c481c6",
    "psf__requests-1766/environment/Dockerfile": "3f4aa43ed44e361b238065ce4cdab2abe74a2fa3",
    "psf__requests-1921/environment/Dockerfile": "bac60591beca57cabc1e3988782cdb5b45e0918d",
    "psf__requests-2317/environment/Dockerfile": "95d809bbb5600144098a62540085d3a135ad5419",
    "psf__requests-1724/environment/pre-verify.sh": "6dbed1bd31f84442b37238a14e0da92914bee1f7",
    "psf__requests-1766/environment/pre-verify.sh": "6dbed1bd31f84442b37238a14e0da92914bee1f7",
    "psf__requests-1921/environment/pre-verify.sh": "6dbed1bd31f84442b37238a14e0da92914bee1f7",
    "psf__requests-2317/environment/pre-verify.sh": "6dbed1bd31f84442b37238a14e0da92914bee1f7",
    "psf__requests-1724/task.toml": "3ae9c7d1b67aff60beb38d14aaf5ccf2833671d5",
    "psf__requests-1766/task.toml": "3ae9c7d1b67aff60beb38d14aaf5ccf2833671d5",
    "psf__requests-1921/task.toml": "3ae9c7d1b67aff60beb38d14aaf5ccf2833671d5",
    "psf__requests-2317/task.toml": "3ae9c7d1b67aff60beb38d14aaf5ccf2833671d5",
}
NEL_TB_SHARD_BLOB = "841ce9b11c563c747e9bfb084e3c37a57f546914"
NEL_LICENSE_BLOB = "36b3651ff57fb67c692d40d57fb39badf8e3cb96"
# sha256 of NEL's Harbor loader files at 230c8411 (src/nemo_evaluator/...)
NEL_LOADER_SHA256 = {
    "environments/harbor.py": "45feace52a9ccf54da0325ed8c98bdc9a8e987a22e07cc7874a2044dc9499a24",
    "environments/registry.py": "551b10dd7b35f131da96a022d61785d432b9acd288ad16a9988d44addb737d06",
    "paths.py": "76db27a0bb890969c77b0a3a0d5049e198d9e5ec631dede83064ef2d2b6b4717",
}
DECISION8 = {
    "psf__requests-1142",
    "psf__requests-1724",
    "psf__requests-1766",
    "psf__requests-1921",
    "psf__requests-2317",
    "matplotlib__matplotlib-20488",
    "sphinx-doc__sphinx-7985",
}
# Added by the task owner on 2026-10-05: mini ids whose tests reach public hosts.
ADDED_PUBLIC = {"sphinx-doc__sphinx-10435", "sphinx-doc__sphinx-8269", "sphinx-doc__sphinx-8475"}
PUBLIC_VERIFY = DECISION8 | ADDED_PUBLIC
MINI_PUBLIC = {"sphinx-doc__sphinx-7985"} | ADDED_PUBLIC
# Decision 13: the mini public ids Work grades through their recorded web
# replay (accepted on the rig, environment/web-replay/acceptance.json).
WEB_REPLAY = MINI_PUBLIC
DERIVED = {"qemu-startup", "qemu-alpine-ssh"}
DERIVED_RECORD = ROOT / "setup" / "qemu-derived.json"
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
MANIFEST_LINE = re.compile(r"^[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}$")  # prepull_images.sh


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"d153_{name}", ROOT / "setup" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up there
    write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # no setup/__pycache__ in the checkout
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = write
    return module


gen_assets = _load("gen_assets")
gen_pins = _load("gen_pins")


# -- an independent git tree hash ---------------------------------------------


def git_tree_id(files: dict[str, tuple[str, bytes]]) -> str:
    """files: path -> (git mode, bytes); directories implied."""
    root: dict = {}
    for path, (mode, data) in files.items():
        node = root
        *dirs, leaf = path.split("/")
        for d in dirs:
            node = node.setdefault(d, {})
        node[leaf] = (mode, hashlib.sha1(b"blob %d\0" % len(data) + data).digest())

    def tree(node: dict) -> bytes:
        rows = []
        for name, value in node.items():
            if isinstance(value, dict):
                rows.append((name + "/", b"40000 %s\0%s" % (name.encode(), tree(value))))
            else:
                rows.append((name, b"%s %s\0%s" % (value[0].encode(), name.encode(), value[1])))
        body = b"".join(r for _, r in sorted(rows, key=lambda r: r[0].encode()))
        return hashlib.sha1(b"tree %d\0" % len(body) + body).digest()

    return tree(root).hex()


def tar_members(path: Path) -> tuple[list[tarfile.TarInfo], dict[str, tuple[str, bytes]]]:
    members, files = [], {}
    with tarfile.open(path, mode="r:") as tar:
        for m in tar:
            members.append(m)
            if m.isreg():
                files[m.name] = ("100755" if m.mode & 0o111 else "100644", tar.extractfile(m).read())
            elif m.issym():
                files[m.name] = ("120000", m.linkname.encode())
    return members, files


def under(files: dict, top: str) -> dict:
    return {p[len(top) + 1 :]: v for p, v in files.items() if p.startswith(top + "/")}


@pytest.fixture(scope="module")
def pins():
    return json.loads((HARBOR / "pins.json").read_text())


@pytest.fixture(scope="module")
def splits():
    return json.loads((ASSETS / "splits.json").read_text())["datasets"]


@pytest.fixture(scope="module")
def swe(pins):
    return tar_members(HARBOR / "swebench-verified@1.0.tar")


@pytest.fixture(scope="module")
def tb(pins):
    return tar_members(HARBOR / "terminal-bench-2-1.tar")


@pytest.fixture(scope="module")
def mini_tar():
    return tar_members(ROOT / "environment" / "swebench" / "mini.tar")


@pytest.fixture(scope="module")
def images():
    return json.loads((ASSETS / "images.json").read_text())


# -- task tars ------------------------------------------------------------------


def _check_tar_metadata(members, mtime):
    for m in members:
        assert m.uid == 0 and m.gid == 0 and m.uname == "" and m.gname == "", m.name
        assert m.mtime == mtime, m.name
        if m.isdir():
            assert m.mode == 0o755, m.name
        else:
            assert m.isreg() and m.mode in (0o644, 0o755), m.name


def test_swe_tar_is_the_git_tree(swe, pins):
    members, files = swe
    assert git_tree_id(files) == SWE_TREE
    p = pins["swebench_verified"]
    assert (p["commit"], p["tree"], p["path"]) == (SWE_COMMIT, SWE_TREE, "datasets/swebench-verified")
    _check_tar_metadata(members, p["commit_time"])
    tasks = sorted({n.split("/", 1)[0] for n in files})
    assert len(tasks) == 500 and all(f"{t}/instruction.md" in files for t in tasks)
    assert {t: git_tree_id(under(files, t)) for t in tasks} == p["task_trees"]


def test_tb_tar_is_the_git_tree(tb, pins):
    members, files = tb
    assert git_tree_id(files) == TB_TREE
    p = pins["terminal_bench_2_1"]
    assert (p["commit"], p["tree"], p["path"]) == (TB_COMMIT, TB_TREE, "tasks")
    _check_tar_metadata(members, p["commit_time"])
    tasks = sorted({n.split("/", 1)[0] for n in files if "/" in n})
    assert len(tasks) == 89 and all(f"{t}/instruction.md" in files for t in tasks)
    assert sorted(n for n in files if "/" not in n) == ["README.md", "dataset.toml"]
    assert {t: git_tree_id(under(files, t)) for t in tasks} == p["task_trees"]


def test_tar_hashes_match_pins(pins):
    for key, rel in (("swebench_verified", "tests/assets/harbor/swebench-verified@1.0.tar"),
                     ("terminal_bench_2_1", "tests/assets/harbor/terminal-bench-2-1.tar"),
                     ("mini", "environment/swebench/mini.tar")):
        data = (ROOT / rel).read_bytes()
        assert pins[key]["tar"] == {"path": rel, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        assert len(data) % 10240 == 0 and data[-1024:] == b"\0" * 1024


def test_mini_tar_is_the_mini_task_dirs(mini_tar, pins, splits):
    members, files = mini_tar
    _check_tar_metadata(members, pins["swebench_verified"]["commit_time"])
    tasks = sorted({n.split("/", 1)[0] for n in files})
    assert tasks == splits["mini"]["ids"]
    # No NEL overlay belongs to a mini task, so every task dir equals git.
    assert pins["mini"]["overlays_applied"] == []
    assert not {k.split("/")[0] for k in NEL_BLOBS} & set(tasks)
    for t in tasks:
        assert git_tree_id(under(files, t)) == pins["swebench_verified"]["task_trees"][t], t


# -- splits, registry, overrides, overlays --------------------------------------


def test_splits(splits, swe, tb):
    full, held, mini, tb21 = (splits[k]["ids"] for k in ("full", "heldout", "mini", "tb21"))
    assert (len(full), len(held), len(mini), len(tb21)) == (500, 450, 50, 89)
    assert not set(held) & set(mini) and sorted(set(held) | set(mini)) == full
    assert not set(tb21) & set(full)
    for ids in (full, held, mini, tb21):
        assert ids == sorted(set(ids))
    assert full == sorted({n.split("/", 1)[0] for n in swe[1]})
    assert tb21 == sorted({n.split("/", 1)[0] for n in tb[1] if "/" in n})
    for key, ds in splits.items():
        assert ds["count"] == len(ds["ids"])
        rest = ds["nel_name"].removeprefix("harbor://")
        assert ds["cache_dir"] == rest.replace("/", "__")  # NEL registry.py _make_harbor
        name, _, version = rest.partition("@")
        assert name == ds["registry_name"] and version in ("", ds["version"])
        assert (ASSETS / ds["tar"]).is_file()
    assert splits["tb21"]["nel_name"] == "harbor://terminal-bench/terminal-bench-2-1"  # the reference playbook's name
    assert {k: v["overlay_dir"] for k, v in splits.items()} == {
        "full": "swebench-verified@1.0",
        "heldout": "swebench-verified-heldout@1.0",
        "mini": None,
        "tb21": None,
    }


def test_registry_and_override_shards(splits, pins):
    registry = json.loads((HARBOR / "registry.json").read_text())
    assert len(registry) == 1
    entry = registry[0]
    assert (entry["name"], entry["version"]) == ("swebench-verified", "1.0")
    assert sorted(t["name"] for t in entry["tasks"]) == splits["full"]["ids"]
    for t in entry["tasks"]:
        assert t == {
            "name": t["name"],
            "git_url": "https://github.com/laude-institute/harbor-datasets.git",
            "git_commit_id": SWE_COMMIT,
            "path": f"datasets/swebench-verified/{t['name']}",
        }
    canon = json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(canon).hexdigest() == pins["registry"]["entry_sha256"]
    assert pins["registry"]["commit"] == "00c19fe2a9c1b9b7ed07efc270412007ac4cb3da"

    overrides = HARBOR / "overrides"
    assert sorted(p.name for p in overrides.iterdir()) == [
        "swebench_verified_heldout.json",
        "swebench_verified_mini.json",
        "terminal_bench_2_1.json",
    ]
    for key, fname in (("heldout", "swebench_verified_heldout.json"), ("mini", "swebench_verified_mini.json")):
        shard = json.loads((overrides / fname).read_text())
        assert len(shard) == 1
        assert (shard[0]["name"], shard[0]["version"]) == (splits[key]["registry_name"], "1.0")
        wanted = set(splits[key]["ids"])
        assert shard[0]["tasks"] == [t for t in entry["tasks"] if t["name"] in wanted]
    raw = (overrides / "terminal_bench_2_1.json").read_bytes()
    assert hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest() == NEL_TB_SHARD_BLOB
    tb_shard = json.loads(raw)
    assert sorted(t["name"] for t in tb_shard[0]["tasks"]) == splits["tb21"]["ids"]
    assert {t["git_commit_id"] for t in tb_shard[0]["tasks"]} == {TB_COMMIT}
    lic = (HARBOR / "LICENSE-nemo-evaluator").read_bytes()
    assert hashlib.sha1(b"blob %d\0" % len(lic) + lic).hexdigest() == NEL_LICENSE_BLOB
    assert (HARBOR / "LICENSE-terminal-bench-2-1").read_text().lstrip().startswith("Apache License")


def test_overlays_are_byte_copies_of_nel(splits, pins):
    root = HARBOR / "overlays"
    found = {}
    for path in root.rglob("*"):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            data = path.read_bytes()
            found[rel] = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
            assert not path.stat().st_mode & 0o111, rel  # every NEL overlay file is 100644 at 230c8411
    expected = {}
    for key in ("full", "heldout"):
        for sub, blob in NEL_BLOBS.items():
            expected[f"{splits[key]['overlay_dir']}/{sub}"] = blob
    assert found == expected
    for sub in NEL_BLOBS:
        assert sub.split("/")[0] in splits["heldout"]["ids"]
    assert pins["nel"]["commit"] == NEL_COMMIT


def test_network_grade_files(splits):
    allowed = json.loads((ASSETS / "network-grade-allowed.json").read_text())
    grade = json.loads((ASSETS / "network-grade.json").read_text())
    assert allowed["format"] == 1 and allowed["ids"] == sorted(PUBLIC_VERIFY) and len(allowed["ids"]) == 10
    assert gen_assets.PUBLIC_VERIFY == tuple(sorted(PUBLIC_VERIFY))
    assert grade["format"] == 1 and grade["status"] in ("default", "frozen")
    assert set(grade["public_verify"]) <= set(allowed["ids"]) <= set(splits["full"]["ids"])
    assert grade["public_verify"] == sorted(set(grade["public_verify"]))
    if grade["status"] == "default":
        assert grade["public_verify"] == allowed["ids"]
    held = set(splits["heldout"]["ids"])
    assert {i for i in PUBLIC_VERIFY if i not in held} == MINI_PUBLIC
    assert MINI_PUBLIC <= set(splits["mini"]["ids"])


def test_dev_jsonl(mini_tar, splits):
    rows = [json.loads(line) for line in (ROOT / "environment" / "dev.jsonl").read_text().splitlines()]
    assert [r["instance_id"] for r in rows] == splits["mini"]["ids"]
    files = mini_tar[1]
    for r in rows:
        cfg = json.loads(files[f"{r['instance_id']}/tests/config.json"][1])
        assert (r["repo"], r["version"]) == (cfg["repo"], cfg["version"])
        public = r["instance_id"] in MINI_PUBLIC
        assert r["verify_network"] == ("public" if public else "none")
        assert r["work_gradeable"] is (not public or r["instance_id"] in WEB_REPLAY)
        assert set(r) == {"instance_id", "repo", "version", "verify_network", "work_gradeable"}
    assert sum(r["work_gradeable"] for r in rows) == 50
    assert {r["instance_id"] for r in rows if not r["work_gradeable"]} == MINI_PUBLIC - WEB_REPLAY
    assert set(gen_assets.WEB_REPLAY_GRADEABLE) == WEB_REPLAY


def test_web_replay_ids_are_the_accepted_replays():
    """dev.jsonl marks gradeable exactly the network ids whose recorded web
    replay ships with Work and passed the rig acceptance."""
    web = ROOT / "environment" / "web-replay"
    accepted = set(json.loads((web / "acceptance.json").read_text())["accepted"])
    index = set(json.loads((web / "index.json").read_text())["instances"])
    assert set(gen_assets.WEB_REPLAY_GRADEABLE) == accepted == index


def test_dev_jsonl_is_checked_by_regeneration(tmp_path):
    """dev.jsonl is not pinned by hash: verify regenerates it from the mini
    tar, the mini ids and the constants, and reports any other content."""
    real = [p for p in HARBOR.rglob("*") if p.is_file()]
    real += [ROOT / p for p in (gen_assets.MINI_TAR, gen_assets.SPLITS, gen_assets.NETWORK_ALLOWED,
                                gen_assets.NETWORK_GRADE)]
    for p in real:
        dest = tmp_path / p.relative_to(ROOT)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.symlink_to(p)
    dev = tmp_path / gen_assets.DEV_JSONL
    dev.write_bytes((ROOT / gen_assets.DEV_JSONL).read_bytes())
    assert gen_assets.verify(tmp_path) == []
    dev.write_bytes(dev.read_bytes().replace(b'"work_gradeable": true}', b'"work_gradeable": false}', 1))
    assert gen_assets.verify(tmp_path) == [f"{gen_assets.DEV_JSONL}: differs from its regeneration from the mini tar"]


def test_generated_files_match_pins():
    assert gen_assets.verify(ROOT) == []


def test_verify_reports_instead_of_raising(tmp_path):
    """Missing files (for example a tar left out of a commit by a `*.tar`
    ignore rule) and a malformed network grade list are reported as
    problems, never as a traceback."""
    required = (gen_assets.PINS, gen_assets.SWE_TAR, gen_assets.TB_TAR, gen_assets.MINI_TAR,
                gen_assets.NETWORK_GRADE, gen_assets.NETWORK_ALLOWED)
    assert gen_assets.verify(tmp_path) == [f"{p}: missing" for p in required]
    real = [p for p in HARBOR.rglob("*") if p.is_file()]
    real += [ROOT / p for p in (gen_assets.MINI_TAR, gen_assets.SPLITS, gen_assets.DEV_JSONL, gen_assets.NETWORK_ALLOWED)]
    for p in real:
        dest = tmp_path / p.relative_to(ROOT)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.symlink_to(p)
    grade = tmp_path / gen_assets.NETWORK_GRADE
    for bad in ("not json", '{"format": 1, "status": "frozen"}',
                '{"format": 2, "status": "frozen", "public_verify": []}',
                '{"format": 1, "status": "frozen", "public_verify": ["django__django-11790"]}'):
        grade.write_text(bad)
        assert gen_assets.verify(tmp_path) == [
            f"{gen_assets.NETWORK_GRADE}: format, status or ids outside network-grade-allowed.json"
        ], bad
    grade.write_text('{"format": 1, "status": "frozen", "public_verify": ["psf__requests-1142"]}')
    assert gen_assets.verify(tmp_path) == []


# -- image pins -------------------------------------------------------------------


def test_images_json(images, splits, swe, tb):
    assert list(images) == splits["full"]["ids"] + splits["tb21"]["ids"]
    kinds = {}
    for task, pin in images.items():
        kinds[pin["kind"]] = kinds.get(pin["kind"], 0) + 1
        assert isinstance(pin["env"], list) and all(isinstance(e, str) and "=" in e for e in pin["env"])
        assert pin["workdir"].startswith("/")
        if pin["kind"] == "derived":
            assert task in DERIVED
            up = pin["upstream"]
            assert up["ref"].endswith("@" + up["index_digest"]) and DIGEST.match(up["amd64_digest"])
            # Decision 8 (2026-10-05): both derived images are pushed, public and pinned.
            assert pin["ref"] and pin["template"] and pin["index_digest"]
            assert pin["ref"].endswith(f"/{task}@{pin['index_digest']}") and not pin["ref"].startswith("mirror.gcr.io/")
            assert pin["index_digest"] != up["index_digest"]
        assert DIGEST.match(pin["index_digest"]) and DIGEST.match(pin["amd64_digest"])
        repo = pin["source_tag"].rpartition(":")[0]
        if pin["kind"] != "derived":
            assert pin["ref"] == f"mirror.gcr.io/{repo}@{pin['index_digest']}"
    assert kinds == {"swe": 500, "tb": 87, "derived": 2}
    refs = [p["ref"] for p in images.values() if p["ref"]]
    assert len(refs) == len(set(refs)) == 589
    assert sum(1 for p in images.values() if p["ref"] and p["template"] and p["index_digest"]) == 589

    swe_files, tb_files = swe[1], tb[1]
    for task in splits["full"]["ids"]:
        dockerfile = swe_files[f"{task}/environment/Dockerfile"][1].decode()
        froms = [l.split()[1] for l in dockerfile.splitlines() if l.strip().upper().startswith("FROM ")]
        assert froms == [images[task]["source_tag"]]
        assert images[task]["source_tag"] == "swebench/sweb.eval.x86_64." + task.lower().replace("__", "_1776_") + ":latest"
        assert images[task]["workdir"] == "/testbed/"
    for task in splits["tb21"]["ids"]:
        toml = tomllib.loads(tb_files[f"{task}/task.toml"][1].decode())
        assert toml["environment"]["docker_image"] == images[task]["source_tag"]
        dockerfile = tb_files[f"{task}/environment/Dockerfile"][1].decode()
        workdirs = [l.split(None, 1)[1].strip() for l in dockerfile.splitlines() if l.strip().upper().startswith("WORKDIR ")]
        assert workdirs and workdirs[-1] == images[task]["workdir"]


def test_derived_pins_equal_the_committed_record(images):
    """images.json carries the pins of setup/qemu-derived.json, as gen_pins.py --derived applies them."""
    record = json.loads(DERIVED_RECORD.read_text())
    assert sorted(record) == sorted(DERIVED)
    for task, entry in record.items():
        pin = images[task]
        for key in ("ref", "index_digest", "amd64_digest", "env", "workdir"):
            assert pin[key] == entry[key], (task, key)
        assert entry["upstream"]["ref"] == pin["upstream"]["ref"]


def test_template_names_from_harness_function(images):
    harness_file = REPO / gen_pins.HARNESS_E2B
    shape, name, recipe = gen_pins.load_template_functions(harness_file)
    assert recipe == "r1" and shape(4, 8192) == (4, 8192)
    names = []
    for pin in images.values():
        if not pin["ref"]:
            continue
        expect = "d153-" + hashlib.sha256(f"{pin['index_digest']}|4|8192|r1".encode()).hexdigest()[:20]
        assert pin["template"] == name("d153", pin["ref"], 4, 8192) == expect
        names.append(pin["template"])
    assert len(names) == len(set(names)) == 589


def test_template_names_with_imported_harness(images):
    python = os.environ.get("D153_HARNESS_PYTHON")
    if not python:
        pytest.skip("D153_HARNESS_PYTHON not set")
    code = (
        "import json,sys\n"
        "from rsi_harness.runtime.sandbox_e2b import RECIPE, template_shape\n"
        "from rsi_harness.runtime.sandbox_remote import template_name\n"
        "c, m = template_shape(4, 8192)\n"
        "refs = json.load(sys.stdin)\n"
        "print(json.dumps({r: template_name('d153', r, (c, m), RECIPE) for r in refs}))\n"
    )
    refs = [p["ref"] for p in images.values() if p["ref"]]
    env = dict(os.environ, PYTHONPATH=str(REPO / "RSI-Harness" / "src"))
    out = subprocess.run([python, "-c", code], input=json.dumps(refs), capture_output=True, text=True, env=env, check=True)
    got = json.loads(out.stdout)
    assert {p["ref"]: p["template"] for p in images.values() if p["ref"]} == got


def test_images_manifest(images):
    lines = (ROOT / "images.manifest").read_text().splitlines()
    refs = [l for l in lines if l and not l.startswith("#")]
    assert refs == [p["ref"] for p in images.values() if p["ref"]]
    assert all(MANIFEST_LINE.match(r) for r in refs)
    pending = [l for l in lines if l.startswith("# pending derived image for ")]
    assert len(refs) == 589 and pending == []
    assert {t for t in DERIVED if not images[t]["ref"]} == set()


def test_mini_images_are_the_mini_subset(images, splits):
    mini = json.loads((ROOT / "environment" / "swebench" / "images.json").read_text())
    assert list(mini) == splits["mini"]["ids"]
    assert all(mini[t] == images[t] for t in mini)


def test_no_dash_punctuation_in_own_text():
    own = [
        ROOT / "setup" / "gen_assets.py",
        ROOT / "setup" / "gen_pins.py",
        Path(__file__),
        ROOT / "images.manifest",
        ASSETS / "splits.json",
        ASSETS / "network-grade.json",
        ASSETS / "network-grade-allowed.json",
        HARBOR / "overrides" / "swebench_verified_heldout.json",
        HARBOR / "overrides" / "swebench_verified_mini.json",
    ]
    dashes = (chr(0x2013), chr(0x2014))  # en and em dash
    for path in own:
        text = path.read_text()
        if path.suffix == ".py":  # prose only: comments and string literals, not arithmetic
            tokens = tokenize.generate_tokens(io.StringIO(text).readline)
            text = "\n".join(t.string for t in tokens if t.type in (tokenize.COMMENT, tokenize.STRING))
        assert not any(d in text for d in dashes), path
        assert not re.search(r"\w \- \w", text), path


# -- NEL's own loader, offline ----------------------------------------------------

_NEL_LOADER = r'''
import asyncio, json, logging, os, socket, subprocess, sys, tarfile, urllib.request
from pathlib import Path

root, stage = Path(sys.argv[1]), Path(sys.argv[2])
drop = sys.argv[3] if len(sys.argv) > 3 else None  # stage the held out set without this task
assets = root / "tests" / "assets"
splits = json.loads((assets / "splits.json").read_text())["datasets"]
if drop:
    splits = {"heldout": splits["heldout"]}
datasets_dir = stage / "harbor_datasets"
for key, ds in splits.items():
    dest = datasets_dir / ds["cache_dir"]
    dest.mkdir(parents=True)
    ids = set(ds["ids"]) - {drop}
    with tarfile.open(assets / ds["tar"]) as tar:
        members = [m for m in tar.getmembers() if key == "tb21" or m.name.split("/", 1)[0] in ids]
        tar.extractall(dest, members=members, filter="data")
os.environ.update(
    HARBOR_DATASETS_DIR=str(datasets_dir),
    HARBOR_REGISTRY=str(assets / "harbor" / "registry.json"),
    HARBOR_REGISTRY_OVERRIDE_DIR=str(assets / "harbor" / "overrides"),
    HARBOR_TASK_OVERLAY_DIR=str(assets / "harbor" / "overlays"),
    HF_HUB_OFFLINE="1",
)

import nemo_evaluator
import nemo_evaluator.benchmarks  # noqa: F401  (what get_environment imports first)
from nemo_evaluator.environments.registry import get_environment

blocked = []
def deny(name):
    def fn(*a, **k):
        blocked.append(name)
        raise OSError(f"offline check: {name} is blocked")
    return fn
subprocess.run = deny("subprocess.run")
subprocess.Popen = deny("subprocess.Popen")
os.system = deny("os.system")
socket.socket.connect = deny("socket.connect")
socket.create_connection = deny("socket.create_connection")
socket.getaddrinfo = deny("socket.getaddrinfo")
urllib.request.urlopen = deny("urllib.request.urlopen")

messages = []
class Keep(logging.Handler):
    def emit(self, record):
        messages.append(record.getMessage())
logging.getLogger("nemo_evaluator").addHandler(Keep())
logging.getLogger("nemo_evaluator").setLevel(logging.INFO)

async def seeds(env, n):
    return [await env.seed(i) for i in range(n)]

import hashlib
pkg = Path(nemo_evaluator.__file__).parent
out = {
    "nel_file": nemo_evaluator.__file__,
    "loader_sha256": {rel: hashlib.sha256((pkg / rel).read_bytes()).hexdigest()
                      for rel in ("environments/harbor.py", "environments/registry.py", "paths.py")},
    "datasets": {},
}
for key, ds in splits.items():
    env = get_environment(ds["nel_name"])
    tasks = [p.name for p in env._tasks]
    results = asyncio.run(seeds(env, len(tasks)))
    out["datasets"][key] = {
        "path": str(env._dataset_path),
        "tasks": tasks,
        "images": {t: (s.sandbox_spec.image if s.sandbox_spec else None) for t, s in zip(tasks, results)},
        "workdirs": {t: (s.sandbox_spec.workdir if s.sandbox_spec else None) for t, s in zip(tasks, results)},
        "setup_scripts": {t: s.metadata["verifier_setup_script"] for t, s in zip(tasks, results) if s.metadata.get("verifier_setup_script")},
        "prompts_nonempty": all(s.prompt for s in results),
    }
out["blocked"] = blocked
out["messages"] = messages
print(json.dumps(out))
'''


def _nel_python() -> str | None:
    python = os.environ.get("D153_NEL_PYTHON")
    if python:
        return python
    if Path("/opt/venvs/nel/bin/python").is_file():
        return "/opt/venvs/nel/bin/python"
    return None


def _dir_files(path: Path) -> dict[str, tuple[str, bytes]]:
    out = {}
    for p in sorted(path.rglob("*")):
        if p.is_symlink():
            out[p.relative_to(path).as_posix()] = ("120000", os.readlink(p).encode())
        elif p.is_file():
            mode = "100755" if p.stat().st_mode & stat.S_IXUSR else "100644"
            out[p.relative_to(path).as_posix()] = (mode, p.read_bytes())
    return out


def test_nel_loader_resolves_every_dataset_offline(tmp_path, splits, images, swe, pins):
    python = _nel_python()
    if not python:
        pytest.skip("no NeMo Evaluator Python (set D153_NEL_PYTHON)")
    proc = subprocess.run(
        [python, "-c", _NEL_LOADER, str(ROOT), str(tmp_path)],
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if not k.startswith(("HARBOR_", "NEL_"))},
        timeout=900,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["loader_sha256"] == NEL_LOADER_SHA256  # NEL 230c8411's own loader ran
    assert out["blocked"] == []  # no git, no socket, no download: every dataset was a cache hit
    for key, ds in splits.items():
        got = out["datasets"][key]
        assert got["tasks"] == ds["ids"], key
        assert Path(got["path"]).name == ds["cache_dir"]
        assert got["prompts_nonempty"]
        assert f"Harbor tasks already present: {len(ds['ids'])}/{len(ds['ids'])} in {got['path']}" in out["messages"]
    # TB2.1: NEL resolves the task.toml image, which images.json maps to its pin.
    tb_images = out["datasets"]["tb21"]["images"]
    assert tb_images == {t: images[t]["source_tag"] for t in splits["tb21"]["ids"]}
    assert all(out["datasets"]["tb21"]["workdirs"][t] for t in splits["tb21"]["ids"])
    # SWE-bench: the task Dockerfiles add layers, so NEL names a content hashed
    # build tag; the backend maps it to the pin by task name.
    for key in ("full", "heldout", "mini"):
        for task, image in out["datasets"][key]["images"].items():
            safe = splits[key]["cache_dir"].replace("@", "_")
            assert image.startswith(f"nel-harbor/{safe}/{task}:"), image
            assert out["datasets"][key]["workdirs"][task] == "/testbed"
    # NEL's own overlay code applied the 4 overlays where their tasks are.
    psf = sorted({k.split("/")[0] for k in NEL_BLOBS})
    for key in ("full", "heldout"):
        assert out["datasets"][key]["setup_scripts"] == {t: "/opt/local-httpbin/pre-verify.sh" for t in psf}
    assert out["datasets"]["mini"]["setup_scripts"] == {}
    swe_files = swe[1]
    stage = tmp_path / "harbor_datasets"
    for key in ("full", "heldout", "mini"):
        for task in splits[key]["ids"]:
            staged = _dir_files(stage / splits[key]["cache_dir"] / task)
            expect = under(swe_files, task)
            if task in psf:
                for rel in [k.split("/", 1)[1] for k in NEL_BLOBS if k.startswith(task + "/")]:
                    data = (HARBOR / "overlays" / splits[key]["overlay_dir"] / task / rel).read_bytes()
                    expect[rel] = (expect.get(rel, ("100644", b""))[0], data)
            assert git_tree_id(staged) == git_tree_id(expect), (key, task)


def test_nel_loader_block_is_effective(tmp_path, splits):
    """A cache missing one task makes NEL start its git download, which the
    offline guard of the loader check must stop (so a pass above is a real
    cache hit)."""
    python = _nel_python()
    if not python:
        pytest.skip("no NeMo Evaluator Python (set D153_NEL_PYTHON)")
    missing = splits["heldout"]["ids"][0]
    proc = subprocess.run(
        [python, "-c", _NEL_LOADER, str(ROOT), str(tmp_path), missing],
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if not k.startswith(("HARBOR_", "NEL_"))},
        timeout=900,
    )
    assert proc.returncode != 0
    assert "offline check: subprocess.run is blocked" in proc.stderr


# -- with the source clones and CSVs ------------------------------------------------


@pytest.fixture(scope="module")
def sources():
    path = os.environ.get("D153_ASSET_SOURCES")
    if not path:
        pytest.skip("D153_ASSET_SOURCES not set")
    return json.loads(Path(path).read_text())


def test_git_tree_ids_in_the_clones(sources):
    def rev(repo, spec):
        return subprocess.run(["git", "-C", repo, "rev-parse", spec], capture_output=True, text=True, check=True).stdout.strip()

    assert rev(sources["harbor_datasets"], f"{SWE_COMMIT}:datasets/swebench-verified") == SWE_TREE
    assert rev(sources["terminal_bench_2_1"], f"{TB_COMMIT}:tasks") == TB_TREE
    listing = subprocess.run(
        ["git", "-C", sources["nel"], "ls-tree", "-r", NEL_COMMIT, "harbor_datasets/", "LICENSE"],
        capture_output=True, text=True, check=True,
    ).stdout
    blobs = {line.split("\t")[1]: line.split()[2] for line in listing.splitlines()}
    for sub, blob in NEL_BLOBS.items():
        assert blobs[f"harbor_datasets/task_overlays/swebench-verified@1.0/{sub}"] == blob
    assert blobs["harbor_datasets/registry_overrides/terminal_bench_2_1.json"] == NEL_TB_SHARD_BLOB
    assert blobs["LICENSE"] == NEL_LICENSE_BLOB


def test_pins_equal_the_csvs(sources, images, splits):
    swe_rows = {r["instance_id"]: r for r in csv.DictReader(open(sources["swe_layers_csv"])) if r["layer_index"] == "0"}
    assert sorted(swe_rows) == splits["full"]["ids"]
    for iid, row in swe_rows.items():
        assert images[iid]["index_digest"] == row["index_digest"], iid
        assert images[iid]["amd64_digest"] == row["amd64_manifest_digest"], iid
    split_of = {i: "mini" for i in splits["mini"]["ids"]} | {i: "heldout" for i in splits["heldout"]["ids"]}
    assert all(split_of[i] == r["split"] for i, r in swe_rows.items())
    tb_rows = {r["task"]: r for r in csv.DictReader(open(sources["tb21_csv"]))}
    assert sorted(tb_rows) == splits["tb21"]["ids"]
    for task, row in tb_rows.items():
        pin = images[task]
        official = pin["upstream"] if pin["kind"] == "derived" else pin
        assert official["index_digest"] == row["hub_tag_digest"], task
        assert official["amd64_digest"] == row["amd64_manifest_digest"], task
        assert pin["source_tag"] == row["docker_image"] and pin["workdir"] == row["workdir"], task


def test_generators_reproduce_every_file(sources):
    path = os.environ["D153_ASSET_SOURCES"]
    for script in ("gen_assets.py", "gen_pins.py"):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "setup" / script), "--sources", path, "--check"],
            capture_output=True, text=True, timeout=900,
        )
        assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
        assert proc.stdout.strip().endswith("check: ok")
