"""Version 3 Work image (V3_PLAN.md, WP-v3-2): the RL stack's pins, build steps and self test.

Offline: the image itself (x86_64, about 120 GB) is built by the operator; these tests check
what can be checked without it: the pins against the operator kit's VERIFIED values and the
vendored files, the Dockerfile's steps, the build steps' refusals, the lock maker on synthetic
facts, the Pi layer assembly on synthetic packages, the d153 Harbor environment's lifecycle and
the self test script.
"""
from __future__ import annotations

import ast
import asyncio
import base64
import gzip
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ENV = ROOT / "environment"
RL = ENV / "rl"
TOOLS = ENV / "tools"
DOCKERFILE = ENV / "Dockerfile"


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


build = _load("d153_rl_build", TOOLS / "build.py")
harbor_env = _load("d153rl_harbor_env_test", TOOLS / "rl" / "d153rl" / "harbor_env.py")
from test_build import _elf  # noqa: E402  (the minimal ELF writer of the WP10 tests)

PINS = json.loads((RL / "rl-pins.json").read_text())
PI = json.loads((RL / "pi-layer.json").read_text())
STAGES = build.parse_dockerfile(DOCKERFILE.read_text())

# The operator kit's pins (pins/miles-lightning.env of the Miles for Lightning workstream, VERIFIED
# there on 2026-10-29 from the registry, the git heads inside the image and the CPU self test; the
# Lightning patch of Miles 35adf71 and the Megatron-LM recompute patch since 2026-10-30, as the
# manifest of the kit's SIF c23bb2a006c2 records them).
KIT = {
    "MILES_BASE_IMAGE": "docker.io/radixark/miles@sha256:0721324f419b78597adfbcf4512880275777a4de0a703bc9621449da939ac196",
    "MILES_BASE_INDEX_DIGEST": "sha256:c01726492a798c9b9ceef7e763d3885d01bd02b2151a59a6e48bd978ff6d33e2",
    "MILES_COMMIT": "5e392cf2cef761d4508e81b2a8f4c4b191d7a73c",
    "MILES_BRANCH_COMMIT": "35adf71160cd2aa5fd23f5f2769c54f2d64c8c67",
    "MILES_PATCH_SHA256_0001": "a659ceab9653d8c482b4cb1c21fbbba7357c8ece0a26736c54c3a34bda0241bc",
    "MILES_PATCH_SHA256_0002": "74a9c342a5f1336fda30da0b70ede2e6d0222c8a87194438ade6aedb1828c3ac",
    "SGLANG_COMMIT": "77bf840a2d67e1d7afa097aa393860ad03f8d73b",
    "SGLANG_PATCH_SHA256_0001": "b9ea7428f75a0ae041a8c3580c38b430f0f1cfd15044c02248e2aa63965a5d7a",
    "MEGATRON_LM_COMMIT": "4716f75475c78e2fc2c6f0d3af095f1681b770b4",
    "MEGATRON_PATCH_SHA256_0001": "0d93681768cf5e9fac617a2a31e214d38f5b82b0076d4d10933f34cc09f98ab6",
    "MEGATRON_BRIDGE_COMMIT": "07d61e1547a8356cc34928f7eb20226d2f9db3fa",
    "EXPECT_TRANSFORMERS_MAJOR_MINOR": "5.8",
    "LIGHTNING_REVISION": "a9904d24bcc1d289a1950fa9d2b978c47cf903b9",
    "LIGHTNING_LAYERS": 52,
}


def sha256(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def aes_tree(tmp_path_factory):
    """The vendored AutoEnvScaling tree with the d153 patch, as the rl step makes it."""
    dest = tmp_path_factory.mktemp("aes") / "autoenvscaling"
    if not shutil.which("git"):
        pytest.skip("git is needed to apply the pinned patches")
    real = build.rl_inputs
    build.rl_inputs = lambda: RL
    try:
        build.extract_aes(PINS, dest)
    finally:
        build.rl_inputs = real
    return dest


# == pins ====================================================================


def test_pins_equal_the_operator_kit():
    ref = PINS["reference_image"]
    assert ref["ref"] == KIT["MILES_BASE_IMAGE"] and ref["index_digest"] == KIT["MILES_BASE_INDEX_DIGEST"]
    assert ref["tag"] == "radixark/miles:pr-1631-deps-d92ce7930"
    src = PINS["sources"]
    assert src["miles"]["commit"] == KIT["MILES_COMMIT"]
    assert src["miles"]["patched_branch_commit"] == KIT["MILES_BRANCH_COMMIT"]
    assert [p["sha256"] for p in src["miles"]["patches"]] == [KIT["MILES_PATCH_SHA256_0001"],
                                                              KIT["MILES_PATCH_SHA256_0002"]]
    assert src["sglang"]["commit"] == KIT["SGLANG_COMMIT"]
    # the kit's parser fix, then this image's own: the Rust gRPC extension made optional (the kit's
    # Miles image has a Rust toolchain, this image has none)
    assert [p["sha256"] for p in src["sglang"]["patches"]][:1] == [KIT["SGLANG_PATCH_SHA256_0001"]]
    assert [p["file"] for p in src["sglang"]["patches"]][1:] == ["patches/sglang/0002-rust-grpc-extension-optional.patch"]
    assert src["megatron-lm"]["commit"] == KIT["MEGATRON_LM_COMMIT"]
    assert [p["sha256"] for p in src["megatron-lm"]["patches"]] == [KIT["MEGATRON_PATCH_SHA256_0001"]]
    assert src["megatron-bridge"]["commit"] == KIT["MEGATRON_BRIDGE_COMMIT"] and not src["megatron-bridge"]["patches"]
    assert PINS["expect"]["transformers_major_minor"] == KIT["EXPECT_TRANSFORMERS_MAJOR_MINOR"]
    assert PINS["expect"]["lightning_layers"] == KIT["LIGHTNING_LAYERS"] and PINS["expect"]["mtp_pattern"] == "*E"
    assert PINS["tokenizer"]["revision"] == KIT["LIGHTNING_REVISION"]
    # the editable installs and the installed copy, as the Miles image has them
    assert {k: v["editable"] for k, v in src.items()} == {"sglang": True, "megatron-lm": True,
                                                          "megatron-bridge": False, "miles": True}
    assert src["sglang"]["install"] == "python"
    assert {k: v["repo"] for k, v in src.items()} == {
        "sglang": "sgl-project/sglang", "megatron-lm": "radixark/Megatron-LM",
        "megatron-bridge": "radixark/Megatron-Bridge", "miles": "radixark/miles"}
    for source in src.values():
        assert re.fullmatch(r"[0-9a-f]{40}", source["commit"]) and source["path"].startswith(PINS["source_root"] + "/")


def test_the_task_base_and_the_reference_share_cuda_and_torch():
    """The decision's VERIFIED facts in the repository: the task image's serve stack is torch 2.11.0
    for CUDA 13.0 (judge-serve.txt), as the RL venv pins it; the base is glibc 2.35."""
    serve = (ENV / "locks" / "judge-serve.txt").read_text()
    assert re.search(r"^torch==2\.11\.0\+cu130 ", serve, re.M)
    assert re.search(r"^nvidia-cuda-runtime==13\.0\.", serve, re.M)
    assert PINS["torch"] == "2.11.0+cu130" and PINS["torch_index"].endswith("/whl/cu130")
    assert build.PLATFORM_GLIBC == (2, 35) and PINS["expect"]["glibc"] == "2.35"
    assert PINS["python"] == build.IMAGE_PYTHON and PINS["venv"] == str(build.RL_VENV)
    assert "/usr/local/cuda-13.0" in build.IMAGE_LIBRARY_DIRS


def test_tokenizer_pins_match_the_model_listing():
    files = {e["path"]: e for e in json.loads((ENV / "model-files.json").read_text())}
    sources = json.loads((ENV / "sources.json").read_text())
    assert sources["model"] == [PINS["tokenizer"]["repo"], PINS["tokenizer"]["revision"]]
    assert sorted(PINS["tokenizer"]["files"]) == sorted(build.RL_TOKENIZER_FILES)
    assert set(PINS["tokenizer"]["files"]) <= set(files)
    # the one large file of the six carries its sha256 in the hub listing
    assert files["tokenizer.json"]["lfs"]["oid"] == PINS["tokenizer"]["files"]["tokenizer.json"]


def test_vendored_files_equal_their_pins():
    assert sha256(RL / PINS["autoenvscaling"]["archive"]) == PINS["autoenvscaling"]["sha256"]
    for source in PINS["sources"].values():
        for patch in source["patches"]:
            if not patch["file"].startswith("autoenvscaling:"):
                assert sha256(RL / patch["file"]) == patch["sha256"], patch["file"]
    for patch in PINS["autoenvscaling"]["patches"]:
        assert sha256(RL / patch["file"]) == patch["sha256"]
    with tarfile.open(RL / PINS["autoenvscaling"]["archive"]) as tar:
        tops = {Path(m.name).parts[1] for m in tar.getmembers() if len(Path(m.name).parts) > 1}
        assert {Path(m.name).parts[0] for m in tar.getmembers()} == {"autoenvscaling"}
    assert tops == set(PINS["autoenvscaling"]["paths"])
    # the archive is gzip without a name or time: rebuilt from the same commit it is byte equal
    raw = (RL / PINS["autoenvscaling"]["archive"]).read_bytes()
    assert raw[:2] == b"\x1f\x8b" and raw[4:8] == b"\0\0\0\0" and not raw[3] & 0x08


def test_vendored_megatron_and_the_aes_constraints():
    vendored = PINS["sources"]["megatron-lm"]["vendored"]
    kept = ROOT / vendored["kept_at"]
    assert sha256(kept / vendored["archive"]) == vendored["sha256"]
    assert sha256(kept / vendored["commit_object"]) == vendored["commit_object_sha256"]
    # outside the build context (the protected text check scans environment/); the build looks in environment/rl
    assert not (RL / vendored["archive"]).exists() and not (RL / vendored["commit_object"]).exists()
    raw = (kept / vendored["commit_object"]).read_bytes()
    # the raw commit object hashes (as git does) to the pinned commit and names the pinned tree
    assert hashlib.sha1(b"commit %d\0" % len(raw) + raw).hexdigest() == PINS["sources"]["megatron-lm"]["commit"]
    assert raw.startswith(f"tree {vendored['tree']}\n".encode())
    with tarfile.open(kept / vendored["archive"]) as tar:
        assert {Path(m.name).parts[0] for m in tar.getmembers()} == {"Megatron-LM"}
    assert all(not s.get("vendored") for n, s in PINS["sources"].items() if n != "megatron-lm")
    cfg = PINS["aes_venv"]
    lines = [line for line in (RL / cfg["constraints"]).read_text().splitlines() if line and not line.startswith("#")]
    tested = dict(line.split("==") for line in lines)
    assert tested["harbor"] == cfg["harbor"]["version"] == "0.23.0" and "autoenvscaling" not in tested
    assert all(re.fullmatch(r"[A-Za-z0-9._-]+==[0-9][0-9A-Za-z.+!-]*", line) for line in lines)
    assert [w["name"] for w in cfg["editable_build_requires"]] == ["editables"]
    for wheel in cfg["editable_build_requires"]:
        assert wheel["url"].endswith(f"-{wheel['version']}-py3-none-any.whl") and re.fullmatch(r"[0-9a-f]{64}", wheel["sha256"])
    # flash-attn builds only the Work architectures, with fewer compilers at once
    fa = PINS["build_recipes"]["flash-attn"]["env"]
    assert fa["FLASH_ATTN_CUDA_ARCHS"] == "90;100;120" and int(fa["MAX_JOBS"]) < 16
    # apex builds APEX_PARALLEL_BUILD extensions at once, each with MAX_JOBS compilers: together the stage
    # build's 16 CPUs, not 8 x 16
    apex = PINS["build_recipes"]["apex"]["env"]
    assert int(apex["APEX_PARALLEL_BUILD"]) * int(apex["MAX_JOBS"]) == 16
    assert PINS["reference_image"]["os_release"] == {"ID": "ubuntu", "VERSION_ID": "24.04"}
    assert PINS["reference_image"]["kit_adds"] == ["tomli-w"]
    # the lock's decisions from the facts (V3_PLAN.md, "Lock decisions"): each with its reason
    assert PINS["lock"]["local_wheel_sources"] == {}  # the release the Miles image installed from is gone
    for key in ("left_out", "accepted_modifications"):
        assert PINS["lock"][key] and all(isinstance(v, str) and len(v) > 40 for v in PINS["lock"][key].values()), key
    for group in (PINS["lock"]["extra_wheels"], PINS["wheel_overrides"]):
        for name, item in group.items():
            assert re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) and item["url"].startswith("https://"), name
            assert item["url"].endswith(".whl") and len(item["why"]) > 40, name
    # setuptools 81.0.0 of the image gives way to the last release Megatron-LM and Megatron-Bridge build with
    assert "setuptools" in PINS["lock"]["left_out"] and PINS["lock"]["extra_wheels"]["setuptools"]["version"] == "79.0.1"
    # what the Miles image met from its system site, which the rl venv (no system site packages) does not see: SGLang
    # and openai need distro, matplotlib pyparsing, google-auth and msal cryptography
    assert {n: PINS["lock"]["extra_wheels"][n]["version"] for n in ("distro", "pyparsing", "cryptography")} == {
        "distro": "1.9.0", "pyparsing": "3.1.1", "cryptography": "41.0.7"}
    assert "--system-site-packages" not in (TOOLS / "build.py").read_text()
    # a wheel of another file than the image's only with its reason
    assert [n for n, i in PINS["wheel_overrides"].items() if i.get("accept_record_difference")] == ["sglang-router"]
    sources = {n: r["source"] for n, r in PINS["build_recipes"].items() if r.get("source")}
    assert sorted(sources) == ["apex", "deep-ep", "fake-int4-quant-cuda", "flash-attn", "flash-attn-3",
                               "transformer-engine-torch"]
    for source in sources.values():
        assert re.fullmatch(r"[0-9a-f]{64}", source["sha256"]) if source["kind"] == "sdist" else \
            re.fullmatch(r"[0-9a-f]{40}", source["commit"])
    # DeepEP's archive has no .git, so its setup.py adds no git suffix to 1.2.1, the image's version
    assert sources["deep-ep"]["url"].endswith("/archive/9af0e0d0e74f3577af1979c9b9e1ac2cad0104ee.tar.gz")


def test_megatron_patch_applies_to_the_vendored_commit(tmp_path):
    """The MambaStack recompute patch applies to 4716f75 (the vendored archive's file) and gives the
    recompute branch self test check 14 looks for."""
    if not shutil.which("git"):
        pytest.skip("git is needed to apply the pinned patch")
    source = PINS["sources"]["megatron-lm"]
    vendored = source["vendored"]
    patch = RL / source["patches"][0]["file"]
    touched = re.findall(r"^\+\+\+ b/(\S+)", patch.read_text(), re.M)
    assert touched == ["megatron/core/ssm/mamba_block.py"]
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    with tarfile.open(ROOT / vendored["kept_at"] / vendored["archive"]) as tar:
        data = tar.extractfile(f"Megatron-LM/{touched[0]}").read()
    (tmp_path / touched[0]).parent.mkdir(parents=True)
    (tmp_path / touched[0]).write_bytes(data)
    assert "recompute_granularity == 'full' and self.training" not in data.decode()
    subprocess.run(["git", "apply", str(patch)], cwd=tmp_path, check=True)
    text = (tmp_path / touched[0]).read_text()
    assert "def _checkpointed_forward(" in text and "recompute_granularity == 'full' and self.training" in text


