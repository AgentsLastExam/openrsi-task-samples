"""Tests of the runtime layers (WP4; DESIGN_v3 5.2, 5.3, I3, I14).

Run from the task root: ``python -m pytest setup/tests/test_layers.py``.
Everything below runs offline with the standard library and pytest. The
proof section reads the evidence the cluster runs recorded in
``environment/runtime/layers.json`` (``proof``). Opt in to a live check on
the target platform (an x86_64 host with Apptainer and the M1 work
directory): ``D153_WP4_SIF`` (a SIF of a SWE-bench image pinned by digest),
``D153_WP4_LAYERS_DIR`` (the layer artifacts), ``D153_WP4_TASK`` and
``D153_WP4_WORK`` (scratch) run the verify phase replay arm.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "environment" / "tools" / "d153nel"
SETUP = ROOT / "setup"
sys.path.insert(0, str(LIB))
sys.path.insert(0, str(SETUP))

import build_runtime_tree as brt  # noqa: E402
import layers  # noqa: E402

LAYERS_JSON = ROOT / "environment" / "runtime" / "layers.json"
LOCK = ROOT / "environment" / "locks" / "oh-runtime.lock"
SWE_TAR = ROOT / "tests" / "assets" / "harbor" / "swebench-verified@1.0.tar"
OWN_FILES = [LIB / "layers.py", ROOT / "tests" / "d153nel" / "layers.py", SETUP / "build_runtime_tree.py",
             SETUP / "tests" / "test_layers.py", LAYERS_JSON, LOCK]


def need(path: Path):
    if not path.exists():
        pytest.skip(f"{path.relative_to(ROOT)} not present")


@pytest.fixture(scope="module")
def doc():
    need(LAYERS_JSON)
    return layers.load_layers(LAYERS_JSON)


@pytest.fixture(scope="module")
def lock():
    need(LOCK)
    return json.loads(LOCK.read_text())


@pytest.fixture(scope="module")
def task_dirs(tmp_path_factory):
    need(SWE_TAR)
    return brt.task_env_dirs(dest=tmp_path_factory.mktemp("envs"))


# Byte copy and wording.


def test_judge_copy_is_byte_identical():
    copy = ROOT / "tests" / "d153nel" / "layers.py"
    need(copy)
    assert copy.read_bytes() == (LIB / "layers.py").read_bytes()


def test_wording_no_dash_punctuation_and_no_site_names():
    # sha256 of lower case site tokens (cluster alias and name, Slurm account
    # and partition, GPU slice, storage roots, user name, rig directory); the
    # words themselves stay out of the repository.
    deny = {
        "e5cf0501b07c16bb0e88df36c2f1b34316002449b838f60957b252cf6207a3f9",
        "5d6478e5eb918cf49baa12b6075c71f06e46079c37bc732ce53b68a5c4669f1d",
        "6b2bfb4f35c729bd931e52f20b38c242b6b1272dfe2b066746e22c10920b7311",
        "3d9382043659eb78db964fed2eeedfd5f205ebc6bef200c0b7e6f8d50eb4e539",
        "badca16e2b751102a874054dfc93c8917fd791bbfa36e252a4345d1e990f3d68",
        "6c62f6c72eafe2784000c3901323dd16391e6bb5d6f773716fd37b2ca09a2a96",
        "4848b001e417e7514a51465ecf92ee8631ccbb31ba5e8ba413ff5b3f6ca9ceac",
        "a4908f68eb8a600975e42049c9cc09c413e26cad48227e8ebf0307c25cf1eba0",
        "aea99a58dbf64fbc6fbe20b422115896a698973f3cdfa76cc88e606c7988b122",
    }
    deny |= set(json.loads(os.environ.get("D153_WP4_DENY_SHA256", "[]")))
    dashes = (chr(0x2014), chr(0x2013))
    for path in OWN_FILES:
        if not path.exists():
            continue
        text = path.read_text(errors="replace")
        assert not any(d in text for d in dashes), f"dash punctuation in {path.name}"
        tokens = set(re.findall(r"[a-z0-9_.\-]{4,}", text.lower()))
        tokens |= {part for token in tokens for part in re.split(r"[/._\-]", token) if len(part) >= 4}
        for token in tokens:
            assert hashlib.sha256(token.encode()).hexdigest() not in deny, f"site token in {path.name}"


# Dockerfile templates.


STD = """# comment
FROM swebench/sweb.eval.x86_64.django_1776_django-12050:latest

# more comments
WORKDIR /testbed
# RUN apt-get update && apt-get install -y git tmux asciinema \nRUN curl -LsSf https://astral.sh/uv/0.7.13/install.sh | sh \nRUN mkdir -p /logs
"""


def test_parse_and_classify_standard():
    assert layers.parse_dockerfile(STD) == [
        ("FROM", "swebench/sweb.eval.x86_64.django_1776_django-12050:latest"),
        ("WORKDIR", "/testbed"),
        ("RUN", "curl -LsSf https://astral.sh/uv/0.7.13/install.sh | sh"),
        ("RUN", "mkdir -p /logs"),
    ]
    assert layers.classify_dockerfile(STD, "django__django-12050") == "std"


def test_continuation_lines_join_like_docker():
    text = STD + "COPY pre-verify.sh /opt/local-httpbin/pre-verify.sh\nRUN /root/.local/bin/uv venv --python 3.11 " \
        "/opt/local-httpbin/venv && \\\n    /root/.local/bin/uv pip install --python /opt/local-httpbin/venv/bin/python \\\n" \
        "        httpbin==0.10.4 gunicorn==26.0.0 trustme==1.2.1 \\\n        Flask==3.1.3 Werkzeug==3.1.8 blinker==1.9.0 " \
        "brotlicffi==1.2.0.1 \\\n        cffi==2.1.0 click==8.4.2 cryptography==49.0.0 decorator==5.3.1 \\\n" \
        "        greenlet==2.0.2 idna==3.18 itsdangerous==2.2.0 Jinja2==3.1.6 \\\n        MarkupSafe==3.0.3 packaging==26.2 " \
        "pycparser==3.0 six==1.17.0 && \\\n    chmod +x /opt/local-httpbin/pre-verify.sh\n"
    assert layers.classify_dockerfile(text.replace("django_1776_django-12050", "psf_1776_requests-1724"),
                                      "psf__requests-1724") == "psf"


@pytest.mark.parametrize("mutation", [
    lambda t: t + "RUN pip install something\n",
    lambda t: t.replace("0.7.13", "0.7.14"),
    lambda t: t.replace("mkdir -p /logs", "mkdir -p /logs /extra"),
    lambda t: t.replace("WORKDIR /testbed", "WORKDIR /work"),
    lambda t: t.replace("swebench/sweb.eval.x86_64.django_1776_django-12050:latest",
                        "swebench/sweb.eval.x86_64.django_1776_django-12051:latest"),
    lambda t: t.replace("FROM swebench/sweb.eval.x86_64.django_1776_django-12050:latest",
                        "FROM ubuntu:22.04"),
    lambda t: t + "ENV PIP_INDEX_URL=https://example.invalid\n",
])
def test_unknown_instructions_refused(mutation):
    with pytest.raises(layers.LayerError):
        layers.classify_dockerfile(mutation(STD), "django__django-12050")


def test_all_500_dockerfiles_match_the_two_templates():
    need(SWE_TAR)
    report = brt.templates_report()
    assert report["counts"] == {"std": 496, "psf": 4}
    assert sorted(t for t, i in report["tasks"].items() if i["variant"] == "psf") == [
        "psf__requests-1724", "psf__requests-1766", "psf__requests-1921", "psf__requests-2317"]
    assert report["image_envs_distinct"] == 1 and report["workdirs"] == ["/testbed/"]
    assert report["images_missing"] == []
    assert len({v["sha256"] for v in report["psf_copy"].values()}) == 1


def test_env_dir_digest(tmp_path):
    env = tmp_path / "environment"
    env.mkdir()
    (env / "Dockerfile").write_text(STD)
    first = layers.env_dir_digest(env)
    assert first == layers.env_dir_digest(env)
    (env / "Dockerfile").write_text(STD + "\n")
    assert layers.env_dir_digest(env) != first
    (env / "Dockerfile").write_text(STD)
    os.chmod(env / "Dockerfile", 0o755)
    assert layers.env_dir_digest(env) != first


# Layers.json, the lock and plan().


def test_layers_json_matches_tasks_and_lock(doc, lock):
    assert doc["lock_sha256"] == hashlib.sha256(LOCK.read_bytes()).hexdigest()
    assert doc["cutoff_T"] == lock["cutoff_T"] == brt.CUTOFF
    assert len(doc["tasks"]) == 500
    need(SWE_TAR)
    report = brt.templates_report()
    assert doc["tasks"] == report["tasks"]
    assert doc["image_env"] == report["image_env"]
    for layer in doc["layers"]:
        assert layer["sha256"] == brt.layer_digest(layer)
        assert layer["files"] and layer["roots"]
        for item in layer["artifacts"]:
            assert re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) and item["size"] > 0
            assert item["url"] or item["name"] == "l_agent.tar.gz"
        for root in layer["roots"]:
            assert any(f["path"] == root for f in layer["files"])
        for entry in layer["files"]:
            assert entry["path"].startswith("/") and "\n" not in entry["path"]
            assert entry["type"] in "fdl"
            if entry["type"] == "f" and "sha256" not in entry:
                # Standard library bytecode whose source mtime field is the
                # sandbox's own: checked by type, mode and size only.
                assert entry["path"].startswith("/root/.local/share/uv/python/") and entry["path"].endswith(".pyc")
            elif entry["type"] == "f":
                assert re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
    l_agent = layers.layer_by_id(doc, "l_agent")
    unhashed = {e["path"] for e in l_agent["files"] if e["type"] == "f" and "sha256" not in e}
    assert {item[0] for item in l_agent["recipe"]["pyc_relink"]} <= unhashed
    for pyc, source, size in l_agent["recipe"]["pyc_relink"]:
        assert brt._pyc_source(pyc) == source and size >= 0


def test_lock_pins(lock):
    tools = lock["tools"]
    assert tools["uv_task"]["version"] == "0.7.13" and tools["uv_agent"]["version"] == "0.11.31"
    assert tools["uv_agent"]["installer"]["reference_url"] == layers.UV_LATEST_INSTALL_URL
    assert tools["uv_task"]["installer"]["reference_url"] == layers.UV_TASK_INSTALL_URL
    assert tools["cpython"]["sha256"] == "571a710c62520b26dbadbd16e8850e24565c01dea94440223bc16caa21614021"
    assert tools["pip"]["filename"] == "pip-26.1.2-py3-none-any.whl"
    names = {brt._norm(p["filename"].split("-")[0]): p for p in lock["venv"]["packages"]}
    assert "openhands-sdk" in names and "openhands-tools" in names
    assert {p["filename"].split("-")[1] for p in lock["venv"]["packages"]
            if brt._norm(p["filename"].split("-")[0]) in ("openhands-sdk", "openhands-tools")} == {"1.17.0"}
    for item in lock["venv"]["packages"] + lock["venv"].get("build_requirements", []) + lock["psf"]["packages"]:
        assert item["upload_time"] and brt._upload_before_cutoff(item["upload_time"]), item["filename"]
        assert item["url"].startswith("https://files.pythonhosted.org/")
    psf = {brt._norm(p["filename"].split("-")[0]) for p in lock["psf"]["packages"]}
    for pin in re.findall(r"([A-Za-z0-9_.\-]+)==", layers.PSF_RUN):
        assert brt._norm(pin) in psf
    install = lock["recipe"]["install"]
    assert len(install) == 3 and all(step["rc"] == 0 for step in install)
    assert "pip install openhands-sdk==1.17.0 openhands-tools==1.17.0" in install[2]["shell_cmd"]
    assert install[0]["shell_cmd"].startswith("su -s /bin/bash root -c")
    shim = lock["recipe"]["shim_command"]
    assert shim.count(layers.UV_LATEST_INSTALL_URL) == 2 and "uv python install 3.13" in shim


def test_lock_sources_match_nel_pins(lock):
    pins_path = LIB / "nel-pins.json"
    if not pins_path.exists():
        pytest.skip("nel-pins.json (WP1) not present")
    pins = json.loads(pins_path.read_text())
    sources = lock["provenance"]["sources"]
    assert pins["nel"]["files"]["solvers/harbor.py"] == sources["harbor_py_sha256"]
    assert pins["harbor"]["files"]["agents/installed/openhands_sdk.py"] == sources["openhands_sdk_py_sha256"]
    assert pins["harbor"]["files"]["agents/installed/openhands_sdk_runner.py"] == sources["runner_sha256"]
    assert lock["provenance"]["nemo_evaluator"] == brt.NEL_COMMIT


def test_plan_agent_verify_and_psf(doc, task_dirs):
    agent = layers.plan(task_dirs["django__django-12050"], "agent", layers=doc)
    assert [r.id for r in agent] == ["l_task_std", "l_agent"]
    verify = layers.plan(task_dirs["django__django-12050"], "verify", layers=doc)
    assert [r.id for r in verify] == ["l_task_std"]
    psf = layers.plan(task_dirs["psf__requests-2317"], "agent", layers=doc)
    assert [r.id for r in psf] == ["l_task_psf", "l_agent"]
    assert psf[0].copy_sources and psf[0].copy_sources[0][0] == "pre-verify.sh"


def test_plan_refuses_drift(doc, task_dirs, tmp_path):
    with pytest.raises(layers.LayerError):
        layers.plan(task_dirs["django__django-12050"], "train", layers=doc)
    clone = tmp_path / "django__django-12050"
    shutil.copytree(task_dirs["django__django-12050"], clone)
    with open(clone / "environment" / "Dockerfile", "a") as stream:
        stream.write("# a harmless looking comment still changes the digest\n")
    with pytest.raises(layers.LayerError):
        layers.plan(clone, "agent", layers=doc)
    unknown = tmp_path / "unknown__task-1"
    shutil.copytree(task_dirs["django__django-12050"], unknown)
    with pytest.raises(layers.LayerError):
        layers.plan(unknown, "agent", layers=doc)


# Setup script, stage archive and apply().


def synthetic_doc(tmp_path: Path):
    """A small layers document with real recipe shapes and tiny artifacts."""
    store = tmp_path / "store"
    files = {}
    for name, data in (("uv-0.7.13/install.sh", b"#!/bin/sh\necho task\n"),
                       ("uv-0.7.13/uv-x86_64-unknown-linux-gnu.tar.gz", b"a"),
                       ("uv-0.11.31/install.sh", b"#!/bin/sh\necho agent\n"),
                       ("uv-0.11.31/uv-x86_64-unknown-linux-gnu.tar.gz", b"b"),
                       ("python/20260718/cpython.tar.gz", b"c"), ("l_agent.tar.gz", b"d"),
                       ("psf/wheels/six-1.17.0-py2.py3-none-any.whl", b"e")):
        path = store / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        files[name] = {"name": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                       "url": f"https://example.invalid/{name}"}
    lock = {
        "cutoff_T": brt.CUTOFF,
        "tools": {"uv_task": {"installer": files["uv-0.7.13/install.sh"],
                              "archive": files["uv-0.7.13/uv-x86_64-unknown-linux-gnu.tar.gz"]},
                  "uv_agent": {"installer": files["uv-0.11.31/install.sh"],
                               "archive": files["uv-0.11.31/uv-x86_64-unknown-linux-gnu.tar.gz"]},
                  "cpython": files["python/20260718/cpython.tar.gz"]},
        "psf": {"packages": [files["psf/wheels/six-1.17.0-py2.py3-none-any.whl"]]},
        "recipe": {"image_env": ["PATH=/opt/miniconda3/bin:/usr/bin:/bin", "TZ=Etc/UTC"], "workdir": "/testbed/",
                   "l_task_std": ["curl -LsSf https://astral.sh/uv/0.7.13/install.sh | sh", "mkdir -p /logs"],
                   "uv_task_run": "curl -LsSf https://astral.sh/uv/0.7.13/install.sh | sh",
                   "l_task_psf": {"copy": {"source": "pre-verify.sh", "dest": "/opt/local-httpbin/pre-verify.sh",
                                           "sha256": "x", "mode": 0o644}, "run": layers.PSF_RUN},
                   "shim_command": "curl https://astral.sh/uv/install.sh || wget https://astral.sh/uv/install.sh",
                   "install": []},
    }
    l_agent = dict(files["l_agent.tar.gz"])
    l_agent["url"] = None
    doc = brt.build_doc(lock, l_agent=l_agent)
    doc["layers"][2]["recipe"]["pyc_relink"] = [["/a/__pycache__/m.cpython-313.pyc", "/a/m.py", 6]]
    for layer in doc["layers"]:
        layer["files"] = [{"path": "/root/.local/bin/uv", "type": "f", "mode": 0o755, "size": 1,
                           "sha256": "0" * 64}, {"path": "/logs", "type": "d", "mode": 0o755},
                          {"path": "/usr/local/bin/python3", "type": "l", "mode": 0o777, "link": "/x y"}]
        layer["roots"] = ["/logs", "/root/.local/bin/uv", "/usr/local/bin/python3"]
    return doc, store


def test_setup_script_shell_syntax_and_steps(tmp_path):
    doc, _ = synthetic_doc(tmp_path)
    refs = [layers.LayerRef("l_task_std", "l_task", "std", "a" * 64, "t", "agent"),
            layers.LayerRef("l_agent", "l_agent", "agent", "b" * 64, "t", "agent")]
    for mode in ("apply", "build"):
        text = layers.render_setup(doc, refs, mode=mode, payload_sha256="c" * 64)
        script = tmp_path / f"setup-{mode}.sh"
        script.write_text(text)
        for shell in ("sh", "bash"):
            if shutil.which(shell):
                subprocess.run([shell, "-n", str(script)], check=True)
        assert "file:///opt/d153/stage/payload/uv-0.7.13/install.sh | sh" in text
        assert "INSTALLER_DOWNLOAD_URL=file:///opt/d153/stage/payload/uv-0.7.13" in text
        assert "/bin/sh -lc 'env -0'" in text
        assert ("check l_agent" in text) == (mode == "apply")
        assert ("l_agent.tar.gz" in text) == (mode == "apply")
        assert ("rm -rf \"$S\"" in text) == (mode == "apply")
        assert ("pyc_relink.py" in text) == (mode == "apply")
    psf_refs = [layers.LayerRef("l_task_psf", "l_task", "psf", "a" * 64, "t", "verify")]
    text = layers.render_setup(doc, psf_refs, mode="apply", payload_sha256="c" * 64)
    (tmp_path / "setup-psf.sh").write_text(text)
    subprocess.run(["sh", "-n", str(tmp_path / "setup-psf.sh")], check=True)
    assert f"-m http.server {layers.INDEX_PORT} --bind 127.0.0.1" in text
    assert f"UV_INDEX_URL=http://127.0.0.1:{layers.INDEX_PORT}/simple" in text and "UV_FIND_LINKS" not in text
    assert "cp \"$P/psf/copy/pre-verify.sh\" /opt/local-httpbin/pre-verify.sh && chmod 644" in text
    assert layers.shim_replay(doc["layers"][2]["recipe"]["shim_command"], "file:///i.sh") == \
        "curl file:///i.sh || wget file:///i.sh"
    with pytest.raises(layers.LayerError):
        layers.shim_replay("curl https://astral.sh/uv/install.sh", "file:///i.sh")


def test_manifest_listing_matches_find_format():
    entries = [{"path": "/a", "type": "d", "mode": 0o755}, {"path": "/a/b", "type": "f", "mode": 0o644, "size": 3,
                                                            "sha256": "1" * 64},
               {"path": "/a/c", "type": "l", "mode": 0o777, "link": "../b"}, {"path": "/t", "type": "d", "mode": 0o1777}]
    lines = [layers.meta_line(e) for e in entries]
    assert lines == ["d 755 - /a", "f 644 3 /a/b", "l 777 - /a/c -> ../b", "d 1777 - /t"]
    listings = layers.expected_listings({"id": "x", "files": entries, "roots": ["/a", "/t"]})
    assert listings["x.meta"].decode().splitlines() == sorted(lines)
    if shutil.which("sort"):
        shell_sorted = subprocess.run(["sort"], input="\n".join(lines[::-1]) + "\n", capture_output=True, text=True,
                                      env={"LC_ALL": "C", "PATH": os.environ.get("PATH", "")}).stdout
        assert shell_sorted.encode() == listings["x.meta"]
    assert listings["x.sha256"] == ("1" * 64 + "  /a/b\n").encode()
    assert listings["x.roots"] == b"/a\n/t\n"
    if shutil.which("find") and sys.platform.startswith("linux"):
        pass  # the real find -printf comparison runs in the cluster proof (check step of setup.sh)


def test_stage_archive_contents(tmp_path):
    doc, store = synthetic_doc(tmp_path)
    task = tmp_path / "psf__requests-1724" / "environment"
    task.mkdir(parents=True)
    (task / "pre-verify.sh").write_bytes(b"#!/bin/bash\necho httpbin\n")
    digest = hashlib.sha256((task / "pre-verify.sh").read_bytes()).hexdigest()
    refs = [layers.LayerRef("l_task_psf", "l_task", "psf", "a" * 64, "psf__requests-1724", "agent",
                            (("pre-verify.sh", str(task / "pre-verify.sh"), digest),)),
            layers.LayerRef("l_agent", "l_agent", "agent", "b" * 64, "psf__requests-1724", "agent")]
    stage = layers.build_stage(doc, refs, store, cache_dir=tmp_path / "cache")
    again = layers.build_stage(doc, refs, store, cache_dir=tmp_path / "cache")
    assert stage.sha256 == again.sha256 and stage.path == again.path
    with tarfile.open(stage.path) as outer:
        assert outer.getnames() == ["setup.sh", "payload.tar"]
        assert outer.getmember("setup.sh").mode == 0o755
        payload = outer.extractfile("payload.tar").read()
    assert hashlib.sha256(payload).hexdigest() == stage.payload_sha256
    with tarfile.open(fileobj=io.BytesIO(payload)) as inner:
        names = set(inner.getnames())
        sums = inner.extractfile("SHA256SUMS").read().decode().splitlines()
        for line in sums:
            digest_hex, name = line.split("  ", 1)
            assert hashlib.sha256(inner.extractfile(name).read()).hexdigest() == digest_hex
    assert {"psf/simple/index.html", "psf/simple/six/index.html"} <= names
    assert {"psf/copy/pre-verify.sh", "psf/wheels/six-1.17.0-py2.py3-none-any.whl", "shim.cmd", "l_agent.tar.gz",
            "pyc_relink.py", "pyc_relink.lst",
            "python/20260718/cpython.tar.gz", "expected/l_agent.meta", "expected/l_task_psf.sha256"} <= names
    # A corrupted artifact is refused before anything is uploaded.
    (store / "uv-0.11.31" / "install.sh").write_bytes(b"tampered")
    layers._VERIFIED.clear()
    with pytest.raises(layers.LayerError):
        layers.build_stage(doc, refs, store, cache_dir=tmp_path / "cache2")


def test_stage_cache_survives_unreadable_metadata(tmp_path):
    # Shard processes share the cache directory; a metadata file another
    # process is writing (or a truncated one) must count as a miss, never
    # fail the sandbox start.
    doc, store = synthetic_doc(tmp_path)
    refs = [layers.LayerRef("l_task_std", "l_task", "std", "a" * 64, "t", "verify")]
    cache = tmp_path / "cache"
    first = layers.build_stage(doc, refs, store, cache_dir=cache)
    meta = first.path.with_suffix(".json")
    assert json.loads(meta.read_text())["sha256"] == first.sha256
    for broken in ('{"sha256": "', "", "[]"):
        meta.write_text(broken)
        again = layers.build_stage(doc, refs, store, cache_dir=cache)
        assert again.sha256 == first.sha256 and again.path == first.path
        assert json.loads(meta.read_text())["sha256"] == first.sha256
    assert not [p.name for p in cache.iterdir() if p.name.startswith(".")]


def test_plan_and_apply_read_layers_json_beside_the_artifacts(tmp_path, monkeypatch):
    # The backend passes layers_dir to both plan() and apply(); both then use
    # the layers.json in that directory, the document the artifacts belong to.
    monkeypatch.delenv(layers.LAYERS_JSON_ENV, raising=False)
    monkeypatch.delenv(layers.LAYERS_DIR_ENV, raising=False)
    doc, store = synthetic_doc(tmp_path)
    task = tmp_path / "tasks" / "django__django-12050"
    (task / "environment").mkdir(parents=True)
    (task / "environment" / "Dockerfile").write_text(STD)
    good = dict(doc, tasks={task.name: {"env_sha256": layers.env_dir_digest(task / "environment"),
                                        "variant": "std"}})
    (store / "layers.json").write_text(json.dumps(good))
    refs = layers.plan(task, "agent", layers_dir=store)
    assert [r.id for r in refs] == ["l_task_std", "l_agent"]
    assert refs == layers.plan(task, "agent", layers=good)
    broker = FakeAsyncBroker(setup_stdout(LOGIN))
    result = asyncio.run(layers.apply(broker, "env1", refs, layers_dir=store, cache_dir=tmp_path / "c"))
    assert result.login_env["PATH"].startswith("/root/.local/bin:")
    drifted = tmp_path / "drifted"
    shutil.copytree(store, drifted)
    bad = dict(good, tasks={task.name: {"env_sha256": "0" * 64, "variant": "std"}})
    (drifted / "layers.json").write_text(json.dumps(bad))
    with pytest.raises(layers.LayerError):
        layers.plan(task, "agent", layers_dir=drifted)


class FakeOutcome:
    def __init__(self, state, exit_code, stdout, stderr=b""):
        self.state, self.exit_code, self.stdout, self.stderr = state, exit_code, stdout, stderr


class FakeAsyncBroker:
    """The two methods of WP2's ``AsyncBroker`` that ``apply`` uses."""

    def __init__(self, stdout: bytes, state="exited", code=0):
        self.stdout, self.state, self.code = stdout, state, code
        self.uploads, self.runs = [], []

    async def put_tar(self, env_id, dest_dir, source, *, service="main"):
        self.uploads.append((env_id, dest_dir, hashlib.sha256(source.read()).hexdigest(), service))

    async def run(self, env_id, argv, **options):
        self.runs.append((env_id, argv, options))
        return FakeOutcome(self.state, self.code, self.stdout)