# git blob of python/pyproject.toml at SGLang 77bf840 (git ls-tree, VERIFIED 2026-11-04)
SGLANG_77BF840_PYPROJECT_BLOB = "9c8786d91e47728715b96a5b9cf353a7746ed753"


def _hunk_preimage(patch_text: str) -> str:
    """The lines one hunk patch needs in the file (context and removed lines)."""
    body = patch_text.split("\n@@", 1)[1].split("\n", 1)[1]
    return "".join(line[1:] + "\n" for line in body.splitlines() if line[:1] in (" ", "-"))


def test_sglang_rust_patch_makes_the_grpc_extension_optional(tmp_path):
    """Patch 0002 changes only python/pyproject.toml of 77bf840 (its index names that file's blob) and
    leaves the one Rust extension there optional, as rust_extensions_skipped names it; the rl step's
    reading of the table agrees."""
    if not shutil.which("git"):
        pytest.skip("git is needed to apply the pinned patch")
    source = PINS["sources"]["sglang"]
    entry = source["patches"][1]
    patch = RL / entry["file"]
    text = patch.read_text()
    assert re.findall(r"^\+\+\+ b/(\S+)", text, re.M) == ["python/pyproject.toml"]
    assert re.search(r"^index ([0-9a-f]{40})\.\.", text, re.M).group(1) == SGLANG_77BF840_PYPROJECT_BLOB
    assert [line for line in text.splitlines() if line.startswith("-") and not line.startswith("---")] == []
    project = tmp_path / "python" / "pyproject.toml"
    project.parent.mkdir()
    project.write_text("[[tool.setuptools-rust.ext-modules]]\n" + _hunk_preimage(text))
    assert build.setuptools_rust_targets(project) == {"sglang.srt.grpc._core": False}
    subprocess.run(["git", "apply", str(patch)], cwd=tmp_path, check=True)
    assert build.setuptools_rust_targets(project) == {"sglang.srt.grpc._core": True}
    assert source["rust_extensions_skipped"]["modules"] == ["sglang.srt.grpc._core"]
    # no other source names Rust modules it leaves unbuilt
    assert [n for n, s in PINS["sources"].items() if s.get("rust_extensions_skipped")] == ["sglang"]


def test_rust_skip_needs_named_optional_extensions_and_no_toolchain(tmp_path, monkeypatch):
    """The rl step skips a Rust extension only for the absent toolchain: every declared extension is
    optional and named, rustc and cargo are on neither the build's PATH nor the venv's bin, and the
    module is not built afterwards."""
    monkeypatch.setattr(build, "RL_VENV", tmp_path / "venv")
    (tmp_path / "venv" / "bin").mkdir(parents=True)
    tree = tmp_path / "sglang"
    project = tree / "python" / "pyproject.toml"
    project.parent.mkdir(parents=True)
    table = '[[tool.setuptools-rust.ext-modules]]\ntarget = "sglang.srt.grpc._core"\npath = "x/Cargo.toml"\n'
    project.write_text(table + "optional = true\n")
    source = {"path": str(tree), "install": "python",
              "rust_extensions_skipped": {"modules": ["sglang.srt.grpc._core"], "why": "test"}}
    bare = tmp_path / "bin"
    bare.mkdir()
    env = {"PATH": str(bare)}
    assert build.rust_skip_before_install("sglang", source, env) == ["sglang.srt.grpc._core"]
    # a source with no Rust table needs no entry; one that declares a module needs it named
    assert build.rust_skip_before_install("miles", {"path": str(tmp_path / "none")}, env) == []
    with pytest.raises(build.BuildError, match="declares the Rust extensions"):
        build.rust_skip_before_install("sglang", {"path": str(tree), "install": "python"}, env)
    # a toolchain anywhere on the build's PATH, the venv's bin included, is refused
    for where in (bare, tmp_path / "venv" / "bin"):
        tool = where / "cargo"
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
        with pytest.raises(build.BuildError, match="cargo"):
            build.rust_skip_before_install("sglang", source, env)
        tool.unlink()
    project.write_text(table)  # not optional: the build would fail for want of a toolchain
    with pytest.raises(build.BuildError, match="not optional"):
        build.rust_skip_before_install("sglang", source, env)
    site = tmp_path / "site"
    assert build.rust_modules_built(source, ["sglang.srt.grpc._core"], site) == []
    built = tree / "python" / "sglang" / "srt" / "grpc" / "_core.cpython-312-x86_64-linux-gnu.so"
    built.parent.mkdir(parents=True)
    built.write_bytes(b"\x7fELF")
    assert build.rust_modules_built(source, ["sglang.srt.grpc._core"], site) == [str(built)]


def test_aes_tree_and_patches(aes_tree):
    assert build.tree_files_digest(aes_tree) == PINS["autoenvscaling"]["patched_tree_sha256"]
    for patch in PINS["sources"]["miles"]["patches"]:
        assert build.check_patch(patch, aes_tree) == aes_tree / patch["file"].split(":", 1)[1]
    text = (aes_tree / "autoenvscaling" / "sandbox" / "harbor_e2b.py").read_text()
    consts = {n.targets[0].id: n.value.value for n in ast.parse(text).body
              if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Constant)}
    assert consts["D153_IMPORT_PATH"] == harbor_env.IMPORT_PATH == "d153rl.harbor_env:D153BrokerEnvironment"
    assert 'if env_type == "d153":\n        return {"import_path": D153_IMPORT_PATH}' in text
    assert '"d153": D153_IMPORT_PATH}.get(env_type, env_type)' in text
    # the Pi pins are AutoEnvScaling's own, and the layer lands where its installer looks first
    pi_agent = (aes_tree / "autoenvscaling" / "evals" / "pi_agent.py").read_text()
    assert f'NODE_VERSION = "{PI["node"]["version"]}"' in pi_agent
    assert f'PI_VERSION = "{PI["pi"]["version"]}"' in pi_agent
    assert f'PI_PACKAGE = "{PI["pi"]["package"]}"' in pi_agent
    assert f'NODE_DIR={PI["layer"]["root"]}\n' in pi_agent
    # the exp2-lightning presets and the Miles patch notes are in the tree
    assert '"exp2-lightning": exp2_lightning,' in (aes_tree / "autoenvscaling/training/miles/config.py").read_text()


def test_aes_lightning_presets_render_the_alltoall_dispatcher(aes_tree):
    """AutoEnvScaling 720d5d9 (9a003bb): both Lightning presets render the alltoall MoE token
    dispatcher (DeepEP's intranode combine faulted on 8 x H200 at 126k with flex), the other presets
    keep the release's flex; and the Lightning patch (afe7131) carries moe_shared_expert_overlap and
    the flex backend from the arguments to the bridge provider, which provider.finalize() needs."""
    config = _load("d153_aes_miles_config", aes_tree / "autoenvscaling" / "training" / "miles" / "config.py")
    dispatcher = {}
    for name, preset in config.PRESETS.items():
        argv = preset().train_args()
        if "--moe-token-dispatcher-type" in argv:
            dispatcher[name] = argv[argv.index("--moe-token-dispatcher-type") + 1]
    assert dispatcher["exp2-lightning"] == dispatcher["exp2-lightning-pp2"] == "alltoall"
    assert {v for k, v in dispatcher.items() if not k.startswith("exp2-lightning")} == {"flex"}
    lightning = PINS["sources"]["miles"]["patches"][1]
    text = build.check_patch(lightning, aes_tree).read_text()
    assert 'provider.moe_shared_expert_overlap = bool(getattr(args, "moe_shared_expert_overlap", False))' in text
    assert "provider.moe_flex_dispatcher_backend = args.moe_flex_dispatcher_backend" in text


def test_a_changed_archive_or_patch_is_refused(tmp_path, monkeypatch):
    inputs = tmp_path / "rl"
    shutil.copytree(RL, inputs)
    monkeypatch.setattr(build, "rl_inputs", lambda: inputs)
    patch = inputs / PINS["sources"]["sglang"]["patches"][0]["file"]
    patch.write_text(patch.read_text() + "\n")
    with pytest.raises(build.BuildError, match="not the pinned patch"):
        build.check_patch(PINS["sources"]["sglang"]["patches"][0])
    with pytest.raises(build.BuildError, match="needs the AutoEnvScaling tree"):
        build.rl_patch_path(PINS["sources"]["miles"]["patches"][0])
    archive = inputs / PINS["autoenvscaling"]["archive"]
    archive.write_bytes(archive.read_bytes() + b"\0")
    with pytest.raises(build.BuildError, match="not the pinned AutoEnvScaling archive"):
        build.extract_aes(PINS, tmp_path / "aes")


# == Dockerfile and steps ====================================================


def test_dockerfile_runs_the_rl_steps_after_work_and_before_assets():
    steps = [build.run_step(op["command"]) for op in STAGES[1]["ops"] if op["op"] == "RUN"]
    assert steps == list(build.IMAGE_STEPS)
    i = steps.index("work")
    assert steps[i:i + 7] == ["work", "rl", "rl-ext", "aes", "pi", "rl-check", "assets"]
    copies = [op for op in STAGES[1]["ops"] if op["op"] == "COPY" and op["src"] == ["rl/"]]
    assert [op["dst"] for op in copies] == [str(build.RL_INPUTS) + "/"] == ["/opt/d153/rl/"]
    # the source builds and the self test (which imports them) stay out of the M1 stage builds
    assert {"rl", "aes", "pi"} <= set(build.NON_GPU_STEPS)
    assert not {"rl-ext", "rl-check"} & set(build.NON_GPU_STEPS)
    # the RL steps set no variables on their RUN lines; a build's switches come from its recipe
    for op in STAGES[1]["ops"]:
        if op["op"] == "RUN" and build.run_step(op["command"]) in ("rl", "rl-ext", "aes", "pi", "rl-check"):
            assert op["command"].startswith("/usr/bin/python3.12 -I -B"), op["command"]


def test_rl_trees_stay_out_of_the_judge_view_and_the_pristine_walk():
    assert "/opt/rl" in build.PRISTINE_EXCLUDES and "/opt/venvs" in build.PRISTINE_EXCLUDES
    for path in ("/opt/rl", "/opt/venvs/rl", "/opt/venvs/aes", str(build.PI_LAYER_DIR), str(build.RL_INPUTS)):
        assert not [t for t in build.JUDGE_AUTHORITY_TREES if path == t or path.startswith(t + "/")], path
    # the Pi layer, the RL pins and the image records sit in the Work view's /opt/d153 tree
    assert str(build.PI_LAYER_DIR).startswith("/opt/d153/") and "/opt/d153" in build.AUTHORITY_TREES


def test_rl_inputs_are_the_context_on_the_host_and_the_copy_in_the_image(monkeypatch):
    assert build.rl_inputs() == RL
    monkeypatch.setattr(build, "HERE", build.TOOLS)
    assert build.rl_inputs() == build.RL_INPUTS


def test_the_work_image_keeps_no_node_runtime_on_its_path():
    """The Pi layer's node lives only inside its archive: the layer root is data in pi-layer.json,
    the step writes below /opt/d153/pi-layer and nothing names the layer root in the recipe."""
    text = (DOCKERFILE.read_text() + (TOOLS / "build.py").read_text()).lower()
    assert PI["layer"]["root"] not in text and "npm install" not in text
    assert build.PI_LAYER_DIR == build.D153 / "pi-layer"
    assert PI["layer"]["root"] not in [str(p) for p in (build.RL_VENV, build.AES_VENV, build.TOOLS)]


def test_v3_gates_mount_point(tmp_path):
    toml = (ROOT / "task.toml").read_text()
    assert f'path = "{build.V3_GATES_MOUNT}"' in toml and PINS["gates_mount"] == str(build.V3_GATES_MOUNT)
    assert any(str(build.V3_GATES_MOUNT).startswith(root + "/") for root in build.PRISTINE_EXCLUDES)
    path = build.v3_gates_mount_point(tmp_path / "assets" / "d153-v3-gates")
    assert path.is_dir() and stat.S_IMODE(os.lstat(path).st_mode) == build.V3_GATES_MODE == 0o755
    (path / "WP-v3-2.json").write_text("{}")
    with pytest.raises(build.BuildError, match="carries no gate record"):
        build.v3_gates_mount_point(path)
    (tmp_path / "file").write_text("")
    with pytest.raises(build.BuildError, match="launch guard"):
        build.v3_gates_mount_point(tmp_path / "file")


# == locks ===================================================================


def test_lock_status():
    assert build.lock_status(ENV / "locks" / "aes.txt") == "complete"
    assert build.lock_status(ENV / "locks" / "rl.txt") in ("pending", "complete")
    assert build.lock_status(ENV / "locks" / "no-such-lock.txt") == "missing"


def test_rl_lock_and_builds_agree_on_their_state():
    status = build.lock_status(ENV / "locks" / "rl.txt")
    builds = build.load_rl_builds(ENV / "locks" / "rl-builds.json")
    assert builds["status"] == status
    if status == "pending":
        assert build.requirement_lines(ENV / "locks" / "rl.txt") == [] and builds["builds"] == []
        assert "build.py rl-facts" in (ENV / "locks" / "rl.txt").read_text()
    else:
        items = build.requirement_lines(ENV / "locks" / "rl.txt")
        sources = {build.normalize(s["distribution"]) for s in PINS["sources"].values()}
        assert not sources & {build.normalize(i["name"]) for i in items}
        assert all(i["filename"].endswith(".whl") for i in items) and not builds["unresolved"]
        # the versions the rl step compares with the installed ones: torch's (percent encoded in its URL) is
        # the pinned spelling, and no version keeps a percent escape
        assert [i["version"] for i in items if build.normalize(i["name"]) == "torch"] == [PINS["torch"]]
        assert not [i["version"] for i in items if "%" in i["version"] or "%" in i["filename"]]
        assert {i["version"] for i in items if build.normalize(i["name"]) in ("torchao", "torchcodec")} == {
            "0.17.0+cu130", "0.11.1+cu130"}


def test_aes_lock():
    items = build.requirement_lines(ENV / "locks" / "aes.txt")
    text = (ENV / "locks" / "aes.txt").read_text()
    names = {build.normalize(i["name"]): i for i in items}
    cfg = PINS["aes_venv"]
    assert (names["harbor"]["url"], names["harbor"]["sha256"]) == (cfg["harbor"]["url"], cfg["harbor"]["sha256"])
    assert names["harbor"]["version"] == "0.23.0" and names["tomli-w"]
    assert all(i["filename"].endswith(".whl") for i in items)
    assert not set(cfg["left_out"]) & set(names) and "autoenvscaling" not in names
    assert f"--exclude-newer {cfg['exclude_newer']}" in text and "glibc 2.35" in text
    # every package of the lock at the version of the venv the operator live tested
    assert f"-c {cfg['constraints']}" in text and "# decided by exclude_newer: none" in text
    assert f"sha256 {sha256(RL / cfg['constraints'])}" in text
    tested = dict(line.split("==") for line in (RL / cfg["constraints"]).read_text().splitlines()
                  if line and not line.startswith("#"))
    tested = {build.normalize(k): v for k, v in tested.items()}
    assert all(tested[n] == i["version"] for n, i in names.items()), {n: (i["version"], tested.get(n))
                                                                       for n, i in names.items()
                                                                       if tested.get(n) != i["version"]}
    for item in items:  # every wheel installs on CPython 3.12, x86_64, glibc 2.35
        assert build.wheel_tag_set(item["filename"]) & set(build.target_tags()), item["filename"]
    assert cfg["links"] == ["harbor"]
    compile(build.AES_IMPORT_CHECK, "aes-import-check", "exec")