class FakeSyncClient:
    """The public RSI client's synchronous surface."""

    def __init__(self, stdout: bytes):
        self.stdout = stdout
        self.calls = []

    def upload_stage(self, source):
        self.calls.append(("upload_stage", hashlib.sha256(source.read()).hexdigest()))
        return {"stage_id": "s" + "0" * 32}

    def copy_in(self, env_id, service, dest_dir, stage_id, request_id=None):
        self.calls.append(("copy_in", dest_dir, stage_id))

    def exec_start(self, env_id, service, argv, **kwargs):
        self.calls.append(("exec_start", argv, kwargs.get("user")))
        return "e1"

    def exec_wait(self, exec_id, stdout_offset=0, stderr_offset=0, wait_sec=25, max_bytes=1 << 20):
        data = self.stdout[stdout_offset:]
        return {"state": "exited", "exit_code": 0, "stdout_b64": base64.b64encode(data).decode(),
                "stderr_b64": "", "stdout_offset": stdout_offset + len(data), "stderr_offset": 0,
                "stdout_total": len(self.stdout), "stderr_total": 0}


def setup_stdout(env: dict, ok: bool = True) -> bytes:
    blob = b"".join(f"{k}={v}".encode() + b"\0" for k, v in env.items())
    lines = ["D153-LAYERS-STEP start 100.0", "D153-LAYERS-STEP verified 101.5", "D153-LAYERS-STEP l_task_std 103.0",
             "D153-LAYERS-STEP login-env 103.25", "D153-LAYERS-STEP l_agent 110.0",
             "D153-LAYERS-LOGINENV " + base64.b64encode(blob).decode()]
    lines.append("D153-LAYERS-OK" if ok else "D153-LAYERS-FAIL shim rc=1")
    return ("\n".join(lines) + "\n").encode()


LOGIN = {"PATH": "/root/.local/bin:/opt/miniconda3/bin:/usr/bin:/bin", "HOME": "/root", "TZ": "Etc/UTC",
         "E2B_SANDBOX": "true", "PWD": "/testbed"}


def test_parse_setup_output():
    ok, login, steps, failures = layers.parse_setup_output(setup_stdout(LOGIN))
    assert ok and not failures
    assert "E2B_SANDBOX" not in login and login["PATH"].startswith("/root/.local/bin:")
    assert steps == {"verified": 1.5, "l_task_std": 1.5, "login-env": 0.25, "l_agent": 6.75, "total": 10.0}
    ok, _, _, failures = layers.parse_setup_output(setup_stdout(LOGIN, ok=False))
    assert not ok and failures


def test_apply_with_async_broker_and_sync_client(tmp_path):
    doc, store = synthetic_doc(tmp_path)
    refs = [layers.LayerRef("l_task_std", "l_task", "std", "a" * 64, "t", "agent"),
            layers.LayerRef("l_agent", "l_agent", "agent", "b" * 64, "t", "agent")]
    broker = FakeAsyncBroker(setup_stdout(LOGIN))
    result = asyncio.run(layers.apply(broker, "env1", refs, layers_dir=store, layers=doc, cache_dir=tmp_path / "c",
                                      image_env={"PATH": "/opt/miniconda3/bin:/usr/bin:/bin", "TZ": "Etc/UTC"},
                                      container_env={"HARBOR_TASK_DIR": "/x"}, cwd="/testbed"))
    assert result.login_env["HOME"] == "/root" and result.seconds >= 0
    assert result.steps["l_agent"] == 6.75 and result.stage_bytes > 0
    (env_id, dest, _, service), = broker.uploads
    assert (env_id, dest, service) == ("env1", layers.STAGE_DIR, "main")
    (_, argv, options), = broker.runs
    assert argv[:2] == ["/bin/sh", "/opt/d153/stage/setup.sh"] and options["user"] == "root"
    assert base64.b64decode(argv[2]) == b"HARBOR_TASK_DIR=/x\0"
    client = FakeSyncClient(setup_stdout(LOGIN))
    result = asyncio.run(layers.apply(client, "env2", refs, layers_dir=store, layers=doc, cache_dir=tmp_path / "c"))
    assert [c[0] for c in client.calls] == ["upload_stage", "copy_in", "exec_start"]
    assert result.login_env["TZ"] == "Etc/UTC"
    for bad in (FakeAsyncBroker(setup_stdout(LOGIN, ok=False)), FakeAsyncBroker(setup_stdout(LOGIN), code=1),
                FakeAsyncBroker(setup_stdout(LOGIN), state="timed_out")):
        with pytest.raises(layers.LayerError):
            asyncio.run(layers.apply(bad, "env3", refs, layers_dir=store, layers=doc, cache_dir=tmp_path / "c"))
    assert asyncio.run(layers.apply(broker, "env4", [], layers_dir=store, layers=doc)).login_env == {}