def _write_lock(path: Path, lines, status="complete"):
    path.write_text("\n".join([f"# status: {status}", *lines]) + "\n")


def _line(name, version, kind="py3-none-any"):
    digest = hashlib.sha256(f"{name}{version}".encode()).hexdigest()
    return f"{name} @ https://files.pythonhosted.org/packages/x/{name}-{version}-{kind}.whl --hash=sha256:{digest}"


def test_rl_step_refusals_before_anything_is_installed(tmp_path, monkeypatch):
    locks = tmp_path / "locks"
    locks.mkdir()
    monkeypatch.setattr(build, "locks_dir", lambda: locks)
    monkeypatch.setattr(build, "rl_inputs", lambda: RL)
    monkeypatch.setattr(build, "call", lambda *a, **k: pytest.fail("nothing may run before the lock checks"))
    shutil.copyfile(ENV / "locks" / "rl.txt", locks / "rl.txt")
    if build.lock_status(locks / "rl.txt") == "pending":
        with pytest.raises(build.BuildError, match="is pending, not complete: run `build.py rl-facts"):
            build.step_rl(None)
    _write_lock(locks / "rl.txt", [_line("torch", "2.11.0+cu130", "cp312-cp312-manylinux_2_28_x86_64")],
                status="unresolved")
    with pytest.raises(build.BuildError, match="is unresolved"):
        build.step_rl(None)
    _write_lock(locks / "rl.txt", [_line("torch", "2.11.0+cu130", "cp312-cp312-manylinux_2_28_x86_64"),
                                   _line("miles", "0.1.0")])
    with pytest.raises(build.BuildError, match="pinned sources build: \\['miles'\\]"):
        build.step_rl(None)
    digest = "0" * 64
    _write_lock(locks / "rl.txt", [_line("torch", "2.11.0+cu130", "cp312-cp312-manylinux_2_28_x86_64"),
                                   f"apex @ https://files.pythonhosted.org/packages/x/apex-0.1.tar.gz --hash=sha256:{digest}"])
    with pytest.raises(build.BuildError, match="source distributions"):
        build.step_rl(None)
    _write_lock(locks / "rl.txt", [_line("torch", "2.10.0+cu130", "cp312-cp312-manylinux_2_28_x86_64")])
    with pytest.raises(build.BuildError, match="pins torch"):
        build.step_rl(None)
    (locks / "rl-builds.json").write_text(json.dumps({"format": 1, "status": "pending", "builds": []}))
    with pytest.raises(build.BuildError, match="is pending, not complete"):
        build.step_rl_ext(None)