# Walks, deltas and the deterministic archive.


def make_pyc(source_size: int, mtime: int, body: bytes) -> bytes:
    return b"\xf3\r\r\n" + struct.pack("<III", 0, mtime, source_size) + body


def test_walk_delta_pack_deterministic(tmp_path):
    root = tmp_path / "root"
    (root / "opt").mkdir(parents=True)
    before = brt.walk(str(root), excludes=())
    venv = root / "opt" / "venv"
    (venv / "pkg" / "__pycache__").mkdir(parents=True)
    (venv / "pkg" / "mod.py").write_text("x = 1\n")
    (venv / "pkg" / "__pycache__" / "mod.cpython-313.pyc").write_bytes(make_pyc(6, 123, b"BODY"))
    (venv / "bin").mkdir()
    os.symlink("/opt/python/bin/python3", venv / "bin" / "python")
    (root / "opt" / "lib" / "__pycache__").mkdir(parents=True)
    (root / "opt" / "lib" / "__pycache__" / "stdlib.cpython-313.pyc").write_bytes(make_pyc(9, 77, b"STD"))
    cache = root / "root" / ".cache" / "pip"
    cache.mkdir(parents=True)
    (cache / "x").write_text("cache")
    after = brt.walk(str(root), excludes=())
    changes = brt.delta(before, after, excludes=(str(cache),))
    assert str(venv / "pkg" / "mod.py") in changes["added"] and str(cache / "x") not in changes["added"]
    os.chdir(tmp_path)
    one = brt.pack(changes, str(tmp_path / "a.tar"), str(tmp_path / "a.tar.gz"), fixed_mtime=1000)
    os.utime(venv / "pkg" / "mod.py", (5, 5))
    two = brt.pack(changes, str(tmp_path / "b.tar"), str(tmp_path / "b.tar.gz"), fixed_mtime=1000)
    assert one["gz_sha256"] == two["gz_sha256"] and one["tar_sha256"] == two["tar_sha256"]
    assert one["pyc_mtime_rewritten"] == 2
    with tarfile.open(tmp_path / "a.tar") as archive:
        members = {m.name: m for m in archive.getmembers()}
        pyc = archive.extractfile(str(venv / "pkg" / "__pycache__" / "mod.cpython-313.pyc").lstrip("/")).read()
        std = archive.extractfile(str(root / "opt" / "lib" / "__pycache__" / "stdlib.cpython-313.pyc").lstrip("/")).read()
    assert struct.unpack("<I", pyc[8:12])[0] == 1000          # source in the archive: valid as is
    assert struct.unpack("<I", std[8:12])[0] == 1000          # source outside: normalized, relinked at apply
    assert one["relink"] == [[str(root / "opt" / "lib" / "__pycache__" / "stdlib.cpython-313.pyc"),
                              str(root / "opt" / "lib" / "stdlib.py"), 9]]
    assert one["members"][str(venv / "pkg" / "mod.py")]["sha256"] == hashlib.sha256(b"x = 1\n").hexdigest()
    assert all(m.mtime == 1000 and m.uid == 0 and m.gid == 0 for m in members.values())
    assert members[str(venv / "bin" / "python").lstrip("/")].linkname == "/opt/python/bin/python3"
    assert gzip.decompress((tmp_path / "a.tar.gz").read_bytes()) == (tmp_path / "a.tar").read_bytes()


def test_pyc_relink_script(tmp_path):
    source = tmp_path / "lib" / "mod.py"
    source.parent.mkdir()
    source.write_text("x = 1\n")
    os.utime(source, (1234567, 1234567))
    cache = tmp_path / "lib" / "__pycache__"
    cache.mkdir()
    pyc = cache / "mod.cpython-313.pyc"
    pyc.write_bytes(make_pyc(6, 1000, b"BODY"))
    listing = tmp_path / "relink.lst"
    listing.write_text(f"{pyc}\t{source}\t6\n")
    script = tmp_path / "relink.py"
    script.write_text(layers.PYC_RELINK)
    done = subprocess.run([sys.executable, "-I", "-S", "-B", str(script), str(listing)], capture_output=True, text=True)
    assert done.returncode == 0 and "relinked 1" in done.stdout
    assert struct.unpack("<I", pyc.read_bytes()[8:12])[0] == 1234567 and pyc.read_bytes()[16:] == b"BODY"
    listing.write_text(f"{pyc}\t{source}\t7\n")
    assert subprocess.run([sys.executable, "-I", "-S", "-B", str(script), str(listing)]).returncode != 0


def test_compare_deltas_rules():
    base = {"/a": {"type": "d", "mode": 0o755, "uid": 0, "gid": 0}}

    def pyc(mtime, body, sem=None):
        entry = {"type": "f", "mode": 0o644, "uid": 0, "gid": 0, "size": 20,
                 "sha256": hashlib.sha256(f"{mtime}{body}".encode()).hexdigest(),
                 "pyc": {"magic": "f30d0d0a", "flags": 0, "f1": mtime, "f2": 6, "body": body}}
        if sem:
            entry["pyc"]["sem"] = sem
        return entry

    ref = dict(base, **{"/a/x.pyc": pyc(1, "B"), "/a/s.pyc": pyc(1, "S1", "sem"),
                        "/a/f": {"type": "f", "mode": 0o644, "uid": 0, "gid": 0, "size": 1, "sha256": "1" * 64},
                        "/root/.cache/pip/w": {"type": "f", "mode": 0o644, "size": 1, "sha256": "2" * 64}})
    off = dict(base, **{"/a/x.pyc": pyc(2, "B"), "/a/s.pyc": pyc(1, "S2", "sem"), "/a/f": dict(ref["/a/f"]),
                        "/opt/d153/run": {"type": "d", "mode": 0o755, "uid": 0, "gid": 0}})
    result = brt.compare_deltas(base, ref, off)
    assert result["equal"], result
    assert result["counts"] == {"equal": 1, "pyc-timestamp": 1, "pyc-semantic": 1, "run-specific": 0, "differ": 0}
    record = "/opt/local-httpbin/venv/lib/python3.11/site-packages/six-1.17.0.dist-info/uv_cache.json"
    ref_rs, off_rs = dict(ref), dict(off)
    ref_rs[record] = {"type": "f", "mode": 0o644, "uid": 0, "gid": 0, "size": 127, "sha256": "4" * 64}
    off_rs[record] = dict(ref_rs[record], sha256="5" * 64)
    assert brt.compare_deltas(base, ref_rs, off_rs)["counts"]["run-specific"] == 1
    off_rs[record] = dict(ref_rs[record], sha256="5" * 64, size=128)
    assert not brt.compare_deltas(base, ref_rs, off_rs)["equal"]
    off["/a/s.pyc"] = pyc(1, "S2", "other")
    off["/a/f"] = dict(ref["/a/f"], mode=0o600)
    off["/a/y"] = {"type": "f", "mode": 0o644, "uid": 0, "gid": 0, "size": 0, "sha256": "3" * 64}
    result = brt.compare_deltas(base, ref, off)
    assert not result["equal"] and result["only_off"] == ["/a/y"]
    assert [d["path"] for d in result["differ"]] == ["/a/f", "/a/s.pyc"]