def test_vendored_checkout_restores_the_pinned_commit(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("git is needed")
    source = PINS["sources"]["megatron-lm"]
    kept = ROOT / source["vendored"]["kept_at"]
    inputs = tmp_path / "rl"
    inputs.mkdir()
    monkeypatch.setattr(build, "rl_inputs", lambda: inputs)
    with pytest.raises(build.BuildError, match="is missing: copy setup/vendor/megatron-lm-4716f75.tar.gz"):
        build.restore_vendored_checkout(source, tmp_path / "none")
    for name in (source["vendored"]["archive"], source["vendored"]["commit_object"]):
        shutil.copy(kept / name, inputs / name)

    def no_network(repo, ref, dest):
        Path(dest).mkdir(parents=True, exist_ok=True)  # git init ran, then the fetch failed
        raise subprocess.CalledProcessError(128, ["git", "fetch"])

    monkeypatch.setattr(build, "git_checkout", no_network)
    dest = tmp_path / "Megatron-LM"
    build.source_checkout(source, dest)
    record = build.git_diff_record(dest)
    assert record["head"] == source["commit"] and record["diff_bytes"] == 0
    assert (dest / "megatron" / "core" / "datasets" / "Makefile").is_file()
    # a source without a vendored copy keeps the error
    with pytest.raises(subprocess.CalledProcessError):
        build.source_checkout(PINS["sources"]["miles"], tmp_path / "miles")
    # a changed commit object is refused
    (inputs / source["vendored"]["commit_object"]).write_bytes((kept / source["vendored"]["commit_object"]).read_bytes()
                                                               + b"\n")
    with pytest.raises(build.BuildError, match="not the vendored file"):
        build.restore_vendored_checkout(source, tmp_path / "again")


def test_rl_build_sources_with_a_subdirectory(tmp_path, monkeypatch):
    def fake_checkout(repo, ref, dest):
        (Path(dest) / ".git").mkdir(parents=True)
        (Path(dest) / "hopper").mkdir()

    monkeypatch.setattr(build, "git_checkout", fake_checkout)
    entry = {"name": "flash_attn_3", "source": {"kind": "git", "repo": "Dao-AILab/flash-attention",
                                                "commit": "f" * 40, "subdirectory": "hopper"}}
    assert build.fetch_rl_build_source(entry, tmp_path) == (tmp_path / "flash-attn-3" / "hopper").resolve()
    entry["source"]["subdirectory"] = "../elsewhere"
    with pytest.raises(build.BuildError, match="not a directory of the checkout"):
        build.fetch_rl_build_source(entry, tmp_path)
    entry["source"].pop("subdirectory")
    assert build.fetch_rl_build_source(entry, tmp_path) == tmp_path / "flash-attn-3"


# git blob of setup.py at NVIDIA/apex 10417ace (git ls-tree, VERIFIED 2026-11-04)
APEX_10417ACE_SETUP_BLOB = "c4f2fa318c97fdf5ac7f1a0066d19878393dc614"


def test_apex_patch_lets_a_minor_cuda_version_differ(tmp_path):
    """apex's setup.py at 10417ace raises unless nvcc's release equals torch.version.cuda (13.3 against
    13.0 here); the pinned patch, against that file's blob, refuses only another major version, as torch's
    own extension builder does."""
    if not shutil.which("git"):
        pytest.skip("git is needed to apply the pinned patch")
    recipe = PINS["build_recipes"]["apex"]
    assert recipe["source"] == {"kind": "git", "repo": "NVIDIA/apex", "commit": "10417aceddd7d5d05d7cbf7b0fc2daad1105f8b4"}
    (entry,) = recipe["patches"]
    assert sha256(RL / entry["file"]) == entry["sha256"]
    text = (RL / entry["file"]).read_text()
    assert re.findall(r"^\+\+\+ b/(\S+)", text, re.M) == ["setup.py"]
    assert re.search(r"^index ([0-9a-f]{40})\.\.", text, re.M).group(1) == APEX_10417ACE_SETUP_BLOB
    setup = tmp_path / "setup.py"
    setup.write_text(_hunk_preimage(text))
    assert "    if (bare_metal_version != torch_binary_version):\n" in setup.read_text()
    subprocess.run(["git", "apply", str(RL / entry["file"])], cwd=tmp_path, check=True)
    after = setup.read_text()
    assert "bare_metal_version != torch_binary_version" not in after
    assert "    if bare_metal_version.major != torch_binary_version.major:\n        raise RuntimeError(" in after
    # lock rl carried the patch into the build entry the image's rl-ext reads
    builds = {b["name"]: b for b in build.load_rl_builds(ENV / "locks" / "rl-builds.json")["builds"]}
    assert builds["apex"]["patches"] == recipe["patches"]
    assert [n for n, b in builds.items() if b.get("patches")] == ["apex"]


def test_include_overlay_respells_torchs_list_inl_for_gcc_11(tmp_path, monkeypatch):
    """nvcc 13.3 with gcc 11.4 stops on torch 2.11.0's ATen/core/List_inl.h line 202 (measured in the v2 task
    SIF); the overlay's patch spells it as torch 2.13 does, rl-ext puts the overlay first for every build (no
    recipe sets NVCC_PREPEND_FLAGS itself), the installed header is checked by its digest and never changed."""
    if not shutil.which("git"):
        pytest.skip("git is needed to apply the pinned patch")
    cfg = PINS["rl_ext_include_overlay"]
    assert sorted(cfg["files"]) == ["ATen/core/List_inl.h"]
    assert cfg["files"]["ATen/core/List_inl.h"]["from"] == "{site}/torch/include/ATen/core/List_inl.h"
    (entry,) = cfg["patches"]
    assert sha256(RL / entry["file"]) == entry["sha256"]
    text = (RL / entry["file"]).read_text()
    assert re.findall(r"^\+\+\+ b/(\S+)", text, re.M) == ["ATen/core/List_inl.h"]
    removed = [line[1:] for line in text.splitlines() if line.startswith("-") and not line.startswith("---")]
    assert removed == ["  return {impl_->list.begin() + static_cast<typename decltype(impl_->list)::difference_type>(pos)};"]
    assert "+  return {impl_->list.begin() + static_cast<typename c10::detail::ListImpl::list_type::difference_type>(pos)};" \
        in text.splitlines()
    builds = build.load_rl_builds(ENV / "locks" / "rl-builds.json")["builds"]
    assert not [b["name"] for b in builds if "NVCC_PREPEND_FLAGS" in (b.get("env") or {})]
    # made from a file with the pinned digest only
    site = tmp_path / "site"
    header = site / "torch" / "include" / "ATen" / "core" / "List_inl.h"
    header.parent.mkdir(parents=True)
    header.write_text(_hunk_preimage(text))
    with pytest.raises(build.BuildError, match="not the pinned file"):
        build.make_include_overlay(cfg, site, tmp_path / "overlay")
    local = json.loads(json.dumps(cfg))
    local["files"]["ATen/core/List_inl.h"]["sha256"] = build.sha256_file(header)
    made = build.make_include_overlay(local, site, tmp_path / "overlay")
    assert made["patches"] == cfg["patches"] and [f["file"] for f in made["files"]] == ["ATen/core/List_inl.h"]
    assert "ListImpl::list_type::difference_type" in (tmp_path / "overlay" / "ATen/core/List_inl.h").read_text()


def test_the_include_overlay_stays_for_nvcc_runs_of_the_rl_venv_only(tmp_path):
    """A first use JIT build in the rl venv (torch's cpp_extension, measured on the B200 machine) stops on the
    same header as rl-ext's builds; rl-ext keeps the overlay in the image and a .pth of the rl venv puts it first
    in NVCC_PREPEND_FLAGS, once, keeping what the variable holds. The other venvs carry torch 2.13 and get none."""
    assert build.RL_RUNTIME_OVERLAY == build.RL_VENV / "include-overlay"
    made, site = tmp_path / "made", tmp_path / "site"
    (made / "ATen" / "core").mkdir(parents=True)
    (made / "ATen" / "core" / "List_inl.h").write_text("patched\n")
    site.mkdir()
    dest = tmp_path / "venv" / "include-overlay"
    got = build.install_runtime_overlay(made, dest, site)
    assert got["dir"] == str(dest) and got["files"] == ["ATen/core/List_inl.h"] and got["pth"] == build.NVCC_OVERLAY_PTH
    assert (dest / "ATen" / "core" / "List_inl.h").read_text() == "patched\n"
    assert got["pth_sha256"] == build.sha256_file(site / build.NVCC_OVERLAY_PTH)
    flag = f"-I{dest}"
    probe = ("import os, site, sys; site.addsitedir(sys.argv[1]); site.addsitedir(sys.argv[1]); "
             "print(os.environ['NVCC_PREPEND_FLAGS'])")
    for before, after in ((None, flag), ("-O2", f"{flag} -O2"), (f"-O2 {flag}", f"-O2 {flag}")):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if before is not None:
            env["NVCC_PREPEND_FLAGS"] = before
        out = subprocess.run([sys.executable, "-I", "-c", probe, str(site)], env=env, capture_output=True,
                             text=True, check=True)
        assert out.stdout.strip() == after
    # a second install replaces the first
    (made / "ATen" / "core" / "List_inl.h").write_text("again\n")
    build.install_runtime_overlay(made, dest, site)
    assert (dest / "ATen" / "core" / "List_inl.h").read_text() == "again\n"


def test_rl_ext_applies_a_recipes_patches_to_a_fresh_checkout(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("git is needed to apply the pinned patch")
    entry = {"name": "apex", "source": PINS["build_recipes"]["apex"]["source"],
             "patches": PINS["build_recipes"]["apex"]["patches"]}
    preimage = _hunk_preimage((RL / entry["patches"][0]["file"]).read_text())

    def fake_checkout(repo, ref, dest):
        subprocess.run(["git", "init", "-q", str(dest)], check=True)
        (Path(dest) / "setup.py").write_text(preimage)

    monkeypatch.setattr(build, "git_checkout", fake_checkout)
    monkeypatch.setattr(build, "rl_inputs", lambda: RL)
    dest = build.fetch_rl_build_source(entry, tmp_path)
    assert dest == tmp_path / "apex" and "bare_metal_version.major" in (dest / "setup.py").read_text()
    # a patch is pinned by digest, and an sdist (built by uv as downloaded) takes none
    bad = dict(entry, name="other", patches=[dict(entry["patches"][0], sha256="0" * 64)])
    with pytest.raises(build.BuildError, match="not the pinned patch"):
        build.fetch_rl_build_source(bad, tmp_path)
    sdist = {"name": "x", "source": {"kind": "sdist", "url": "https://h/x-1.tar.gz", "sha256": "a" * 64},
             "patches": entry["patches"]}
    monkeypatch.setattr(build, "download", lambda *a, **k: pytest.fail("nothing is fetched"))
    with pytest.raises(build.BuildError, match="git source only"):
        build.fetch_rl_build_source(sdist, tmp_path)


def test_a_build_recipe_may_lower_the_job_count(monkeypatch):
    monkeypatch.delenv(build.STAGE_BUILD_ENV, raising=False)
    assert build.work_env()["MAX_JOBS"] == "16"
    assert build.work_env(MAX_JOBS="8", NVCC_THREADS="2")["MAX_JOBS"] == "8"
    assert build.work_env(MAX_JOBS="32")["MAX_JOBS"] == "16"
    env = build.work_env(**build.rl_build_env(PINS["build_recipes"]["flash-attn"], Path("/site")))
    assert env["MAX_JOBS"] == "8" and env["FLASH_ATTN_CUDA_ARCHS"] == "90;100;120" and env["NVCC_THREADS"] == "2"
    monkeypatch.setenv(build.STAGE_BUILD_ENV, "1")
    monkeypatch.setenv(build.MAX_JOBS_ENV, "4")
    assert build.work_env(MAX_JOBS="8")["MAX_JOBS"] == "4"


def _editable_wheel(path: Path, tree: Path, members=None):
    import zipfile

    with zipfile.ZipFile(path, "w") as z:
        z.writestr("_editable_impl_autoenvscaling.pth", f"{tree}\n")
        z.writestr("autoenvscaling/rubrics/terminal-bench.toml", "x = 1\n")
        z.writestr("autoenvscaling-0.1.0.dist-info/entry_points.txt",
                   "[console_scripts]\naes = autoenvscaling.cli:main\nautoenvscaling = autoenvscaling.cli:main\n")
        for name, data in (members or {}).items():
            z.writestr(name, data)
    return path


def test_aes_editable_wheel(tmp_path, monkeypatch):
    tree = tmp_path / "opt" / "rl" / "autoenvscaling"
    (tree / "autoenvscaling").mkdir(parents=True)
    (tree / "autoenvscaling" / "__init__.py").write_text("")
    good = _editable_wheel(tmp_path / "good.whl", tree)
    assert build.check_aes_editable_wheel(good, tree)["pth"] == "_editable_impl_autoenvscaling.pth"
    with pytest.raises(build.BuildError, match="one .pth naming"):
        build.check_aes_editable_wheel(good, tmp_path / "elsewhere")
    copy = _editable_wheel(tmp_path / "copy.whl", tree, {"autoenvscaling/__init__.py": ""})
    with pytest.raises(build.BuildError, match="would shadow the tree"):
        build.check_aes_editable_wheel(copy, tree)
    seen = []

    def fake_call(args, cwd=None, env=None, **kwargs):
        seen.append(([str(a) for a in args], cwd, env))
        _editable_wheel(Path(args[-1]) / "autoenvscaling-0.1.0-py3-none-any.whl", tree)

    monkeypatch.setattr(build, "call", fake_call)
    wheel = build.aes_editable_wheel("/b/python", tree, tmp_path / "out")
    assert wheel.name == "autoenvscaling-0.1.0-py3-none-any.whl"
    argv, cwd, env = seen[0]
    assert argv[:4] == ["/b/python", "-I", "-B", "-c"] and "build_editable" in argv[4] and cwd == tree
    assert env["SOURCE_DATE_EPOCH"] == str(build.ARCHIVE_MTIME)

    def writes_into_tree(args, cwd=None, env=None, **kwargs):
        (tree / "build").mkdir(exist_ok=True)
        (tree / "build" / "lib.txt").write_text("x")
        fake_call(args, cwd, env)

    monkeypatch.setattr(build, "call", writes_into_tree)
    with pytest.raises(build.BuildError, match="wrote into"):
        build.aes_editable_wheel("/b/python", tree, tmp_path / "out")
    # the step no longer builds a regular wheel of AutoEnvScaling
    import inspect

    source = inspect.getsource(build.step_aes)
    assert "aes_editable_wheel(" in source and '"build", "--wheel"' not in source
    assert "str(tree)]" in source  # the import check gets the tree whose paths it asserts
    for line in ("assert launcher.REPO_ROOT == root", "rubric.resolve_rubric('terminal-bench')"):
        assert line in build.AES_IMPORT_CHECK


def test_source_install_commands():
    py = "/opt/venvs/rl/bin/python"
    argv = [str(a) for a in build.source_install_argv(py, PINS["sources"]["sglang"])]
    assert argv[-2:] == ["-e", "/opt/rl/sglang/python"] and "--no-deps" in argv and "--no-build-isolation" in argv
    argv = [str(a) for a in build.source_install_argv(py, PINS["sources"]["megatron-bridge"])]
    assert argv[-1] == "/opt/rl/Megatron-Bridge" and "-e" not in argv
    assert [str(a) for a in build.source_install_argv(py, PINS["sources"]["miles"])][-2:] == ["-e", "/opt/rl/miles"]


def test_build_recipes_and_their_variables(tmp_path):
    recipes = PINS["build_recipes"]
    # the switches the v2 image proved, with the values its setup.py files compare against
    for name, var in (("transformer-engine-torch", "NVTE_PYTORCH_FORCE_BUILD"), ("mamba-ssm", "MAMBA_FORCE_BUILD"),
                      ("causal-conv1d", "CAUSAL_CONV1D_FORCE_BUILD"),
                      ("fast-hadamard-transform", "FAST_HADAMARD_TRANSFORM_FORCE_BUILD")):
        assert recipes[name]["env"] == {var: "TRUE"}, name
    # FlashAttention 3's setup.py would first fetch a release wheel by a guessed URL with no hash
    assert recipes["flash-attn-3"]["env"] == {"FLASH_ATTENTION_FORCE_BUILD": "TRUE"}
    assert recipes["flash-attn"]["env"]["FLASH_ATTENTION_FORCE_BUILD"] == "TRUE"
    env = build.rl_build_env(recipes["deep-ep"], tmp_path / "site")
    assert env == {"NVSHMEM_DIR": f"{tmp_path / 'site'}/nvidia/nvshmem", "LIBRARY_PATH": "/opt/cuda-work/lib64/stubs",
                   "RDMA_CORE_HOME": "/opt/rdma-core", "CPLUS_INCLUDE_PATH": "/opt/cuda-work/include/cccl"}
    assert build.rl_build_env({}, tmp_path) == {}
    # DeepEP's RDMA core and NVSHMEM host links, as the v2 work step made them (build.py step_work)
    assert recipes["deep-ep"]["links"] == {"/opt/rdma-core/include": "/usr/include",
                                           "/opt/rdma-core/lib": "/usr/lib/x86_64-linux-gnu",
                                           "{site}/nvidia/nvshmem/lib/libnvshmem_host.so": "libnvshmem_host.so.3"}
    work = (TOOLS / "build.py").read_text()
    assert 'RDMA_CORE_HOME=str(rdma)' in work and 'link.symlink_to("libnvshmem_host.so.3")' in work


def test_rl_build_links_are_made_where_absent(tmp_path):
    """rl-ext makes a build's links before it builds: a missing path becomes the link, a present one (a link
    the v2 work step made, or a real file) stays, and a link to nothing stops the build."""
    site = tmp_path / "site"
    lib = site / "nvidia" / "nvshmem" / "lib"
    lib.mkdir(parents=True)
    (lib / "libnvshmem_host.so.3").write_bytes(b"ELF")
    (tmp_path / "usr-include").mkdir()
    kept = tmp_path / "rdma" / "lib"
    kept.parent.mkdir()
    kept.symlink_to(tmp_path / "elsewhere")
    entry = {"name": "deep-ep", "links": {str(tmp_path / "rdma" / "include"): str(tmp_path / "usr-include"),
                                          str(kept): str(tmp_path / "usr-lib"),
                                          "{site}/nvidia/nvshmem/lib/libnvshmem_host.so": "libnvshmem_host.so.3"}}
    made = build.rl_build_links(entry, site)
    assert made == [f"{tmp_path / 'rdma' / 'include'} -> {tmp_path / 'usr-include'}",
                    f"{lib / 'libnvshmem_host.so'} -> libnvshmem_host.so.3"]
    assert os.readlink(lib / "libnvshmem_host.so") == "libnvshmem_host.so.3"
    assert (tmp_path / "rdma" / "include").resolve() == (tmp_path / "usr-include").resolve()
    assert os.readlink(kept) == str(tmp_path / "elsewhere")
    assert build.rl_build_links(entry, site) == [] and build.rl_build_links({"name": "x"}, site) == []
    with pytest.raises(build.BuildError, match="would point at libnvshmem_host.so.9, which does not exist"):
        build.rl_build_links({"name": "deep-ep", "links": {"{site}/nvidia/libx.so": "libnvshmem_host.so.9"}}, site)
    assert not (site / "nvidia" / "libx.so").is_symlink()


def test_rl_ext_makes_the_links_before_the_build(tmp_path, monkeypatch):
    locks = tmp_path / "locks"
    locks.mkdir()
    site = tmp_path / "site"
    (site / "nvidia" / "cudnn" / "include").mkdir(parents=True)
    (site / "nvidia" / "cudnn" / "include" / "cudnn.h").write_text("/* cudnn */\n")
    (site / "nvidia" / "target.so.3").write_bytes(b"ELF")
    entry = {"name": "deep-ep", "version": "1.2.1", "source": {"kind": "git", "repo": "deepseek-ai/DeepEP",
                                                                "commit": "e" * 40},
             "env": {"RDMA_CORE_HOME": "/opt/rdma-core"}, "links": {"{site}/nvidia/target.so": "target.so.3"}}
    fa3 = {"name": "flash-attn-3", "version": "3.0.0b1", "env": {},
           "source": {"kind": "git", "repo": "Dao-AILab/flash-attention", "commit": "f" * 40, "subdirectory": "hopper"},
           "copies": {"{site}/flash_attn_3/flash_attn_interface.py": "{site}/flash_attn_interface.py"}}
    # the include overlay, from a stand in for torch's header that has the patch's context
    overlay_cfg = json.loads(json.dumps(PINS["rl_ext_include_overlay"]))
    header = site / "torch" / "include" / "ATen" / "core" / "List_inl.h"
    header.parent.mkdir(parents=True)
    header.write_text(_hunk_preimage((RL / overlay_cfg["patches"][0]["file"]).read_text()))
    overlay_cfg["files"]["ATen/core/List_inl.h"]["sha256"] = build.sha256_file(header)
    monkeypatch.setattr(build, "load_rl_pins", lambda: {"rl_ext_include_overlay": overlay_cfg})
    (locks / "rl-builds.json").write_text(json.dumps({"format": 1, "status": "complete", "builds": [entry, fa3]}))
    seen = []
    monkeypatch.setattr(build, "locks_dir", lambda: locks)
    monkeypatch.setattr(build, "SCRATCH", tmp_path / "scratch")
    monkeypatch.setattr(build, "IMAGE_RECORD", tmp_path / "record")
    (tmp_path / "record").mkdir()
    monkeypatch.setattr(build, "site_packages", lambda python: site)
    monkeypatch.setattr(build, "fetch_rl_build_source", lambda e, work: tmp_path / e["name"])

    overlay = tmp_path / "scratch" / "rl-include-overlay"

    def call(argv, **kw):
        if argv[0] == "git":  # the overlay's patch
            subprocess.run([str(a) for a in argv], cwd=kw.get("cwd"), check=True)
            return
        seen.append(((site / "nvidia" / "target.so").is_symlink(), kw["env"].get("RDMA_CORE_HOME"), kw["env"]["CPATH"],
                     kw["env"].get("NVCC_PREPEND_FLAGS"),
                     "ListImpl::list_type::difference_type" in (overlay / "ATen/core/List_inl.h").read_text()))
        if argv[-1] == tmp_path / "flash-attn-3":  # FlashAttention 3 installs its interface at the top level only
            (site / "flash_attn_3").mkdir()
            (site / "flash_attn_interface.py").write_text("def flash_attn_func(): pass\n")

    monkeypatch.setattr(build, "call", call)
    monkeypatch.setattr(build, "venv_distributions", lambda python: {"deep-ep": "1.2.1", "flash-attn-3": "3.0.0b1"})
    monkeypatch.setattr(build, "require_elf_clean", lambda site, step: None)
    assert build.step_rl_ext(None) == 0
    cudnn = str(site / "nvidia" / "cudnn" / "include")  # every build sees the venv's cudnn.h, as the v2 builds did
    # the overlay is made before the first build, and every build's nvcc reads it first
    assert seen == [(True, "/opt/rdma-core", cudnn, f"-I{overlay}", True), (True, None, cudnn, f"-I{overlay}", True)]
    assert "decltype(impl_->list)::difference_type" in header.read_text()  # the installed header is unchanged
    record = json.loads((tmp_path / "record" / "rl.json").read_text())
    assert [f["file"] for f in record["include_overlay"]["files"]] == ["ATen/core/List_inl.h"]
    assert record["include_overlay"]["patches"] == overlay_cfg["patches"]
    assert record["builds"][0]["links"] == [f"{site / 'nvidia' / 'target.so'} -> target.so.3"]
    copied = site / "flash_attn_3" / "flash_attn_interface.py"
    assert copied.read_text() == "def flash_attn_func(): pass\n" and not copied.is_symlink()
    assert record["builds"][1]["copies"] == [
        f"{copied} from {site / 'flash_attn_interface.py'} sha256 {build.sha256_file(copied)}"]
    assert "copies" not in record["builds"][0]


def test_rl_build_copies_are_made_after_the_build_where_absent(tmp_path):
    """rl-ext copies a file the build installed (FlashAttention 3's interface into its package, as the Miles image
    does): a present path stays, and a source the build did not install stops the build."""
    site = tmp_path / "site"
    (site / "pkg").mkdir(parents=True)
    (site / "iface.py").write_text("x = 1\n")
    entry = {"name": "flash-attn-3", "copies": {"{site}/pkg/iface.py": "{site}/iface.py"}}
    made = build.rl_build_copies(entry, site)
    assert made == [f"{site / 'pkg' / 'iface.py'} from {site / 'iface.py'} sha256 {sha256(site / 'iface.py')}"]
    (site / "pkg" / "iface.py").write_text("kept\n")
    assert build.rl_build_copies(entry, site) == [] and (site / "pkg" / "iface.py").read_text() == "kept\n"
    assert build.rl_build_copies({"name": "x"}, site) == []
    with pytest.raises(build.BuildError, match="which the build did not install"):
        build.rl_build_copies({"name": "flash-attn-3", "copies": {"{site}/pkg/other.py": "{site}/missing.py"}}, site)
    assert not (site / "pkg" / "other.py").exists()


# == ELF checks ==============================================================


def _fake_libs(tmp_path):
    libs = tmp_path / "lib"
    libs.mkdir()
    (libs / "libstdc++.so.6").write_bytes(_elf(defined=["GLIBCXX_3.4", "GLIBCXX_3.4.30", "CXXABI_1.3.13"]))
    (libs / "libc.so.6").write_bytes(_elf(defined=["GLIBC_2.2.5", "GLIBC_2.34", "GLIBC_2.35"]))
    return libs


def test_rl_elf_problems(tmp_path, monkeypatch):
    libs = _fake_libs(tmp_path)
    site = tmp_path / "site"
    (site / "good").mkdir(parents=True)
    (site / "bad").mkdir()
    (site / "good" / "_ok.cpython-312-x86_64-linux-gnu.so").write_bytes(
        _elf({"libc.so.6": ["GLIBC_2.34"], "libstdc++.so.6": ["GLIBCXX_3.4.30"]}))
    (site / "bad" / "_new.so").write_bytes(_elf({"libstdc++.so.6": ["GLIBCXX_3.4.32"]}))
    (site / "bad" / "libx.so.1").write_bytes(_elf({"libc.so.6": ["GLIBC_2.38"]}))
    (site / "bad" / "notes.so.txt").write_bytes(b"not a library")
    (site / "bad" / "script.so").write_bytes(b"#!/bin/sh\n")  # not ELF: skipped
    got = build.rl_elf_problems(site, (str(libs),))
    assert sorted(got) == ["bad/_new.so", "bad/libx.so.1"]
    assert "GLIBCXX_3.4.32 not defined" in got["bad/_new.so"][0]
    real = build.rl_elf_problems
    monkeypatch.setattr(build, "rl_elf_problems", lambda where: real(where, (str(libs),)))
    with pytest.raises(build.BuildError, match="rl: 2 compiled modules need more than this image's glibc"):
        build.require_elf_clean(site, "rl")
    shutil.rmtree(site / "bad")
    build.require_elf_clean(site, "rl")


def test_elf_needs_and_fit(tmp_path):
    a = tmp_path / "a.so"
    a.write_bytes(_elf({"libc.so.6": ["GLIBC_2.17", "GLIBC_2.28"], "libstdc++.so.6": ["GLIBCXX_3.4.29", "CXXABI_1.3.9"],
                        "libgcc_s.so.1": ["GCC_3.0"]}))
    b = tmp_path / "b.so"
    b.write_bytes(_elf({"libstdc++.so.6": ["GLIBCXX_3.4.32"]}))
    assert build.elf_needs_max([a]) == {"GLIBC": "2.28", "GLIBCXX": "3.4.29", "CXXABI": "1.3.9"}
    assert build.elf_needs_max([a, b])["GLIBCXX"] == "3.4.32"
    assert build.elf_fits(build.elf_needs_max([a]), PINS["expect"])
    assert not build.elf_fits(build.elf_needs_max([a, b]), PINS["expect"])
    assert build.version_tuple("3.4.30") < build.version_tuple("3.4.32")


def test_rl_facts_reads_this_interpreter(tmp_path, monkeypatch):
    """rl-facts on this interpreter, plus a fake distribution in a fake pip site: its RECORD digest,
    a file changed after the install, a file no RECORD names."""
    site = tmp_path / "site"
    (site / "foo").mkdir(parents=True)
    (site / "foo" / "__init__.py").write_text("x = 1\n")
    (site / "foo" / "data.txt").write_text("data\n")
    info = site / "foo-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: foo\nVersion: 1.0\n")
    (info / "WHEEL").write_text("Wheel-Version: 1.0\nTag: py3-none-any\n")
    rows = [(f"foo/{n}", build.file_record_hash(site / "foo" / n)) for n in ("__init__.py", "data.txt")]
    (info / "RECORD").write_text("".join(f"{p},{h},1\n" for p, h in rows) + "foo-1.0.dist-info/RECORD,,\n")
    (site / "foo" / "data.txt").write_text("patched\n")  # changed after the install
    (site / "stray.txt").write_text("no RECORD names me\n")
    monkeypatch.syspath_prepend(str(site))

    fake_site = site

    class Args:
        out = tmp_path / "facts.json"
        ext_survey = False
        site = fake_site

    assert build.rl_facts(Args) == 0
    facts = json.loads(Args.out.read_text())
    assert facts["format"] == build.FACTS_FORMAT == 2 and facts["python"].startswith("3.")
    assert facts["site"] == str(site) and facts["ext_survey"] is None
    assert facts["untracked"] == {"count": 1, "shown": ["stray.txt"]}
    names = {build.normalize(r["name"]) for r in facts["distributions"]}
    assert "pytest" in names
    row = next(r for r in facts["distributions"] if build.normalize(r["name"]) == "pytest")
    assert set(row) >= {"version", "site", "installer", "wheel_tags", "direct_url", "elf_files", "elf_needs",
                        "record_sha256", "record_files", "drift"}
    assert row["record_files"] > 0 and row["drift"] is None  # another site: no file check
    foo = next(r for r in facts["distributions"] if r["name"] == "foo")
    assert foo["drift"] == {"changed": ["foo/data.txt"], "missing": []}
    assert foo["record_sha256"] == build.record_digest(rows)[0] and foo["record_files"] == 2
    assert foo["wheel_tags"] == ["py3-none-any"]
    assert build.FACTS_SITE == PINS["reference_image"]["facts_site"]


def test_record_digest_equals_for_a_wheel_and_its_install():
    wheel = [("pkg/__init__.py", "sha256=a"), ("pkg/_c.so", "sha256=b"), ("pkg-1.data/purelib/extra.py", "sha256=c"),
             ("pkg-1.data/scripts/tool", "sha256=d"), ("pkg-1.dist-info/METADATA", "sha256=e"),
             ("pkg-1.dist-info/RECORD", "")]
    installed = [("pkg/__init__.py", "sha256=a"), ("pkg/_c.so", "sha256=b"), ("extra.py", "sha256=c"),
                 ("../../../bin/tool", "sha256=x"), ("pkg-1.dist-info/METADATA", "sha256=e"),
                 ("pkg-1.dist-info/INSTALLER", "sha256=f"), ("pkg/__pycache__/__init__.cpython-312.pyc", ""),
                 ("pkg-1.dist-info/RECORD", "")]
    assert build.record_digest(wheel) == build.record_digest(installed)
    assert build.record_digest(wheel)[1] == 3
    assert build.record_digest(wheel)[0] != build.record_digest(wheel[:1] + [("pkg/_c.so", "sha256=B")])[0]
    assert build.record_rows('a/b.py,sha256=x,3\n"c,d.py",sha256=y,4\nr,,\n') == [
        ("a/b.py", "sha256=x"), ("c,d.py", "sha256=y"), ("r", "")]


def test_ext_top_module():
    assert build.ext_top_module(Path("torch/lib/libc10.so")) == "torch"
    assert build.ext_top_module(Path("flash_attn_2_cuda.cpython-312-x86_64-linux-gnu.so")) == "flash_attn_2_cuda"
    assert build.ext_top_module(Path("deep_ep_cpp.abi3.so")) == "deep_ep_cpp"
    assert build.ext_top_module(Path("amp_C.so")) == "amp_C"
    assert build.ext_top_module(Path("numpy.libs/libgfortran.so.5")) is None
    assert build.ext_top_module(Path("libfoo.so.1")) is None


def test_ext_survey_survives_failures_crashes_and_hangs(tmp_path):
    site = tmp_path / "site"
    # "noisy" prints while it imports, at the Python level and on file descriptor 1 (a module of the
    # Miles site printed an empty line, which stopped a survey with a JSON error)
    noisy = "import os\nprint()\nprint('{\"ok\": 1}')\nos.write(1, b'\\n{not json\\n')\n"
    for name, init in (("bad", "raise ImportError('no symbol')\n"), ("crash", "import os\nos._exit(3)\n"),
                       ("hang", "import time\ntime.sleep(60)\n"), ("noisy", noisy), ("okmod", "")):
        (site / name).mkdir(parents=True)
        (site / name / "__init__.py").write_text(init)
        (site / name / "_c.cpython-312-x86_64-linux-gnu.so").write_bytes(b"\x7fELF" + b"\0" * 60)
    (site / "notes.so.txt").write_text("not a library")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "libcuda.so").write_bytes(b"\x7fELF")
    survey = build.ext_survey(sys.executable, site, tmp_path / "work", timeout=3, stub_dirs=(str(stubs),))
    assert survey["libraries"] == 5 and survey["modules"] == 5 and survey["cuda_stubs"]
    assert os.readlink(tmp_path / "work" / "cuda-stubs" / "libcuda.so.1") == str(stubs / "libcuda.so")
    failures = survey["failures"]
    # a truncated ELF loads nowhere: every one fails, keyed by its site relative path
    assert sorted(failures["dlopen"]) == [f"{n}/_c.cpython-312-x86_64-linux-gnu.so" for n in
                                          ("bad", "crash", "hang", "noisy", "okmod")]
    assert sorted(failures["import"]) == ["bad", "crash", "hang"]
    assert failures["import"]["bad"].startswith("ImportError: no symbol")
    assert failures["import"]["crash"].startswith("crashed or hung: the worker ended with status 3")
    assert failures["import"]["hang"] == "crashed or hung: no result within 3 s"
    assert survey["restarts"] == 2


def test_ext_survey_worker_after_a_crash_starts_bare(tmp_path):
    """A worker that replaces a crashed one imports nothing first, as in the survey that recorded the Miles
    image's reference failures, so the items after a crash load as they did there (a replacement that imported
    torch first made sgl_kernel's sm90 library abort and then lost the libraries its predecessor had loaded:
    two new failures for check 12 in reviewer probe job 418182)."""
    site = tmp_path / "site"
    inits = {"torch": "import builtins\nbuiltins.D153_TORCH = True\n",
             "acrash": "import os\nos._exit(9)\n",
             "zbare": "import builtins\nassert not getattr(builtins, 'D153_TORCH', False), 'torch imported first'\n"}
    for name, init in inits.items():
        (site / name).mkdir(parents=True)
        (site / name / "__init__.py").write_text(init)
        (site / name / "_c.cpython-312-x86_64-linux-gnu.so").write_bytes(b"\x7fELF" + b"\0" * 60)
    survey = build.ext_survey(sys.executable, site, tmp_path / "work", timeout=10, stub_dirs=())
    # torch is the first item of the first worker; the replacement after the crash runs zbare bare
    assert survey["restarts"] == 1 and sorted(survey["failures"]["import"]) == ["acrash"]
    assert "D153_TORCH" not in build.EXT_SURVEY_WORKER and "argv[3]" not in build.EXT_SURVEY_WORKER


def test_rl_ext_check_counts_only_failures_the_miles_image_lacks(tmp_path, monkeypatch, capsys):
    survey = {"libraries": 3, "modules": 2, "cuda_stubs": True,
              "failures": {"dlopen": {"a/x.so": "OSError: libibverbs.so.1"}, "import": {"m": "ImportError: gpu"}}}
    monkeypatch.setattr(build, "ext_survey", lambda python, site, work: survey)

    class Args:
        python = sys.executable
        site_dir = str(tmp_path)

    monkeypatch.setattr(build, "load_rl_builds", lambda: {"reference_ext_failures": {"dlopen": {}, "import": {"m": "x"}}})
    assert build.host_rl_ext_check(Args) == 1
    out = capsys.readouterr().out
    assert "dlopen a/x.so: OSError: libibverbs.so.1" in out and "1 new failures, 1 that the Miles image shares" in out
    monkeypatch.setattr(build, "load_rl_builds", lambda: {"reference_ext_failures": {"dlopen": {"a/x.so": "y"},
                                                                                     "import": {"m": "x"}}})
    assert build.host_rl_ext_check(Args) == 0
    # a failure of this base that rl-pins.json names with its reason counts too, and only that one
    monkeypatch.setattr(build, "load_rl_builds", lambda: {"reference_ext_failures": {"dlopen": {}, "import": {"m": "x"}}})
    monkeypatch.setattr(build, "load_rl_pins", lambda: {"ext_failures_on_this_base": {"dlopen": {"a/x.so": "why"}}})
    capsys.readouterr()
    assert build.host_rl_ext_check(Args) == 0
    assert "0 new failures, 1 that the Miles image shares, 1 accepted on this base" in capsys.readouterr().out
    monkeypatch.setattr(build, "load_rl_pins", lambda: {"ext_failures_on_this_base": {"dlopen": {"a/y.so": "why"}}})
    assert build.host_rl_ext_check(Args) == 1


def test_ext_failures_accepted_on_this_base_are_the_audits_findings():
    """The failures self test check 12 accepts on this base beyond the Miles image's own: exactly the
    optional NVSHMEM plugins and torchcodec's FFmpeg 6 variant (the audit's survey of the Miles site on
    this base's libraries, job 417996), each with its reason, none of them a module the rl venv rebuilds
    or the Miles image already fails on."""
    accepted = PINS["ext_failures_on_this_base"]
    assert sorted(accepted["dlopen"]) == sorted(
        [f"nvidia/nvshmem/lib/nvshmem_{n}.so.3" for n in ("bootstrap_mpi", "bootstrap_shmem", "transport_libfabric",
                                                          "transport_ucx")]
        + [f"torchcodec/libtorchcodec_{n}6.so" for n in ("core", "custom_ops", "pybind_ops")])
    assert sorted(accepted["import"]) == ["torchcodec"]
    reference = build.load_rl_builds(ENV / "locks" / "rl-builds.json")["reference_ext_failures"]
    for kind in ("dlopen", "import"):
        assert not set(accepted[kind]) & set(reference[kind]), kind
        assert all(len(why) > 80 for why in accepted[kind].values()), kind
    rebuilt = {build.normalize(b["name"]).replace("-", "_") for b in
               build.load_rl_builds(ENV / "locks" / "rl-builds.json")["builds"]}
    assert not {t.split("/")[0].split(".")[0] for t in [*accepted["dlopen"], *accepted["import"]]} & rebuilt


class _Response(io.BytesIO):
    def __init__(self, data, status, headers, url):
        super().__init__(data)
        self.status, self.headers, self._url = status, headers, url

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _range_server(blob: bytes, *, ranges=True, seen=None, long_suffix_416=False, suffix_501=False, offsets=True):
    def final(url):  # the URL after redirects: asking for it again lands there too
        return url if url.endswith("?final") else url + "?final"

    def opener(request, timeout):
        import urllib.error

        value = request.headers.get("Range")
        if seen is not None:
            seen.append(value)
        if not ranges or value is None:
            return _Response(blob, 200, {}, final(request.full_url))
        a, b = value.split("=", 1)[1].split("-")
        if long_suffix_416 and a == "" and int(b) > len(blob):  # PyPI's file host, MEASURED 2026-11-04
            raise urllib.error.HTTPError(request.full_url, 416, "Range Not Satisfiable", {}, None)
        if suffix_501 and a == "":  # GitHub's release asset host, MEASURED 2026-11-04
            raise urllib.error.HTTPError(request.full_url, 501, "Not Implemented", {}, None)
        if not offsets:
            raise urllib.error.HTTPError(request.full_url, 501, "Not Implemented", {}, None)
        start, end = (len(blob) - int(b), len(blob) - 1) if a == "" else (int(a), int(b))
        start = max(start, 0)
        return _Response(blob[start:end + 1], 206, {"Content-Range": f"bytes {start}-{end}/{len(blob)}"},
                         final(request.full_url))
    return opener


def _wheel_bytes(name="pkg", version="1.0", payload=None, *, big=0):
    import zipfile

    payload = payload or {f"{name}/__init__.py": b"x = 1\n", f"{name}-{version}.data/purelib/extra.py": b"y = 2\n"}
    if big:
        payload[f"{name}/blob.bin"] = os.urandom(big)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        rows = []
        for member, data in payload.items():
            z.writestr(member, data)
            rows.append(f"{member},{build._record_hash(data)},{len(data)}")
        rows.append(f"{name}-{version}.dist-info/RECORD,,")
        z.writestr(f"{name}-{version}.dist-info/RECORD", "\n".join(rows) + "\n")
    return buf.getvalue()


def test_remote_wheel_record_reads_ranges_or_the_whole_file():
    blob = _wheel_bytes(big=300_000)
    seen = []
    rows = build.remote_wheel_record("https://h/pkg-1.0-py3-none-any.whl", opener=_range_server(blob, seen=seen))
    assert ("pkg/__init__.py", build._record_hash(b"x = 1\n")) in rows
    assert seen[0] == "bytes=-65536" and len(seen) < 6  # the tail holds RECORD and the central directory
    assert sum(1 for v in seen if v and not v.startswith("bytes=-")) <= 4
    installed = [("pkg/__init__.py", build._record_hash(b"x = 1\n")), ("extra.py", build._record_hash(b"y = 2\n")),
                 ("pkg/blob.bin", next(h for p, h in rows if p == "pkg/blob.bin"))]
    assert build.record_digest(rows) == build.record_digest(installed)
    assert build.remote_wheel_record("https://h/x.whl", opener=_range_server(blob, ranges=False)) == rows
    raw = build.HttpRangeFile("https://h/x.whl", opener=_range_server(blob))
    assert raw.url == "https://h/x.whl?final" and raw.size == len(blob)
    raw.seek(10)
    assert raw.read(5) == blob[10:15] and raw.tell() == 15
    assert build.remote_sha256("https://h/x.whl", opener=_range_server(blob)) == hashlib.sha256(blob).hexdigest()