def test_pyc_canonical_digest_ignores_set_order(tmp_path):
    import marshal
    import importlib.util

    code_a = compile("x in {'a', 'b', 'c', 'd'}", "m.py", "eval")
    data = marshal.dumps(code_a)
    path = tmp_path / "m.cpython.pyc"
    path.write_bytes(importlib.util.MAGIC_NUMBER + b"\0" * 12 + data)
    other = tmp_path / "n.cpython.pyc"
    other.write_bytes(importlib.util.MAGIC_NUMBER + b"\0" * 12 + marshal.dumps(compile("x in {'d', 'c', 'b', 'a'}",
                                                                                          "m.py", "eval")))
    third = tmp_path / "o.cpython.pyc"
    third.write_bytes(importlib.util.MAGIC_NUMBER + b"\0" * 12 + marshal.dumps(compile("x in {'a', 'b'}", "m.py",
                                                                                         "eval")))
    hashes = brt.pyc_semantic_hashes([str(path), str(other), str(third)], sys.executable)
    assert hashes[str(path)] == hashes[str(other)] != hashes[str(third)]


def test_stable_manifest_roots_and_edited():
    def entry(kind="f", sha="1"):
        return {"type": kind, "mode": 0o755 if kind == "d" else 0o644, "uid": 0, "gid": 0, "size": 1,
                "sha256": sha * 64} if kind == "f" else {"type": kind, "mode": 0o755, "uid": 0, "gid": 0}

    def build(cache_sha, bashrc_sha):
        added = {"/root/.local": entry("d"), "/root/.local/bin": entry("d"), "/root/.local/bin/uv": entry(),
                 "/root/.cache/uv": entry("d"), "/root/.cache/uv/a": entry(), "/root/.cache/uv/b": entry("f", cache_sha),
                 "/logs": entry("d")}
        return {"added": added, "changed": {"/root/.bashrc": entry("f", bashrc_sha), "/root/.profile": entry()}}

    files, roots, edited = brt.stable_manifest([brt.final_views(build("2", "3")), brt.final_views(build("4", "5"))],
                                               "x")
    assert roots == ["/logs", "/root/.cache/uv/a", "/root/.local"]
    assert "/root/.cache/uv/b" in edited and "/root/.bashrc" in edited and "/root/.profile" in edited
    assert "/root/.cache/uv" in edited          # the directory itself is no longer covered by a root
    assert {f["path"] for f in files} == {"/logs", "/root/.cache/uv/a", "/root/.local", "/root/.local/bin",
                                          "/root/.local/bin/uv"}


def test_ecs_shell_command_matches_reference():
    assert brt.ecs_shell_command("ls", "/testbed", {"A": "1"}, "root") == \
        "su -s /bin/bash root -c 'cd /testbed && export A=1 && ls'"
    assert brt.ecs_shell_command("ls", None, None, None) == "ls"


def test_patch_verdict_rules():
    good = [{"rc": 0, "stdout": "stuck_detection disabled, visualizer disabled"},
            {"rc": 0, "stdout": "llm_timeout: patched"}, {"rc": 0, "stdout": "retry_error_capture=patched"},
            {"rc": 0, "stdout": "tool_concurrency_limit: patched"},
            {"rc": 0, "stdout": "agent.py FINISHED=True nudge=True at /x"},
            {"rc": 0, "stdout": "reasoning=True metrics=True condenser: build=True"},
            {"rc": 0, "stdout": "cmd_timeout_1800.0s=True at /y"},
            {"rc": 0, "stdout": "anchor1=x already=False ok=True\nbudget_flush=True"}]
    assert brt.patch_verdict(good)["ok"]
    for index, replacement in ((0, "pattern not found"), (1, "llm_timeout: pattern not found"),
                               (4, "agent.py FINISHED=False nudge=True"), (6, "cmd_timeout_1800.0s=False"),
                               (7, "budget_flush=False")):
        broken = [dict(p) for p in good]
        broken[index]["stdout"] = replacement
        assert not brt.patch_verdict(broken)["ok"], index
    assert not brt.patch_verdict(good[:7])["ok"]
    assert not brt.patch_verdict(good[:7] + [{"rc": 1, "stdout": "budget_flush=True"}])["ok"]