def test_remote_wheel_record_asks_by_offsets_when_a_host_refuses_the_suffix():
    """PyPI's file host answers 416 to a suffix longer than a small wheel, GitHub's release asset host 501 to any
    suffix: one byte gives the size, then the tail comes by offsets; a host refusing both is read whole."""
    small = _wheel_bytes()
    assert len(small) < 65536
    seen = []
    rows = build.remote_wheel_record("https://h/pkg-1.0-py3-none-any.whl",
                                     opener=_range_server(small, seen=seen, long_suffix_416=True))
    assert ("pkg/__init__.py", build._record_hash(b"x = 1\n")) in rows
    assert seen == ["bytes=-65536", "bytes=0-0", f"bytes=0-{len(small) - 1}"]
    big = _wheel_bytes(big=300_000)
    seen = []
    rows = build.remote_wheel_record("https://h/pkg-1.0-py3-none-any.whl",
                                     opener=_range_server(big, seen=seen, suffix_501=True))
    assert ("pkg/__init__.py", build._record_hash(b"x = 1\n")) in rows
    assert seen[:3] == ["bytes=-65536", "bytes=0-0", f"bytes={len(big) - 65536}-{len(big) - 1}"]
    assert not any(v and v.startswith("bytes=-") for v in seen[1:]) and None not in seen
    raw = build.HttpRangeFile("https://h/x.whl", opener=_range_server(big, suffix_501=True))
    assert raw.url == "https://h/x.whl?final" and raw.size == len(big)
    seen = []
    with pytest.raises(build.RangeUnsupported, match="status 501 to the tail range request and 501"):
        build.HttpRangeFile("https://h/x.whl", opener=_range_server(small, seen=seen, suffix_501=True, offsets=False))
    assert build.remote_wheel_record("https://h/x.whl", opener=_range_server(small, seen=seen, suffix_501=True,
                                                                            offsets=False)) == \
        build.remote_wheel_record("https://h/x.whl", opener=_range_server(small))
    assert seen[-1] is None  # read whole


def test_archive_hash_and_requirement_specs():
    assert build.archive_sha256({"archive_info": {"hashes": {"sha256": "ab"}, "hash": "sha256=cd"}}) == "ab"
    assert build.archive_sha256({"archive_info": {"hash": "sha256=cd"}}) == "cd"
    assert build.archive_sha256({"archive_info": {"hash": "md5=cd"}}) is None
    assert build.archive_sha256({"archive_info": {}}) is None
    assert build.parse_requirement("setuptools >= 49.4.0") == ("setuptools", [(">=", "49.4.0")])
    assert build.parse_requirement("Setuptools_SCM>=8.0,<10") == ("setuptools-scm", [(">=", "8.0"), ("<", "10")])
    assert build.parse_requirement("torch") == ("torch", [])
    for version, spec, ok in (("79.0.1", "<80.0.0", True), ("80.9.0", "<80.0.0", False), ("24.2", ">=24.2", True),
                              ("2.11.0+cu130", ">=2.11", True), ("1.10", ">=1.9", True), ("8.0", "~=8.0", True),
                              ("9.1", "~=8.0", False), ("3.4.1", "==3.4.*", True), ("3.5", "==3.4.*", False)):
        assert build.version_satisfies(version, build.parse_requirement("x" + spec)[1]) is ok, (version, spec)
    for name, reqs in PINS["lock"]["build_requirements"].items():
        if isinstance(reqs, list):
            assert name in set(PINS["sources"]) | {"rl-ext"}, name
            for req in reqs:
                build.parse_requirement(req)
    assert set(PINS["sources"]) <= set(PINS["lock"]["build_requirements"])


def _kit_facts(**changes):
    facts = {"format": 2, "site": PINS["reference_image"]["facts_site"], "python": "3.12.3",
             "os_release": {"ID": "ubuntu", "VERSION_ID": "24.04"},
             "kit_manifest": {"ok": True, "problems": [], "base_image": PINS["reference_image"]["ref"]},
             "ext_survey": {"failures": {"dlopen": {"x/libplugin.so": "OSError: libmlx5.so.1"}, "import": {}}},
             "untracked": {"count": 1, "shown": ["flash_attn_3/flash_attn_interface.py"]},
             "distributions": [{"name": "tomli_w", "version": "1.2.0", "site": PINS["reference_image"]["facts_site"]}]}
    facts.update(changes)
    return facts


def test_rl_facts_problems():
    assert build.rl_facts_problems(_kit_facts(), PINS) == []
    bad = {
        "facts format 1": _kit_facts(format=1),
        "no kit manifest": _kit_facts(kit_manifest=None),
        "the kit manifest is not ok": _kit_facts(kit_manifest={"ok": False, "problems": ["miles at x"],
                                                               "base_image": PINS["reference_image"]["ref"]}),
        "the kit was built on": _kit_facts(kit_manifest={"ok": True, "base_image": "docker.io/other@sha256:1"}),
        "python 3.10.12": _kit_facts(python="3.10.12"),
        "os ubuntu 22.04": _kit_facts(os_release={"ID": "ubuntu", "VERSION_ID": "22.04"}),
        "tomli-w is not in the facts' site": _kit_facts(distributions=[]),
        "no ext survey": _kit_facts(ext_survey=None),
        "describe the site": _kit_facts(site="/usr/lib/python3/dist-packages"),
    }
    for needle, facts in bad.items():
        problems = build.rl_facts_problems(facts, PINS)
        assert any(needle in p for p in problems), (needle, problems)


def test_host_lock_rl_refuses_facts_of_another_image(tmp_path):
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps(_kit_facts(kit_manifest=None)))

    class Args:
        out = str(tmp_path)

    Args.facts = str(facts)
    with pytest.raises(build.BuildError, match="not facts of the pinned Miles image under the operator kit"):
        build.host_lock_rl(Args)
    assert not (tmp_path / "rl.txt").exists()


def _pypi(files_by_name):
    def lookup(name, version):
        return [dict(f, upload_time=f.get("upload_time", "2026-07-01T00:00:00Z"))
                for f in files_by_name.get((name, version), [])]
    return lookup


def _file(name, version, kind, sha="a"):
    filename = f"{name.replace('-', '_')}-{version}-{kind}" if kind.endswith(".whl") else f"{name}-{version}.tar.gz"
    return {"filename": filename, "url": f"https://files.pythonhosted.org/packages/x/{filename}", "sha256": sha * 64}


def _rec(name, salt=""):
    return [(f"{name}/__init__.py", f"sha256={name}{salt}"), (f"{name}-1.dist-info/RECORD", "")]


def test_rl_lock_plan_from_facts(tmp_path):
    site = PINS["reference_image"]["facts_site"]

    def row(name, version, tags, *, direct=None, needs=None, record=True, salt="", drift=None, **extra):
        out = {"name": name, "version": version, "site": site, "wheel_tags": tags, "direct_url": direct,
               "elf_needs": needs or {}, "record_sha256": build.record_digest(_rec(build.normalize(name), salt))[0]
               if record else None, "record_files": 1, "drift": drift}
        out.update(extra)
        return out

    m17, m28 = "cp312-cp312-manylinux_2_17_x86_64", "cp312-cp312-manylinux_2_28_x86_64"
    rows = [
        row("numpy", "2.2.6", [m17], needs={"GLIBC": "2.17"}),
        row("torch", "2.11.0+cu130", [m28], needs={"GLIBC": "2.28", "GLIBCXX": "3.4.19"}),
        row("Mamba_SSM", "2.3.1", ["cp312-cp312-linux_x86_64"], needs={"GLIBCXX": "3.4.32"}),
        row("flash-attn", "2.8.3", ["cp312-cp312-linux_x86_64"], needs={"GLIBC": "2.38"},
            direct={"url": "file:///tmp/wheels/flash_attn-2.8.3-cp312-cp312-linux_x86_64.whl", "archive_info": {}}),
        row("apex", "0.1", ["cp312-cp312-linux_x86_64"], needs={"GLIBC": "2.34"},
            direct={"url": "file:///tmp/wheels/apex-0.1-cp312-cp312-linux_x86_64.whl",
                    "archive_info": {"hashes": {"sha256": "5" * 64}}}),
        row("torch-memory-saver", "0.0.9", ["cp312-cp312-linux_x86_64"],
            direct={"url": "https://github.com/fzyzcjy/torch_memory_saver.git",
                    "vcs_info": {"vcs": "git", "commit_id": "d64a639" + "0" * 33}}),
        row("flash-attn-3", "3.0.0", ["cp310-abi3-linux_x86_64"],
            direct={"url": "https://github.com/Dao-AILab/flash-attention", "subdirectory": "hopper",
                    "vcs_info": {"vcs": "git", "commit_id": "f" * 40}}),
        row("flashqla", "0.1", [], direct={"url": "https://github.com/QwenLM/FlashQLA.git", "vcs_info": {"vcs": "git"}}),
        row("deep-ep", "1.2.1", ["cp312-cp312-linux_x86_64"], direct={"url": "file:///sgl-workspace/DeepEP",
                                                                       "dir_info": {}}),
        row("miles", "0.1.0", [], direct={"url": "file:///root/miles", "dir_info": {"editable": True}}),
        {"name": "python-apt", "version": "2.7.7", "site": "/usr/lib/python3/dist-packages", "wheel_tags": []},
        row("lies", "1.0", [m28], needs={"GLIBCXX": "3.4.32"}),
        row("late", "9.9", ["py3-none-any"]),
        row("sgl-kernel", "0.4.4", ["cp310-abi3-manylinux2014_x86_64"]),
        row("sglang-router", "0.3.2", ["cp38-abi3-manylinux_2_28_x86_64"], salt="-fork"),
        row("tilelang", "0.1.8", ["cp38-abi3-manylinux_2_28_x86_64"]),
        row("transformer-engine", "2.12.0", ["py3-none-any"], drift={"changed": ["transformer_engine/x.py"],
                                                                     "missing": []}),
        row("fake-int4-quant-cuda", "0.0.0", ["cp312-cp312-linux_x86_64"]),
        row("packaging", "24.2", ["py3-none-any"]),
        row("setuptools", "80.9.0", ["py3-none-any"]),
    ]

    def wheel(name, version, kind, sha="a"):
        return _file(name, version, kind + ".whl", sha)

    files = {
        ("numpy", "2.2.6"): [wheel("numpy", "2.2.6", m17), wheel("numpy", "2.2.6", "cp312-cp312-musllinux_1_2_x86_64", "b"),
                             _file("numpy", "2.2.6", "sdist", "c")],
        ("mamba-ssm", "2.3.1"): [_file("mamba-ssm", "2.3.1", "sdist", "d")],
        ("lies", "1.0"): [wheel("lies", "1.0", m28, "f"), _file("lies", "1.0", "sdist", "9")],
        ("late", "9.9"): [dict(wheel("late", "9.9", "py3-none-any"), upload_time="2026-10-01T00:00:00Z")],
        ("sglang-router", "0.3.2"): [wheel("sglang-router", "0.3.2", "cp38-abi3-manylinux_2_28_x86_64", "6")],
        ("tilelang", "0.1.8"): [wheel("tilelang", "0.1.8", "cp38-abi3-manylinux_2_27_x86_64", "8")],
        ("transformer-engine", "2.12.0"): [wheel("transformer-engine", "2.12.0", "py3-none-any", "3")],
        ("packaging", "24.2"): [wheel("packaging", "24.2", "py3-none-any", "4")],
        ("setuptools", "80.9.0"): [wheel("setuptools", "80.9.0", "py3-none-any", "2")],
    }
    pypi = _pypi(files)

    def simple(index, name):
        assert index == PINS["torch_index"] and name == "torch"
        return [_file("torch", "2.11.0+cu130", m28 + ".whl", "1"), _file("torch", "2.10.0+cu130", m28 + ".whl", "2")]

    release = "https://github.com/o/miles-wheels/releases/download/t/"
    records = {wheel("numpy", "2.2.6", m17)["url"]: _rec("numpy"),
               _file("torch", "2.11.0+cu130", m28 + ".whl", "1")["url"]: _rec("torch"),
               wheel("lies", "1.0", m28, "f")["url"]: _rec("lies"),
               wheel("sglang-router", "0.3.2", "cp38-abi3-manylinux_2_28_x86_64", "6")["url"]: _rec("sglang-router"),
               wheel("transformer-engine", "2.12.0", "py3-none-any", "3")["url"]: _rec("transformer-engine"),
               wheel("packaging", "24.2", "py3-none-any", "4")["url"]: _rec("packaging"),
               wheel("setuptools", "80.9.0", "py3-none-any", "2")["url"]: _rec("setuptools"),
               release + "apex-0.1-cp312-cp312-linux_x86_64.whl": _rec("apex"),
               "https://github.com/sgl-project/whl/releases/download/v0.4.4/sgl_kernel-0.4.4+cu130-cp310-abi3-manylinux2014_x86_64.whl":
                   _rec("sgl-kernel")}
    fetched = []

    def wheel_record(url):
        if url not in records:
            raise OSError(f"404 {url}")
        return records[url]

    def fetch_sha256(url):
        fetched.append(url)
        return "5" * 64

    pins = json.loads(json.dumps(PINS))
    for recipe in pins["build_recipes"].values():  # this test's own sources, not the lock's decisions
        recipe.pop("source", None)
        recipe.pop("copies", None)
    pins["lock"]["accepted_modifications"] = {}
    pins["wheel_overrides"] = {"sgl-kernel": {
        "version": "0.4.4", "sha256": "7" * 64,
        "url": "https://github.com/sgl-project/whl/releases/download/v0.4.4/sgl_kernel-0.4.4+cu130-cp310-abi3-manylinux2014_x86_64.whl"}}
    pins["build_recipes"]["deep-ep"]["source"] = {"kind": "git", "repo": "deepseek-ai/DeepEP", "commit": "e" * 40}
    pins["lock"]["left_out"] = {"fake-int4-quant-cuda": "int4 QAT only; Lightning trains in BF16"}
    pins["lock"]["local_wheel_sources"] = {"file:///tmp/wheels/apex-": release + "apex-"}
    pins["lock"]["build_requirements"] = {"miles": ["packaging>=20", "wheel"], "megatron-lm": ["setuptools<80.0.0"],
                                          "rl-ext": ["ninja"], "why": "test"}
    pins["lock"]["extra_wheels"] = {"wheel": {"version": "0.45.1", "url": "https://files.pythonhosted.org/x/wheel-0.45.1-py3-none-any.whl",
                                              "sha256": "e" * 64},
                                    "ninja": {"version": "1.13.0", "url": "https://files.pythonhosted.org/x/ninja-1.13.0-py3-none-manylinux_2_12_x86_64.whl",
                                              "sha256": "d" * 64}}
    plan = build.rl_lock_plan({"distributions": rows}, pins, pypi=pypi, simple=simple, wheel_record=wheel_record,
                              fetch_sha256=fetch_sha256)
    lines = {line.split(" @ ")[0]: line for line in plan["lines"]}
    assert sorted(lines) == ["apex", "ninja", "numpy", "packaging", "setuptools", "sgl-kernel", "torch", "wheel"]
    assert lines["numpy"].endswith("--hash=sha256:" + "a" * 64)  # the image's own manylinux file, not musl or the sdist
    assert "torch-2.11.0+cu130" in lines["torch"] and lines["torch"].endswith("1" * 64)
    assert lines["sgl-kernel"].endswith("7" * 64)
    # a local file of the image, mapped to a release asset whose RECORD and sha256 are the image's
    assert lines["apex"] == f"apex @ {release}apex-0.1-cp312-cp312-linux_x86_64.whl --hash=sha256:{'5' * 64}"
    assert fetched == [release + "apex-0.1-cp312-cp312-linux_x86_64.whl"]
    builds = {b["name"]: b for b in plan["builds"]}
    assert sorted(builds) == ["deep-ep", "flash-attn-3", "lies", "mamba-ssm", "torch-memory-saver"]
    assert builds["mamba-ssm"]["source"] == {"kind": "sdist", "url": _file("mamba-ssm", "2.3.1", "sdist")["url"],
                                             "sha256": "d" * 64}
    assert builds["mamba-ssm"]["env"] == {"MAMBA_FORCE_BUILD": "TRUE"}
    assert builds["lies"]["source"]["kind"] == "sdist"  # its own files need GLIBCXX_3.4.32 whatever its tag says
    assert builds["torch-memory-saver"]["source"] == {"kind": "git", "repo": "fzyzcjy/torch_memory_saver",
                                                      "commit": "d64a639" + "0" * 33}
    assert builds["flash-attn-3"]["source"] == {"kind": "git", "repo": "Dao-AILab/flash-attention",
                                                "commit": "f" * 40, "subdirectory": "hopper"}
    assert builds["deep-ep"]["source"]["repo"] == "deepseek-ai/DeepEP"  # a local directory: only its recipe source
    assert builds["deep-ep"]["origin"] == "build_recipes source"
    assert builds["deep-ep"]["links"] == PINS["build_recipes"]["deep-ep"]["links"]  # rl-ext makes them
    assert builds["deep-ep"]["env"]["RDMA_CORE_HOME"] == "/opt/rdma-core" and "links" not in builds["mamba-ssm"]
    why = {}
    for u in plan["unresolved"]:
        why.setdefault(u["name"], []).append(u["why"])
    assert sorted(why) == ["flash-attn", "flashqla", "late", "setuptools", "sglang-router", "tilelang",
                           "transformer-engine"]
    assert "no lock.local_wheel_sources prefix maps" in why["flash-attn"][0]
    assert "build_recipes.flash-attn.source" in why["flash-attn"][0]
    assert why["flashqla"] == ["VCS install without a GitHub commit"]
    assert "0 files with the image's wheel tags" in why["late"][0]  # uploaded after the cutoff
    assert "a fork or another index's build" in why["sglang-router"][0]  # same version, other files
    assert "0 files with the image's wheel tags" in why["tilelang"][0]  # another index's build
    assert "changed after the install" in why["transformer-engine"][0]
    assert why["setuptools"] == ["build requirement setuptools<80.0.0 of megatron-lm: the lock has 80.9.0"]
    assert [e["name"] for e in plan["left_out"]] == ["fake-int4-quant-cuda"]
    assert plan["system"] == [{"name": "python-apt", "version": "2.7.7", "site": "/usr/lib/python3/dist-packages"}]

    # accepted modifications, the right setuptools and a source for flash-attn resolve the rest
    pins["lock"]["accepted_modifications"] = {"transformer-engine": "the B300 whitelist patch; no B300 here"}
    pins["build_recipes"]["flash-attn"]["source"] = {"kind": "sdist", "url": "https://files.pythonhosted.org/x/flash_attn-2.8.3.tar.gz",
                                                     "sha256": "c" * 64}
    rows = [r for r in rows if r["name"] not in ("flashqla", "late", "sglang-router", "tilelang")]
    rows[-1] = row("setuptools", "79.0.1", ["py3-none-any"])
    files[("setuptools", "79.0.1")] = [wheel("setuptools", "79.0.1", "py3-none-any", "0")]
    records[wheel("setuptools", "79.0.1", "py3-none-any", "0")["url"]] = _rec("setuptools")
    plan = build.rl_lock_plan({"distributions": rows}, pins, pypi=_pypi(files), simple=simple,
                              wheel_record=wheel_record, fetch_sha256=fetch_sha256)
    assert plan["unresolved"] == []
    assert {b["name"]: b["origin"] for b in plan["builds"]}["flash-attn"] == "build_recipes source"
    assert "transformer-engine" in {line.split(" @ ")[0] for line in plan["lines"]}
    lock, builds_file = build.write_rl_lock(plan, "f" * 64, tmp_path, _kit_facts())
    text = lock.read_text()
    assert build.lock_status(lock) == "complete" and build.load_rl_builds(builds_file)["status"] == "complete"
    assert "# left out: fake-int4-quant-cuda" in text and "# skipped system: python-apt" in text
    assert re.search(r"^# kit manifest sha256: [0-9a-f]{64}$", text, re.M)
    assert "# ext survey failures in the Miles image: 1 dlopen, 0 import" in text
    data = build.load_rl_builds(builds_file)
    assert data["reference_ext_failures"] == {"dlopen": {"x/libplugin.so": "OSError: libmlx5.so.1"}, "import": {}}
    assert data["untracked"]["shown"] == ["flash_attn_3/flash_attn_interface.py"]
    assert [e["name"] for e in data["left_out"]] == ["fake-int4-quant-cuda"]
    # a missing build requirement or a mismatched mapped file stays unresolved
    pins["lock"]["extra_wheels"].pop("ninja")
    records[release + "apex-0.1-cp312-cp312-linux_x86_64.whl"] = _rec("apex", "-other")
    plan = build.rl_lock_plan({"distributions": rows}, pins, pypi=_pypi(files), simple=simple,
                              wheel_record=wheel_record, fetch_sha256=fetch_sha256)
    why = {u["name"]: u["why"] for u in plan["unresolved"]}
    assert sorted(why) == ["apex", "ninja"]
    assert "ninja of rl-ext is not in the lock; add it to lock.extra_wheels" in why["ninja"]
    assert "RECORD (1 files) differs" in why["apex"]
    lock, _ = build.write_rl_lock(plan, "f" * 64, tmp_path, _kit_facts())
    assert build.lock_status(lock) == "unresolved" and "# unresolved: apex ninja" in lock.read_text()


def test_rl_lock_plan_builds_pure_python_sdists_and_carries_copies():
    """A pure Python distribution that the index has only as an sdist (the Miles image's pip built its wheel)
    builds from that sdist with its recipe's build requirements; FlashAttention 3's recipe carries its copy."""
    site = PINS["reference_image"]["facts_site"]

    def row(name, version, tags, direct=None):
        return {"name": name, "version": version, "site": site, "wheel_tags": tags, "direct_url": direct,
                "elf_needs": {}, "record_sha256": build.record_digest(_rec(build.normalize(name)))[0],
                "record_files": 1, "drift": None}

    rows = [row("pylatexenc", "2.10", ["py3-none-any"]), row("cubloaty", "0.1.0b3", ["py3-none-any"]),
            row("twice", "1.0", ["py3-none-any"]),
            row("flash_attn_3", "3.0.0b1", ["cp39-abi3-linux_x86_64"],
                direct={"url": "file:///tmp/wheels/flash_attn_3-3.0.0b1-cp39-abi3-linux_x86_64.whl",
                        "archive_info": {"hashes": {"sha256": "b" * 64}}})]
    files = {("pylatexenc", "2.10"): [_file("pylatexenc", "2.10", "sdist", "1")],
             ("cubloaty", "0.1.0b3"): [_file("cubloaty", "0.1.0b3", "sdist", "2")],
             ("twice", "1.0"): [_file("twice", "1.0", "sdist", "3"),
                                dict(_file("twice", "1.0", "sdist", "4"), filename="twice-1.0.zip")]}
    pins = json.loads(json.dumps(PINS))
    pins["lock"]["build_requirements"] = {"why": "test"}
    pins["lock"]["extra_wheels"] = {
        n: {"version": v, "url": f"https://files.pythonhosted.org/x/{n}-{v}-py3-none-any.whl", "sha256": "e" * 64}
        for n, v in (("setuptools", "79.0.1"), ("wheel", "0.47.0"), ("setuptools-scm", "10.2.0"))}
    plan = build.rl_lock_plan({"distributions": rows}, pins, pypi=_pypi(files), simple=None,
                              wheel_record=lambda url: pytest.fail(url), fetch_sha256=lambda url: pytest.fail(url))
    builds = {b["name"]: b for b in plan["builds"]}
    assert builds["pylatexenc"]["source"] == {"kind": "sdist", "url": _file("pylatexenc", "2.10", "sdist")["url"],
                                              "sha256": "1" * 64}
    assert builds["pylatexenc"]["origin"] == "PyPI sdist" and "build_requires" not in builds["pylatexenc"]
    assert builds["cubloaty"]["build_requires"] == ["setuptools>=45", "wheel", "setuptools-scm>=6.2"]
    assert builds["flash-attn-3"]["origin"] == "build_recipes source"
    assert builds["flash-attn-3"]["source"]["subdirectory"] == "hopper"
    assert builds["flash-attn-3"]["copies"] == {"{site}/flash_attn_3/flash_attn_interface.py":
                                                "{site}/flash_attn_interface.py"}
    assert "patches" not in builds["flash-attn-3"]
    assert [(u["name"], "not one sdist" in u["why"]) for u in plan["unresolved"]] == [("twice", True)]
    pins["lock"]["extra_wheels"].pop("setuptools-scm")  # cubloaty's own build requirement must be in the lock
    plan = build.rl_lock_plan({"distributions": rows[:2]}, pins, pypi=_pypi(files), simple=None,
                              wheel_record=lambda url: pytest.fail(url), fetch_sha256=lambda url: pytest.fail(url))
    assert [(u["name"], u["why"]) for u in plan["unresolved"]] == [
        ("setuptools-scm", "build requirement setuptools-scm>=6.2 of rl-ext cubloaty is not in the lock; "
                           "add it to lock.extra_wheels")]


def test_simple_index_files(monkeypatch):
    page = ('<a href="/whl/cu130/torch-2.11.0%2Bcu130-cp312-cp312-manylinux_2_28_x86_64.whl#sha256=' + "a" * 64
            + '">x</a>\n<a href="/whl/cu130/torch-2.11.0%2Bcu130-cp313-cp313-win_amd64.whl#sha256=' + "b" * 64 + '">y</a>')

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    seen = []
    monkeypatch.setattr(build.urllib.request, "urlopen", lambda req, timeout: seen.append(req.full_url)
                        or Response(page.encode()))
    files = build.simple_index_files("https://download.pytorch.org/whl/cu130", "torch")
    assert seen == ["https://download.pytorch.org/whl/cu130/torch/"]
    assert files[0] == {"filename": "torch-2.11.0+cu130-cp312-cp312-manylinux_2_28_x86_64.whl",
                        "url": "https://download.pytorch.org/whl/cu130/torch-2.11.0%2Bcu130-cp312-cp312-manylinux_2_28_x86_64.whl",
                        "sha256": "a" * 64}
    assert build.wheel_version(files[0]["filename"]) == "2.11.0+cu130"


# == the Pi runtime layer ====================================================