def test_stage_recipe_text():
    ref = "mirror.gcr.io/swebench/sweb.eval.x86_64.django_1776_django-12050@sha256:" + "a" * 64
    definition = brt.stage_definition(ref)
    assert definition.startswith(f"Bootstrap: docker\nFrom: {ref}\n")
    assert "inner-build --fetch" in definition and brt.PY311 in definition
    assert f"FROM {ref} AS d153-layers" in brt.stage_dockerfile(ref)


# The recorded proof (cluster runs).


def test_proof_recorded(doc):
    """The acceptance evidence of the cluster and E2B runs (12.1 item 3)."""
    proof = doc.get("proof")
    if not proof:
        pytest.skip("layers.json carries no proof section yet")
    l_agent = layers.layer_by_id(doc, "l_agent")
    archive = next(a for a in l_agent["artifacts"] if a["name"] == "l_agent.tar.gz")
    # T2: byte identical archives from the three base stacks and the psf images ...
    t2 = proof["t2"]
    assert t2["stacks_equal"] and {v["task"] for v in t2["stacks"].values()} == {
        "django__django-12050", "sphinx-doc__sphinx-8721", "django__django-11815"}
    assert {v["gz_sha256"] for v in t2["stacks"].values()} == {archive["sha256"]}
    # ... and online recorded (reference pip) versus offline replay (wheelhouse).
    assert t2["online_vs_offline"]["equal"] and set(t2["online_vs_offline"]["per_stack"]) == {"A", "B", "C"}
    for item in t2["online_vs_offline"]["per_stack"].values():
        assert item["counts"]["differ"] == 0 and set(item["patched"]) <= set(brt.PATCH_TARGETS)
    # Filesystem delta equality per stack against the reference commands run online.
    stacks = {item["stack"]: (task, item) for task, item in proof["delta"].items()}
    assert {"A", "B", "C"} <= set(stacks)
    for label in ("A", "B", "C"):
        task, item = stacks[label]
        assert item["equal"] and not item["differ"] and not item["only_ref"] and not item["only_off"], task
        assert item["shim_noop"] and item["install_skipped"] and item["patches_ok"], task
        assert item["reference_shimmed"] and item["reference_installed"], task
        before = item["before_agent_start"]
        assert before["only_off_all_bytecode"] and not before["differ"] and not before["only_ref"], task
        assert item["python3_after_setup"].startswith("Python 3.13.14")
    # psf: equal up to the documented install check import (bytecode below
    # /testbed/requests, which the repository ignores). In both requests
    # images that import fails and Harbor reruns its install offline, so the
    # install skip of the three stacks does not hold there (open item).
    for label in ("P1", "P2"):
        task, item = stacks[label]
        assert not item["differ"] and not item["only_ref"] and item["shim_noop"] and item["patches_ok"], task
        assert all(p.startswith("/testbed/requests/") and ("__pycache__" in p) for p in item["only_off"]), task
    for task, item in proof["verify"].items():
        assert item["equal"], task
    # I14: the SIF build stage reproduces the archive byte for byte.
    stage = proof["stage"]
    assert stage["equal"] and stage["stage_gz_sha256"] == archive["sha256"] == stage["in_image_gz_sha256"]
    assert stage["image"] == l_agent["recipe"]["sif_stage"]["image"]
    # E2B (real broker, real root): apply, the reference code's outcomes, ownership.
    e2b = proof["e2b"]
    agent = e2b["phases"]["agent"]
    assert agent["shim_noop"] and agent["install_skipped"] and agent["patches_ok"]
    assert agent["apply"]["login_path"].startswith("/root/.local/bin:/opt/miniconda3/bin:")
    assert agent["apply"]["plan"] == [str(layers.LayerRef("l_task_std", "l_task", "std",
                                                          layers.layer_by_id(doc, "l_task_std")["sha256"], "", "")),
                                      str(layers.LayerRef("l_agent", "l_agent", "agent", l_agent["sha256"], "", ""))]
    assert "1001:117 755 /root/.local/bin/uv" in e2b["phases"]["verify"]["ownership"]
    assert set(e2b["vs_apptainer_replay"]["differ"]) <= {"/root/.bashrc"} and not e2b["vs_apptainer_replay"]["missing"]
    sizes = proof["sizes"]
    assert sizes["l_agent_gz_bytes"] == archive["size"] and sizes["l_agent_entries"] == archive["entries"]


# Live check on the target platform (opt in).


@pytest.mark.skipif(not all(os.environ.get(k) for k in ("D153_WP4_SIF", "D153_WP4_LAYERS_DIR", "D153_WP4_TASK",
                                                         "D153_WP4_WORK")) or shutil.which("apptainer") is None,
                    reason="live check needs Apptainer and D153_WP4_SIF, D153_WP4_LAYERS_DIR, D153_WP4_TASK, D153_WP4_WORK")
def test_live_verify_phase_replay(task_dirs, tmp_path):
    work = Path(os.environ["D153_WP4_WORK"])
    task = os.environ["D153_WP4_TASK"]
    code = brt.main(["off", "--work", str(work), "--scratch", str(tmp_path), "--sif", os.environ["D153_WP4_SIF"],
                     "--task", task, "--phase", "verify", "--task-dir", str(task_dirs[task]),
                     "--layers-dir", os.environ["D153_WP4_LAYERS_DIR"]])
    assert code == 0
    record = json.loads((work / "out" / f"off-verify-{task}.json").read_text())
    assert record["setup"]["ok"] and record["login_env"]["PATH"].startswith("/root/.local/bin:")