def _sri(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def test_pi_pins():
    assert PI["node"]["version"] == "v22.19.0" and PI["pi"]["version"] == "0.80.6"
    assert PI["node"]["url"].endswith("/v22.19.0/node-v22.19.0-linux-x64.tar.gz")
    assert re.fullmatch(r"[0-9a-f]{64}", PI["node"]["sha256"]) and PI["node"]["size"] > 0
    assert PI["pi"]["url"].startswith(PI["registry"]) and PI["pi"]["integrity"].startswith("sha512-")
    assert PI["platform"] == {"os": "linux", "cpu": "x64"} and PI["ignore_scripts"] is True
    assert PI["layer"]["mtime"] == build.ARCHIVE_MTIME and PINS["pi_layer"] == "pi-layer.json"
    for path, integrity in PI["integrity_overrides"].items():
        assert path.startswith("node_modules/@earendil-works/") and integrity.startswith("sha512-")


def test_sri_and_platform_rules():
    data = b"package"
    assert build.sri_matches(data, _sri(data)) and not build.sri_matches(b"other", _sri(data))
    assert build.sri_matches(data, "sha1-xyz " + _sri(data))
    linux = {"os": "linux", "cpu": "x64"}
    assert build.npm_entry_fits({}, linux)
    assert build.npm_entry_fits({"os": ["linux"], "cpu": ["x64"], "libc": ["musl"]}, linux)
    assert not build.npm_entry_fits({"os": ["darwin"], "cpu": ["x64"]}, linux)
    assert not build.npm_entry_fits({"os": ["linux"], "cpu": ["arm64"]}, linux)
    assert build.npm_entry_fits({"os": ["!win32"]}, linux) and not build.npm_entry_fits({"os": ["!linux"]}, linux)


def _shrinkwrap(extra=None):
    reg = PI["registry"]
    packages = {
        "": {"name": PI["pi"]["package"], "version": PI["pi"]["version"]},
        "node_modules/chalk": {"version": "5.6.2", "resolved": f"{reg}chalk/-/chalk-5.6.2.tgz", "integrity": "sha512-A"},
        "node_modules/@earendil-works/pi-ai": {"version": "0.80.6", "resolved": f"{reg}@earendil-works/pi-ai/-/pi-ai-0.80.6.tgz"},
        "node_modules/@mariozechner/clipboard-linux-x64-gnu": {
            "resolved": f"{reg}c-gnu.tgz", "integrity": "sha512-B", "os": ["linux"], "cpu": ["x64"], "libc": ["glibc"],
            "optional": True},
        "node_modules/@mariozechner/clipboard-linux-x64-musl": {
            "resolved": f"{reg}c-musl.tgz", "integrity": "sha512-C", "os": ["linux"], "cpu": ["x64"], "libc": ["musl"],
            "optional": True},
        "node_modules/@mariozechner/clipboard-darwin-arm64": {
            "resolved": f"{reg}c-mac.tgz", "integrity": "sha512-D", "os": ["darwin"], "cpu": ["arm64"], "optional": True},
        "node_modules/vitest": {"resolved": f"{reg}vitest.tgz", "integrity": "sha512-E", "dev": True},
    }
    packages.update(extra or {})
    return {"lockfileVersion": 3, "packages": packages}


def test_pi_closure():
    pi = json.loads(json.dumps(PI))
    pi["integrity_overrides"] = {"node_modules/@earendil-works/pi-ai": "sha512-O"}
    got = {e["path"]: e["integrity"] for e in build.pi_closure(_shrinkwrap(), pi)}
    assert got == {"node_modules/@earendil-works/pi-ai": "sha512-O", "node_modules/chalk": "sha512-A",
                   "node_modules/@mariozechner/clipboard-linux-x64-gnu": "sha512-B",
                   "node_modules/@mariozechner/clipboard-linux-x64-musl": "sha512-C"}
    with pytest.raises(build.BuildError, match="not pinned"):
        build.pi_closure(_shrinkwrap(), PI | {"integrity_overrides": {}})
    with pytest.raises(build.BuildError, match="not pinned"):
        build.pi_closure(_shrinkwrap({"node_modules/x": {"resolved": "https://example.com/x.tgz", "integrity": "sha512-X"}}),
                         pi)
    with pytest.raises(build.BuildError, match="does not install"):
        build.pi_closure(_shrinkwrap(), pi | {"integrity_overrides": {**pi["integrity_overrides"],
                                                                      "node_modules/gone": "sha512-G"}})
    with pytest.raises(build.BuildError, match="unexpected shrinkwrap path"):
        build.pi_closure(_shrinkwrap({"../evil": {"resolved": PI["registry"] + "e.tgz", "integrity": "sha512-E"}}), pi)


def _tgz(files: dict, top: str = "package", links: dict | None = None) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, (data, mode) in sorted(files.items()):
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size, info.mode = len(data), mode
            tar.addfile(info, io.BytesIO(data))
        for name, target in sorted((links or {}).items()):
            info = tarfile.TarInfo(f"{top}/{name}")
            info.type, info.linkname = tarfile.SYMTYPE, target
            tar.addfile(info)
    return gzip.compress(raw.getvalue(), mtime=0)


def test_assemble_and_pack_the_pi_layer_offline(tmp_path):
    reg = PI["registry"]
    dep = _tgz({"package.json": (b'{"name":"chalk","version":"5.6.2"}', 0o644), "index.js": (b"x", 0o644)})
    shrink = json.dumps({"lockfileVersion": 3, "packages": {
        "": {"name": PI["pi"]["package"], "version": PI["pi"]["version"]},
        "node_modules/chalk": {"resolved": f"{reg}chalk/-/chalk-5.6.2.tgz", "integrity": _sri(dep)}}}).encode()
    manifest = json.dumps({"name": PI["pi"]["package"], "version": PI["pi"]["version"],
                           "bin": {"pi": "dist/cli.js"}}).encode()
    pkg = _tgz({"package.json": (manifest, 0o644), "npm-shrinkwrap.json": (shrink, 0o644),
                "dist/cli.js": (b"#!/usr/bin/env node\nconsole.log('0.80.6')\n", 0o644)})
    node = _tgz({"bin/node": (b"#!/bin/sh\n", 0o755), "lib/node_modules/npm/bin/npm-cli.js": (b"", 0o755)},
                top="node-v22.19.0-linux-x64", links={"bin/npm": "../lib/node_modules/npm/bin/npm-cli.js"})
    blobs = {PI["node"]["url"]: node, PI["pi"]["url"]: pkg, f"{reg}chalk/-/chalk-5.6.2.tgz": dep}
    pi = json.loads(json.dumps(PI))
    pi["node"].update(sha256=hashlib.sha256(node).hexdigest(), size=len(node))
    pi["pi"].update(sha256=hashlib.sha256(pkg).hexdigest(), size=len(pkg), integrity=_sri(pkg),
                    shrinkwrap_sha256=hashlib.sha256(shrink).hexdigest())
    pi["integrity_overrides"] = {}

    def fetch(url, target, sha256=None, size=None, **kw):
        data = blobs[url]
        assert sha256 is None or hashlib.sha256(data).hexdigest() == sha256
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(target).write_bytes(data)
        return Path(target)

    root, info = build.assemble_pi_layer(pi, tmp_path / "work", fetch=fetch)
    prefix = root / PI["layer"]["root"].lstrip("/")
    package = prefix / "lib" / "node_modules" / PI["pi"]["package"]
    assert (prefix / "bin" / "node").is_file() and os.readlink(prefix / "bin" / "npm").startswith("../lib/")
    assert (package / "node_modules" / "chalk" / "index.js").read_bytes() == b"x"
    link = prefix / "bin" / "pi"
    assert os.readlink(link) == "../lib/node_modules/@earendil-works/pi-coding-agent/dist/cli.js"
    assert (package / "dist" / "cli.js").stat().st_mode & 0o111 and info == {"packages": 1, "bin": str(link.relative_to(root))}
    one = build.pack_layer(root, tmp_path / "a" / "layer.tar.gz", PI["layer"]["mtime"])
    two = build.pack_layer(root, tmp_path / "b" / "layer.tar.gz", PI["layer"]["mtime"])
    assert one == two and one["sha256"] == sha256(tmp_path / "a" / "layer.tar.gz")
    with tarfile.open(tmp_path / "a" / "layer.tar.gz") as tar:
        members = tar.getmembers()
    names = [m.name for m in members]
    assert names == sorted(names) and f"{PI['layer']['root'].lstrip('/')}/bin/pi" in names
    assert all(m.uid == 0 and m.gid == 0 and m.mtime == PI["layer"]["mtime"] for m in members)
    # a changed dependency, package or shrinkwrap is refused
    blobs[f"{reg}chalk/-/chalk-5.6.2.tgz"] = dep + b"\0"
    with pytest.raises(build.BuildError, match="integrity differs from the shrinkwrap"):
        build.assemble_pi_layer(pi, tmp_path / "work2", fetch=fetch)
    blobs[f"{reg}chalk/-/chalk-5.6.2.tgz"] = dep
    with pytest.raises(build.BuildError, match="shrinkwrap differs"):
        build.assemble_pi_layer(pi | {"pi": pi["pi"] | {"shrinkwrap_sha256": "0" * 64}}, tmp_path / "work3", fetch=fetch)
    with pytest.raises(build.BuildError, match="integrity differs from the pin"):
        build.assemble_pi_layer(pi | {"pi": pi["pi"] | {"integrity": _sri(b"x")}}, tmp_path / "work4", fetch=fetch)


# == the d153 Harbor environment =============================================


def test_d153_environment_imports_no_harbor_and_destroys_on_every_stop():
    out = subprocess.run([sys.executable, "-I", "-B", "-c",
                          "import sys; sys.path.insert(0, sys.argv[1]); import d153rl.harbor_env as h; "
                          "assert 'harbor' not in sys.modules; print(h.IMPORT_PATH)", str(TOOLS / "rl")],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "d153rl.harbor_env:D153BrokerEnvironment"
    life = harbor_env.BrokerLifecycle()
    ended = []

    class Box:
        async def destroy(self):
            ended.append(1)

    life.attach(Box())
    with pytest.raises(RuntimeError, match="already holds"):
        life.attach(Box())
    asyncio.run(life.stop(delete=False))  # Harbor's stop(delete=False) still ends the sandbox
    asyncio.run(life.stop(delete=True))
    assert ended == [1] and life.sandbox is None and life.stops == [False, True]
    assert harbor_env.pinned_image("ghcr.io/o/i@sha256:" + "a" * 64)
    for bad in (None, "", "ubuntu:22.04", "ghcr.io/o/i:latest", "ghcr.io/o/i@sha256:abc"):
        with pytest.raises(ValueError, match="pinned by sha256"):
            harbor_env.pinned_image(bad)
    with pytest.raises(AttributeError):
        harbor_env.no_such_name  # noqa: B018


def test_d153_environment_class_on_harbor_0_23(tmp_path):
    harbor = pytest.importorskip("harbor")
    from importlib.metadata import version

    if not version("harbor").startswith(harbor_env.HARBOR_SERIES):
        pytest.skip(f"Harbor {version('harbor')} here; the class is written against {harbor_env.HARBOR_SERIES}x")
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    cls = harbor_env.D153BrokerEnvironment
    assert cls.type() == "d153" and not cls.__abstractmethods__ and harbor
    kwargs = dict(environment_dir=tmp_path, environment_name="t", session_id="t__env",
                  trial_paths=TrialPaths(trial_dir=tmp_path))
    env = cls(task_env_config=EnvironmentConfig(docker_image="ghcr.io/o/i@sha256:" + "a" * 64), **kwargs)
    harbor_env.set_broker(None)
    old = os.environ.pop("RSI_SANDBOX_PYTHONPATH", None)
    try:  # without a broker endpoint a trial fails before it creates anything (WP-v3-3 tests the rest)
        with pytest.raises(Exception, match="RSI_SANDBOX_PYTHONPATH is not set"):
            asyncio.run(env.start(force_build=False))
    finally:
        if old is not None:
            os.environ["RSI_SANDBOX_PYTHONPATH"] = old
    assert env._d153.sandbox is None
    with pytest.raises(ValueError, match="pinned by sha256"):
        cls(task_env_config=EnvironmentConfig(docker_image="ubuntu:22.04"), **kwargs)


# == self test and wrapper ===================================================

SELFTEST = TOOLS / "rl" / "selftest.sh"
RL_ENV = TOOLS / "rl" / "rl-env"


def test_selftest_script_shape():
    text = SELFTEST.read_text()
    assert SELFTEST.stat().st_mode & 0o111 and RL_ENV.stat().st_mode & 0o111
    assert subprocess.run(["bash", "-n", str(SELFTEST)]).returncode == 0
    listed = [int(n) for n in re.findall(r"^#\s+(\d+)\s{2}", text, re.M)]
    checked = [int(n) for n in re.findall(r'^result "(\d+) ', text, re.M)]
    assert listed == checked == list(range(1, 15))
    assert PINS["selftest"] == "/opt/task-tools/rl/selftest.sh"
    for path in (PINS["venv"], PINS["tokenizer"]["path"], PINS["sources"]["miles"]["path"],
                 PINS["sources"]["sglang"]["path"], PINS["aes_venv"]["path"], str(build.IMAGE_RECORD / "rl.json"),
                 str(build.RL_INPUTS / build.RL_PINS), str(build.V3_GATES_MOUNT), str(build.PI_LAYER_DIR)):
        assert path in text, path
    # the operator kit's seven checks keep their numbers and names
    for name in ("2 sglang fixes present", "3 imports", "4 transformers and Lightning config",
                 "5 miles nemotron3 mask and MTP shim tests", "6 sglang Nemotron 3 parser tests",
                 "7 exp2-lightning arguments parse"):
        assert f'result "{name}"' in text, name
    # and its checks 8 and 9 (bridge provider finalize, MambaStack recompute) are 13 and 14 here
    for name in ("13 bridge provider finalize with the exp2-lightning arguments",
                 "14 Megatron MambaStack honors full recompute"):
        assert f'result "{name}"' in text, name
    assert '"moe_token_dispatcher_type": "alltoall"' in text
    assert "provider.finalize()" in text and "_apply_bridge_runtime_config(provider, args)" in text
    assert "recompute_granularity == 'full' and self.training" in text
    if shutil.which("shellcheck"):
        out = subprocess.run(["shellcheck", "-S", "warning", str(SELFTEST), str(RL_ENV)], capture_output=True, text=True)
        assert out.returncode == 0, out.stdout


def test_selftest_python_blocks_compile():
    text = SELFTEST.read_text()
    blocks = re.findall(r"<<'PY'\n(.*?)\nPY\n", text, re.S)
    assert len(blocks) == 8
    for block in blocks:
        compile(block, "selftest-block", "exec")


INTERPRETER = re.compile(r'(?:"\$(?:PY|AESPY)"|(?<![\w$])/\S*/python[0-9.]*)(?=\s)')


def interpreter_options(text: str) -> list[tuple[str, list[str]]]:
    """Every interpreter call of a shell script outside comments, assignments and here documents:
    ``(line, options)`` with the options before the script, ``-`` or ``-m``/``-c``."""
    found = []
    in_doc = None
    for line in text.splitlines():
        if in_doc:
            in_doc = None if line == in_doc else in_doc
            continue
        doc = re.search(r"<<'(\w+)'", line)
        code = line.split(" #", 1)[0]
        if code.lstrip().startswith("#") or re.match(r"\s*[A-Z_]+=", code):
            in_doc = doc.group(1) if doc else None
            continue
        for match in INTERPRETER.finditer(code):
            options = []
            for token in code[match.end():].split():
                if not token.startswith("-") or token == "-":
                    break
                options.append(token)
                if token in ("-m", "-c"):
                    break
            found.append((line.strip(), options))
        in_doc = doc.group(1) if doc else None
    return found


def test_selftest_interpreters_write_no_bytecode():
    """Stage build 418311 (2026-11-05) failed at `authority`: the self test, which `rl-check` runs in
    the writable image, left /opt/task-tools/rl/d153rl/__pycache__ (check 8 imports d153rl with
    `-I` and no `-B`) and the system python's _distutils_hack bytecode below the image's site
    directory (check 9). `-I` ignores PYTHONDONTWRITEBYTECODE, so every interpreter needs `-B`."""
    calls = interpreter_options(SELFTEST.read_text())
    assert len(calls) == 12, calls
    assert [line for line, options in calls if "-B" not in options] == []
    assert sum("$AESPY" in line for line, _ in calls) == 1
    assert sum(line.startswith("/usr/bin/python3.12") for line, _ in calls) == 2
    assert sum("-m" in options and "pytest" in line for line, options in calls) == 2
    # the variable stays for interpreters the checks start without -I (harbor's console script)
    assert "export PYTHONDONTWRITEBYTECODE=1" in SELFTEST.read_text()


def test_interpreter_options_reads_calls_and_skips_documents():
    text = ("# \"$PY\" -I - in a comment\nPY=$VENV/bin/python\n\"$PY\" -I - a <<'PY'\nimport x  # /usr/bin/python3 -c\n"
            "PY\n( cd x && \"$PY\" -B -m pytest -q )\n/usr/bin/python3.12 -I -B /f.py rl-elf >o 2>&1\n"
            "S=$SGL/python/sglang/srt\n")
    assert interpreter_options(text) == [("\"$PY\" -I - a <<'PY'", ["-I"]),
                                         ('( cd x && "$PY" -B -m pytest -q )', ["-B", "-m"]),
                                         ("/usr/bin/python3.12 -I -B /f.py rl-elf >o 2>&1", ["-I", "-B"])]


def test_build_steps_run_isolated_interpreters_with_b():
    """build.py's own interpreter calls: wherever one runs isolated (``-I``, which ignores
    PYTHONDONTWRITEBYTECODE of build_env), ``-B`` follows."""
    text = (TOOLS / "build.py").read_text()
    isolated = re.findall(r'"-I", ("[^"]*")', text)
    assert len(isolated) >= 12 and set(isolated) == {'"-B"'}, isolated


def test_rl_env_wrapper(tmp_path):
    out = subprocess.run([str(RL_ENV), "env"], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert out.returncode == 0, out.stderr
    env = dict(line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)
    assert env["PATH"].split(":")[0] == f"{PINS['venv']}/bin"
    assert env["MILES_DIR"] == PINS["sources"]["miles"]["path"]
    assert env["MEGATRON_DIR"] == PINS["sources"]["megatron-lm"]["path"]
    assert env["AES_ROOT"] == PINS["autoenvscaling"]["path"] and env["CUDA_HOME"] == str(build.CUDA_WORK)
    assert subprocess.run([str(RL_ENV)], capture_output=True).returncode == 2


def test_rl_readme_states_the_built_layout():
    text = (TOOLS / "rl" / "README.md").read_text()
    for value in ("/opt/venvs/rl", "/opt/venvs/aes", "/opt/rl/miles", "/opt/rl/Megatron-LM", "/opt/rl/Megatron-Bridge",
                  "/opt/rl/sglang", "/opt/rl/autoenvscaling", "/opt/d153/pi-layer/pi-layer.tar.gz", "Harbor 0.23.0",
                  "`harbor_env = \"d153\"`", "Pi 0.80.6", "Node.js v22.19.0", "5e392cf2", "4716f75", "07d61e1",
                  "77bf840", "torch 2.11.0", "rl-env", "selftest.sh"):
        assert value in text, value
    assert chr(0x2014) not in text and chr(0x2013) not in text
