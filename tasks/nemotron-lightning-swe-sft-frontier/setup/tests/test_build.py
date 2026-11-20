"""WP10 SIF build: Dockerfile, environment/tools/build.py, pins and locks.

Offline by default. The live tests at the end run only on a host with
``apptainer`` when ``D153_WP10_SIF`` (a task image stage build) and
``D153_WP10_BASE_SIF`` (a SIF of the pinned vLLM image) are set; they never
use a GPU and run every container without network.
"""
from __future__ import annotations

import ast
import hashlib
import http.server
import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ENV = ROOT / "environment"
BUILD_PY = ENV / "tools" / "build.py"
DOCKERFILE = ENV / "Dockerfile"


def _load(name: str, path: Path):
    """Import a file without writing bytecode next to it (environment/ is the
    image build context, where bytecode must never appear)."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = keep
    return module


build = _load("d153_wp10_build", BUILD_PY)


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


SOURCES = json.loads((ENV / "sources.json").read_text())
BOOT = json.loads((ENV / "bootstrap.json").read_text())
LAYERS = json.loads((ENV / "runtime" / "layers.json").read_text())
NEL_PINS = json.loads((ENV / "tools" / "d153nel" / "nel-pins.json").read_text())
STAGES = build.parse_dockerfile(DOCKERFILE.read_text())
# environment/web-replay comes from the dev replay recorder; until it lands the
# offline tests treat it as the one COPY source that may be absent.
REPLAY_SRC = build.WEB_REPLAY_CONTEXT + "/"
ALLOW_MISSING = () if (ENV / build.WEB_REPLAY_CONTEXT).is_dir() else (REPLAY_SRC,)


def l_agent_layer():
    return next(layer for layer in LAYERS["layers"] if layer["id"] == "l_agent")


# == Dockerfile ==============================================================


def test_dockerfile_stages_and_pinned_bases():
    assert [s["name"] for s in STAGES] == ["l-agent", "task"]
    for stage in STAGES:
        assert re.fullmatch(r"[a-z0-9.\-]+/[a-z0-9._/\-]+@sha256:[0-9a-f]{64}", stage["from"]), stage["from"]
    serve = SOURCES["images"]["serve_base"]
    assert STAGES[1]["from"] == serve["ref"]
    assert serve["ref"].endswith("@" + serve["index_digest"])
    assert serve["tag"] == "vllm/vllm-openai:v0.26.0" and serve["vllm_version"] == "0.26.0"
    for key in ("index_digest", "amd64_digest", "config_digest"):
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", serve[key])


def test_l_agent_stage_is_wp4_stage_definition():
    stage_spec = l_agent_layer()["recipe"]["sif_stage"]
    stage = STAGES[0]
    assert stage["from"] == stage_spec["image"] == SOURCES["images"]["l_agent_stage"]["ref"]
    copies = [op for op in stage["ops"] if op["op"] == "COPY"]
    assert copies == [{"op": "COPY", "from": None, "dst": "/d153build/",
                       "src": ["runtime/build_runtime_tree.py", "tools/d153nel/layers.py", "locks/oh-runtime.lock"]}]
    runs = [op["command"] for op in stage["ops"] if op["op"] == "RUN"]
    # WP4's stage_definition: its sif_stage command plus the /tmp and /var/tmp excludes.
    assert runs == ["umask 022 && " + stage_spec["command"] + " --exclude /tmp --exclude /var/tmp"]
    setup_brt = _load("d153_wp10_brt", ROOT / "setup" / "build_runtime_tree.py")
    definition = setup_brt.stage_definition(stage_spec["image"])
    assert stage_spec["command"].split(" ", 1)[1].replace("\\", "") in " ".join(definition.replace("\\\n", " ").split())
    assert "--exclude /tmp --exclude /var/tmp" in definition
    out = next(op for op in STAGES[1]["ops"] if op["op"] == "COPY" and op["from"] == "l-agent")
    assert out["src"] == [stage_spec["output"]] and out["dst"] == "/opt/d153-build/l_agent.tar.gz"


def test_stage_recipe_copy_is_byte_equal_to_wp4():
    assert (ENV / "runtime" / "build_runtime_tree.py").read_bytes() == (ROOT / "setup" / "build_runtime_tree.py").read_bytes()


# CUDA extension packages of the train venv whose setup.py first tries to
# download a prebuilt wheel from the project's GitHub releases (a file in no
# lock and with no hash) unless this variable is exactly "TRUE", by the
# build.py step that compiles them.
FORCE_BUILD = {"transformer-engine-torch": ("train-ext", "NVTE_PYTORCH_FORCE_BUILD"),
               "mamba-ssm": ("work", "MAMBA_FORCE_BUILD"), "causal-conv1d": ("work", "CAUSAL_CONV1D_FORCE_BUILD"),
               "fast-hadamard-transform": ("work", "FAST_HADAMARD_TRANSFORM_FORCE_BUILD")}
STEP_RUN = re.compile(r"((?:[A-Z][A-Z0-9_]*=\S+ )*)/usr/bin/python3\.12 -I -B /opt/task-tools/build\.py ([a-z0-9-]+)")


def step_runs() -> dict:
    """``{step: {variable: value}}`` of the task stage's RUN lines: the
    build.py step and the variables set for that command alone."""
    out = {}
    for op in STAGES[1]["ops"]:
        if op["op"] == "RUN":
            match = STEP_RUN.fullmatch(op["command"])
            assert match, op["command"]
            assert match.group(2) not in out, match.group(2)
            out[match.group(2)] = dict(kv.split("=", 1) for kv in match.group(1).split())
    return out


def test_task_stage_runs_every_step_once_in_order():
    ops = STAGES[1]["ops"]
    runs = step_runs()
    steps = list(runs)
    assert steps == list(build.IMAGE_STEPS)
    # Only the steps that compile CUDA extensions set variables of their own:
    # the FORCE_BUILD switches.
    switches: dict = {}
    for step, variable in FORCE_BUILD.values():
        switches.setdefault(step, {})[variable] = "TRUE"
    assert {step: env for step, env in runs.items() if env} == switches == {
        "train-ext": {"NVTE_PYTORCH_FORCE_BUILD": "TRUE"},
        "work": {"MAMBA_FORCE_BUILD": "TRUE", "CAUSAL_CONV1D_FORCE_BUILD": "TRUE",
                 "FAST_HADAMARD_TRANSFORM_FORCE_BUILD": "TRUE"}}
    assert steps[0] == "pristine" and steps[-2:] == ["guard", "authority"]
    kinds = [op["op"] for op in ops]
    # every COPY precedes every RUN, so the Apptainer translation (whose %files
    # always run first) has the same order of effects as podman
    assert kinds.index("RUN") > max(i for i, k in enumerate(kinds) if k == "COPY")
    for op in ops:
        if op["op"] == "COPY" and op["from"] is None:
            for src in op["src"]:
                assert (ENV / src).exists() or src in ALLOW_MISSING, src
    assert [s for s in ("pristine", "d153", "train", "cuda", "train-ext", "work") if s in steps] == \
        ["pristine", "d153", "train", "cuda", "train-ext", "work"]
    # the train venv (with Transformer Engine's PyTorch extension) is part of
    # the M1 stage builds; the other extension builds, DeepEP, the other Work
    # venvs and the weights are not
    assert {"train", "cuda", "train-ext"} <= set(build.NON_GPU_STEPS)
    assert not {"work", "assets", "workspace"} & set(build.NON_GPU_STEPS)


def test_image_adds_no_environment():
    """The serve stack runs in its image's environment: the task image adds no
    ENV at all (no build, library or offline variable; offline flags belong to
    task.toml)."""
    assert not [op for stage in STAGES for op in stage["ops"] if op["op"] == "ENV"]


def test_cuda_extension_builds_compile_their_pinned_sources(monkeypatch):
    """The train venv's deferred CUDA extension builds (transformer-engine-torch
    in train-ext; mamba-ssm, causal-conv1d and fast-hadamard-transform in
    work) run with their FORCE_BUILD variable set to TRUE on that step's
    command, so their setup.py compiles the Bridge lock's source instead of
    fetching a release wheel; those sources are pinned (sdist sha256, git
    commit) and the lock has no wheel of them; build.py's build environment
    passes the variables on to uv and the build backends."""
    import tomllib

    train = BOOT["train"]
    lock = tomllib.loads((ENV / "locks" / "bridge-uv.lock").read_text())
    entries = {p["name"]: p for p in lock["package"]}
    runs = step_runs()
    comments = " ".join(line.lstrip("# ") for line in DOCKERFILE.read_text().splitlines() if line.startswith("#"))
    # every deferred build has its switch; a new one needs its own decision
    assert set(FORCE_BUILD) == set(train["deferred_builds"])
    for package, (step, variable) in FORCE_BUILD.items():
        assert (package in train["train_ext_builds"]) == (step == "train-ext"), package
        assert runs[step][variable] == "TRUE"  # the setup.py compares the value with "TRUE" exactly
        entry = entries[package]
        assert not entry.get("wheels"), package
        assert f"{package} {entry['version']}" in comments, package
        source = entry["source"]
        if "registry" in source:
            assert source["registry"] in ("https://pypi.org/simple", "https://pypi.nvidia.com/"), package
            assert re.fullmatch(r"sha256:[0-9a-f]{64}", entry["sdist"]["hash"]), package
        else:
            pin = re.fullmatch(r"https://github\.com/[^?#]+\.git\?rev=v[0-9.]+#([0-9a-f]{40})", source["git"])
            assert pin and not entry.get("sdist") and pin.group(1) in comments, package
    variables = [variable for _, variable in FORCE_BUILD.values()]
    for variable in variables:
        monkeypatch.setenv(variable, "TRUE")
    env = build.work_env(UV_PROJECT_ENVIRONMENT="/opt/venvs/train")
    assert {v: env.get(v) for v in variables} == {v: "TRUE" for v in variables}


def test_apptainer_def_keeps_the_force_build_variables_on_their_commands(repo_context):
    switches: dict = {}
    for step, variable in FORCE_BUILD.values():
        switches.setdefault(step, []).append(f"{variable}=TRUE")
    commands = {step: " ".join([*names, f"/usr/bin/python3.12 -I -B /opt/task-tools/build.py {step}"])
                for step, names in switches.items()}
    common = dict(only=["task"], base_sif={"task": "/s/vllm.sif"},
                  stage_files={"l-agent:/d153build/out/l_agent.tar.gz": "/h/l_agent.tar.gz"})
    out = build.apptainer_def(STAGES, repo_context, steps=set(build.IMAGE_STEPS), allow_missing=ALLOW_MISSING,
                              **common)
    assert all(f"\n    {command}\n" in out for command in commands.values())
    stage = build.apptainer_def(STAGES, repo_context, steps=set(build.NON_GPU_STEPS), allow_missing=ALLOW_MISSING,
                                **common)
    # the M1 stage builds compile Transformer Engine with its switch and skip work
    assert f"\n    {commands['train-ext']}\n" in stage and "step work skipped" in stage
    assert not any(variable in stage for step, variable in FORCE_BUILD.values() if step == "work")
    assert "%environment" not in out and "%environment" not in stage  # set per command, never for the image


def test_native_route_is_gone():
    for rel in ("isolate.c", "groups.json", "tools/native_metadata.py"):
        assert not (ENV / rel).exists(), rel
    leftovers = [p.name for p in (ENV / "locks").iterdir()
                 if re.fullmatch(r"(django|sphinx)-[0-9.]+\.txt|python-[0-9.]+\.explicit", p.name)]
    assert leftovers == []
    text = DOCKERFILE.read_text() + BUILD_PY.read_text()
    for word in ("isolate", "micromamba", "conda-pack", "opencode-ai", "/opt/opencode", "/opt/runtimes",
                 "swebench-public", "native_metadata", "groups.json", "/opt/venvs/judge\"", "node-v22"):
        assert word not in text, word


def test_build_py_image_steps_use_only_the_standard_library():
    tree = ast.parse(BUILD_PY.read_text())
    top = {alias.name.split(".")[0] for node in tree.body if isinstance(node, ast.Import) for alias in node.names}
    top |= {node.module.split(".")[0] for node in tree.body if isinstance(node, ast.ImportFrom) and node.module}
    assert top <= set(sys.stdlib_module_names) | {"__future__"}, top - set(sys.stdlib_module_names)


# == pins ====================================================================


def test_sources_copy_and_v1_keys():
    assert (ROOT / "tests" / "assets" / "sources.json").read_bytes() == (ENV / "sources.json").read_bytes()
    assert SOURCES["format"] == 2 and SOURCES["cutoff_T"] == "2026-07-22T13:16:11Z"
    assert isinstance(SOURCES["model"], list) and len(SOURCES["model"]) == 2
    assert isinstance(SOURCES["datasets"], dict) and len(SOURCES["datasets"]) == 8
    assert "swebench" not in SOURCES
    for key in ("nemotron", "bridge", "megatron", "gym"):
        assert re.fullmatch(r"[0-9a-f]{40}", SOURCES[key][1])


def test_nel_and_harbor_pins_equal_nel_pins_json():
    assert SOURCES["nel"]["commit"] == NEL_PINS["nel"]["commit"] == "230c8411fff82fa581195b7d088d7fb67d3bc98c"
    assert SOURCES["nel"]["archive_url"].endswith("/" + SOURCES["nel"]["commit"])
    assert re.fullmatch(r"[0-9a-f]{64}", SOURCES["nel"]["tree_sha256"])
    assert SOURCES["harbor"]["version"] == NEL_PINS["harbor"]["version"] == "0.3.0"
    assert SOURCES["harbor"]["sha256"] == NEL_PINS["harbor"]["wheel_sha256"]
    assert SOURCES["harbor"]["url"].endswith("/" + NEL_PINS["harbor"]["wheel"])
    names = [w["name"] for w in SOURCES["nel"]["build_requires"]]
    assert names[0] == "hatchling" and len(names) == len(set(names))


def test_nel_wheel_install_writes_no_build_time_metadata():
    """uv writes uv_cache.json (the local wheel's ctime) into the installed
    dist-info and lists it in RECORD; /opt/venvs/nel is a Judge authority
    tree, so the NeMo Evaluator wheel is installed without installer
    metadata and the venv is the same in every build (readiness C1)."""
    tree = ast.parse(BUILD_PY.read_text())
    step = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "step_nel")
    installs = [n for n in ast.walk(step) if isinstance(n, ast.List)
                and any(isinstance(e, ast.Subscript) and ast.unparse(e) == "built[0]" for e in n.elts)]
    assert len(installs) == 1
    flags = [e.value for e in installs[0].elts if isinstance(e, ast.Constant)]
    assert flags[:2] == ["pip", "install"] and "--no-installer-metadata" in flags


def test_layer_and_mirror_pins():
    pins = SOURCES["layers"]
    assert pins["layers_json_sha256"] == sha256(ENV / "runtime" / "layers.json")
    assert pins["oh_runtime_lock_sha256"] == sha256(ENV / "locks" / "oh-runtime.lock") == LAYERS["lock_sha256"]
    agent = next(a for a in l_agent_layer()["artifacts"] if a["name"] == "l_agent.tar.gz")
    assert (pins["l_agent_sha256"], pins["l_agent_size"]) == (agent["sha256"], agent["size"])
    assert agent["sha256"].startswith("48675a0d")
    for layer in LAYERS["layers"]:
        for item in layer["artifacts"]:
            assert item["name"] == "l_agent.tar.gz" or item["url"].startswith("https://"), item
    mirror = SOURCES["mirror"]
    lock_bytes = (ENV / "locks" / "verify-mirror.lock").read_bytes()
    assert mirror["lock_sha256"] == hashlib.sha256(lock_bytes).hexdigest()
    assert mirror["lock_sha256"].startswith("0f18c49d")
    lock = json.loads(lock_bytes)
    assert mirror["files"] == len(lock["files"]) == lock["provenance"]["counts"]["files"]
    assert mirror["bytes"] == sum(f["size"] for f in lock["files"].values()) == lock["provenance"]["counts"]["bytes"]
    assert all(f["url"].startswith("https://") for f in lock["files"].values())


def test_lock_file_digests_are_recorded():
    recorded = SOURCES["locks"]
    assert set(recorded) == {"nel-judge.txt", "judge-serve.txt", "flash-serve.txt"}
    for name, digest in recorded.items():
        assert digest == sha256(ENV / "locks" / name), name


def test_bootstrap_pins():
    assert BOOT["format"] == 2 and BOOT["image_python"] == "3.12.13"
    assert "micromamba" not in BOOT and "node" not in BOOT
    wheels = {w["name"]: w for w in BOOT["bootstrap"]["wheels"]}
    assert set(wheels) == {"uv"}
    assert f"uv-{BOOT['bootstrap']['uv_version']}-" in wheels["uv"]["url"]
    apt = BOOT["apt"]
    assert re.fullmatch(r"20\d{6}T\d{6}Z", apt["snapshot"])
    assert all(s["uri"] == f"https://snapshot.ubuntu.com/ubuntu/{apt['snapshot']}" for s in apt["sources"])
    assert {s["suite"] for s in apt["sources"]} == {"jammy", "jammy-updates", "jammy-security"}
    assert {"git", "librdmacm-dev"} <= set(apt["packages"])
    # no locale archive: glibc would map it into the serve stack's processes
    assert "locales" not in apt["packages"] and apt["locales"] == []
    assert not [p for p in apt["packages"] if p.startswith("python3") or p.endswith("-dev") and p != "librdmacm-dev"]
    gym = BOOT["gym_python"]
    agent = next(a for layer in LAYERS["layers"] for a in layer["artifacts"] if a["name"].startswith("python/"))
    assert (gym["url"], gym["sha256"], gym["size"]) == (agent["url"], agent["sha256"], agent["size"])
    assert gym["version"] == "3.13.14" and gym["prefix"] == "/opt/python313"
    # the sandbox CPython of Work's rollouts (decision 38): the same python-build-standalone release, x86_64 glibc
    sandbox = BOOT["sandbox_python"]
    release = gym["url"].rsplit("/", 1)[0]
    assert sandbox["url"].startswith(release + "/") and sandbox["kind"] == gym["kind"] == "python-build-standalone"
    assert sandbox["url"].endswith(f"cpython-{sandbox['version']}%2B{release.rsplit('/', 1)[1]}"
                                   "-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz")
    assert sandbox["version"].startswith("3.11.") and re.fullmatch(r"[0-9a-f]{64}", sandbox["sha256"])
    assert sandbox["path"] == "/opt/d153/sandbox-python/" + sandbox["url"].rsplit("/", 1)[1].replace("%2B", "+")
    cuda = BOOT["cuda_work"]
    assert cuda["release"] == "13.3" and cuda["prefix"] == str(build.CUDA_WORK)
    for item in cuda["archives"]:
        assert item["url"].startswith("https://developer.download.nvidia.com/compute/cuda/redist/")
        assert re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) and item["size"] > 0
    assert {"cuda_nvcc", "cuda_cudart", "cccl", "libcublas"} <= {a["component"] for a in cuda["archives"]}
    flash = BOOT["flash_serve"]
    assert flash["sglang"] == "0.5.21" and "sglang==0.5.21" in flash["requirements"]


def _version(text: str) -> tuple:
    return tuple(int(x) for x in text.split("."))


def test_gym_uv_pin_meets_gyms_required_version_before_the_cutoff():
    """Gym's pyproject requires a newer uv than the bootstrap one (the full
    build failed with 'Required uv version >=0.9.30'); the Gym sync uses its
    own sha256 pinned uv, uploaded before the cutoff T."""
    import tomllib

    pin = BOOT["gym_uv"]
    assert pin["version"] == "0.11.29" and re.fullmatch(r"[0-9a-f]{64}", pin["sha256"]) and pin["size"] > 0
    assert pin["url"].startswith("https://files.pythonhosted.org/") and \
        pin["url"].endswith(f"/uv-{pin['version']}-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl")
    assert pin["uploaded"] < SOURCES["cutoff_T"]
    required = tomllib.loads((ENV / "locks" / "gym-pyproject.toml").read_text())["tool"]["uv"]["required-version"]
    assert required.startswith(">=")
    floor = _version(required[2:])
    assert _version(pin["version"]) >= floor > _version(BOOT["bootstrap"]["uv_version"])


def test_gym_uv_is_extracted_and_checked(http_root, tmp_path, monkeypatch):
    import zipfile

    root, base = http_root
    with zipfile.ZipFile(root / "uv-gym.whl", "w") as archive:
        archive.writestr("uv-0.11.29.data/scripts/uv", "#!/bin/sh\necho 'uv 0.11.29 (test)'\n")
    pin = {"version": "0.11.29", "url": f"{base}/uv-gym.whl", "sha256": sha256(root / "uv-gym.whl"),
           "size": (root / "uv-gym.whl").stat().st_size}
    monkeypatch.setattr(build, "SCRATCH", tmp_path / "scratch")
    uv = build.gym_uv(pin)
    assert uv == tmp_path / "scratch" / "uv-gym" / "bin" / "uv" and os.access(uv, os.X_OK)
    assert not str(uv).startswith(str(build.BOOTSTRAP))  # build scratch, never the image's bootstrap uv
    with pytest.raises(build.BuildError, match="sha256"):
        build.gym_uv({**pin, "sha256": "0" * 64, "url": f"{base}/uv-gym.whl?again"})
    with zipfile.ZipFile(root / "uv-old.whl", "w") as archive:
        archive.writestr("uv-0.11.29.data/scripts/uv", "#!/bin/sh\necho 'uv 0.9.26'\n")
    old = {**pin, "url": f"{base}/uv-old.whl", "sha256": sha256(root / "uv-old.whl"),
           "size": (root / "uv-old.whl").stat().st_size}
    with pytest.raises(build.BuildError, match="pinned 0.11.29"):
        build.gym_uv(old)


def _function_source(name: str) -> str:
    tree = ast.parse(BUILD_PY.read_text())
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    return ast.get_source_segment(BUILD_PY.read_text(), node)


def test_work_step_build_fixes():
    """The three recipe fixes the full build needed (2026-10-05): DeepEP's
    Bridge patch with GNU patch (git apply refuses its offset hunk), the
    Work toolkit's CUDA driver stubs on the linker path of the DeepEP build
    (both extensions link -lcuda), and the Gym sync with Gym's own uv."""
    assert build.DEEPEP_PATCH_COMMAND == ["patch", "-p1", "-i"]
    # no git apply in the work step; the version 3 RL patches (step rl) apply with git apply, as the
    # operator kit's build applies the same files cleanly (tests/test_rl_image.py checks them)
    import inspect

    assert '"apply"' not in inspect.getsource(build.step_work)
    work = _function_source("step_work")
    assert "DEEPEP_PATCH_COMMAND + [bridge / \"docker/patches/deepep.patch\"]" in work
    assert "env=deepep_env(rdma, nvshmem)" in work
    assert 'uv=gym_uv(inputs["gym_uv"])' in work
    env = build.deepep_env(Path("/opt/rdma-core"), Path("/n"))
    assert env["LIBRARY_PATH"] == str(build.CUDA_WORK / "lib64" / "stubs")
    assert env["RDMA_CORE_HOME"] == "/opt/rdma-core" and env["NVSHMEM_DIR"] == "/n"
    assert env["CUDA_HOME"] == str(build.CUDA_WORK)  # still the Work toolkit's build environment


def test_work_agent_is_the_operators_native_claude_code_and_needs_no_node():
    """The Work agent is Claude Code; the harness copies the operator's claude
    executable (one file) into the run, so it must be the standalone native
    build, and the image installs nothing for it: no node runtime."""
    agent = BOOT["work_agent"]
    assert agent["agent"] == "Claude Code" and agent["model"] == "claude-opus-5-5"
    assert agent["provided_by"] == "operator" and agent["binary"] == "standalone native build"
    assert agent["node_runtime"] is False
    assert "/usr/local/bin/claude" in agent["note"] and "node" in agent["note"]
    adapters = sorted((ROOT.parent / "RSI-Harness" / "src" / "rsi_harness").glob("cluster/*/adapter.py"))
    copying = [a for a in adapters if "raw_agent_binary = None if oracle else shutil.which(agent_launcher)"
               in a.read_text()]
    if adapters:  # the vendored harness copies the resolved launcher, one file, into the run
        assert copying, adapters
        adapter = copying[0].read_text()
        # harness b30cbe3 (since 4e59f4e): only a native binary; a #! launcher (npm's wrapper) is refused
        assert "def _native_agent_binary(agent_name: str, executable: Path) -> Path:" in adapter
        assert "is a script launcher, which cannot" in adapter
        runtime = (copying[0].parent / "runtime.py").read_text()
        assert 'self._copies[PurePosixPath("/usr/local/bin") / launcher] = binary' in runtime
    text = (DOCKERFILE.read_text() + BUILD_PY.read_text() + json.dumps(BOOT["apt"])).lower()
    for word in ("nodejs", "npm install", "node-v2", "@anthropic-ai/claude-code", "nodesource", "/opt/node"):
        assert word not in text, word
    assert not [p for p in BOOT["apt"]["packages"] if p.startswith(("node", "npm"))]


# == locks ===================================================================


def lock_items(name):
    return build.requirement_lines(ENV / "locks" / name)


def test_nel_judge_lock():
    items = lock_items("nel-judge.txt")
    names = [i["name"] for i in items]
    assert len(names) == len(set(names)) == 151
    assert "nemo-evaluator" not in names
    by = {i["name"]: i for i in items}
    assert by["harbor"]["url"] == SOURCES["harbor"]["url"] and by["harbor"]["sha256"] == SOURCES["harbor"]["sha256"]
    # DESIGN_v3 B17: the Judge side litellm resolved at T and locked by hash
    assert by["litellm"]["version"] == "1.93.0"
    assert by["boto3"]["version"] == "1.43.0"
    tags = set(build.target_tags())
    for item in items:
        assert item["filename"].endswith(".whl"), item
        assert build.wheel_tag_set(item["filename"]) & tags, item["filename"]
    text = (ENV / "locks" / "nel-judge.txt").read_text()
    assert "--exclude-newer 2026-07-22T13:16:11Z" in text
    # NeMo Evaluator's stats extra: headline_score_metrics imports scipy for
    # the sample level interval whenever repeats are above 1
    assert SOURCES["nel"]["extras"] == ["harbor", "stats"]
    assert "# for: nemo-evaluator[harbor,stats] at " + SOURCES["nel"]["commit"] in text
    assert by["scipy"]["version"] == "1.18.0" and by["numpy"]["version"] == "2.5.1"


def test_flash_serve_lock():
    items = lock_items("flash-serve.txt")
    by = {i["name"]: i for i in items}
    assert len(by) == len(items)
    assert by["sglang"]["version"] == "0.5.21" and by["torch"]["version"] == "2.13.0"
    override = BOOT["flash_serve"]["wheel_overrides"]["cuda-tile"]
    assert (by["cuda-tile"]["url"], by["cuda-tile"]["sha256"]) == (override["url"], override["sha256"])
    tags = set(build.target_tags())
    for item in items:
        assert item["filename"].endswith(".whl") and build.wheel_tag_set(item["filename"]) & tags, item


def test_judge_serve_lock():
    rows = build.parse_judge_serve_lock(ENV / "locks" / "judge-serve.txt")
    text = (ENV / "locks" / "judge-serve.txt").read_text()
    serve = SOURCES["images"]["serve_base"]
    assert f"# image: {serve['ref']}" in text and f"# amd64_digest: {serve['amd64_digest']}" in text
    vllm = [r for r in rows if r["name"] == "vllm"]
    assert [r["version"] for r in vllm] == ["0.26.0"]
    assert all(r["site"].startswith("/usr/") for r in rows)
    assert len({(r["name"], r["site"]) for r in rows}) == len(rows)


# == build.py units ==========================================================


def test_target_tags_order():
    tags = build.target_tags()
    assert tags[0] == "cp312-cp312-manylinux_2_35_x86_64"
    assert "cp312-cp312-manylinux_2_36_x86_64" not in tags and "py3-none-any" in tags
    assert tags.index("cp312-cp312-manylinux2014_x86_64") < tags.index("cp312-abi3-manylinux_2_35_x86_64")
    assert tags.index("cp312-abi3-manylinux_2_17_x86_64") < tags.index("py3-none-any")


def test_best_file_picks_the_most_specific_wheel():
    files = [{"filename": n, "url": "https://x/" + n, "sha256": "0" * 64} for n in (
        "pkg-1.0.tar.gz", "pkg-1.0-py3-none-any.whl", "pkg-1.0-cp312-cp312-manylinux_2_28_x86_64.whl",
        "pkg-1.0-cp312-cp312-manylinux_2_39_x86_64.whl", "pkg-1.0-cp313-cp313-manylinux_2_28_x86_64.whl",
        "pkg-1.0-cp312-cp312-musllinux_1_2_x86_64.whl")]
    assert build.best_file(files, build.target_tags())["filename"] == "pkg-1.0-cp312-cp312-manylinux_2_28_x86_64.whl"
    assert build.best_file(files[:1], build.target_tags())["filename"] == "pkg-1.0.tar.gz"
    assert build.best_file(files[4:], build.target_tags()) is None


def test_requirement_lines_parse_and_refuse(tmp_path):
    good = tmp_path / "ok.txt"
    good.write_text("# c\n\nfoo @ https://h/p/foo-1.2-py3-none-any.whl --hash=sha256:" + "a" * 64 + "\n")
    assert build.requirement_lines(good) == [{"name": "foo", "url": "https://h/p/foo-1.2-py3-none-any.whl",
                                              "sha256": "a" * 64, "filename": "foo-1.2-py3-none-any.whl",
                                              "version": "1.2"}]
    # an index that percent encodes a local version's plus (the PyTorch index): the installed spelling
    encoded = tmp_path / "encoded.txt"
    url = "https://h/whl/cu130/torch-2.11.0%2Bcu130-cp312-cp312-manylinux_2_28_x86_64.whl"
    encoded.write_text(f"torch @ {url} --hash=sha256:" + "b" * 64 + "\n")
    (item,) = build.requirement_lines(encoded)
    assert item["url"] == url and item["version"] == "2.11.0+cu130"
    assert item["filename"] == "torch-2.11.0+cu130-cp312-cp312-manylinux_2_28_x86_64.whl"
    for line in ("foo==1.2", "foo @ http://h/foo-1.2-py3-none-any.whl --hash=sha256:" + "a" * 64,
                 "foo @ https://h/foo-1.2-py3-none-any.whl --hash=sha256:" + "a" * 63):
        bad = tmp_path / "bad.txt"
        bad.write_text(line + "\n")
        with pytest.raises(build.BuildError):
            build.requirement_lines(bad)


def test_judge_serve_lock_round_trip(tmp_path):
    rows = [{"name": "vLLM", "version": "0.26.0", "record_sha256": "b" * 64, "site": "/usr/local/lib/python3.12/dist-packages"},
            {"name": "pip", "version": "25.3", "record_sha256": "", "site": "/usr/lib/python3/dist-packages"}]
    path = tmp_path / "j.txt"
    path.write_text(build.judge_serve_lock_text(rows, {"image": "x@sha256:" + "c" * 64}))
    back = build.parse_judge_serve_lock(path)
    assert [(r["name"], r["record_sha256"]) for r in back] == [("vllm", "b" * 64), ("pip", "")]


def test_judge_serve_step_refuses_another_base(tmp_path, monkeypatch):
    rows = [{"name": "vllm", "version": "0.26.0", "record_sha256": "b" * 64, "site": "/usr/local/lib/python3.12/dist-packages"}]
    locks = tmp_path / "locks"
    locks.mkdir()
    (locks / "judge-serve.txt").write_text(build.judge_serve_lock_text(rows, {}))
    monkeypatch.setattr(build, "locks_dir", lambda: locks)
    monkeypatch.setattr(build, "VENVS", tmp_path / "venvs")
    monkeypatch.setattr(build, "image_distributions", lambda python=None: [dict(rows[0], record_sha256="d" * 64)])
    with pytest.raises(build.BuildError, match="differ"):
        build.step_judge_serve(None)
    monkeypatch.setattr(build, "image_distributions", lambda python=None: [dict(rows[0], name="vLLM")])
    assert build.step_judge_serve(None) == 0
    link = tmp_path / "venvs" / "judge-serve" / "bin" / "python"
    assert os.readlink(link) == "/usr/bin/python3.12"


def _tree(root: Path):
    (root / "usr/lib/x86_64-linux-gnu").mkdir(parents=True)
    (root / "usr/local/lib/python3.12/dist-packages").mkdir(parents=True)
    (root / "etc").mkdir()
    (root / "usr/lib/x86_64-linux-gnu/libfoo.so.1").write_bytes(b"foo")
    (root / "usr/local/lib/python3.12/dist-packages/vllm.py").write_text("x = 1\n")
    (root / "etc/ld.so.cache").write_bytes(b"cache")
    (root / "usr/lib/x86_64-linux-gnu/libfoo.so").symlink_to("libfoo.so.1")
    (root / "skip").mkdir()
    (root / "skip/big").write_bytes(b"ignored")


def _rel(manifest: dict, root: Path) -> dict:
    return {p[len(str(root)):]: e for p, e in manifest.items()}


def test_walk_and_guard_compare(tmp_path):
    root = tmp_path / "r"
    _tree(root)
    before = _rel(build.walk_image(str(root), (str(root / "skip"),)), root)
    assert "/skip" not in before and before["/usr/lib/x86_64-linux-gnu/libfoo.so"][0] == "link"
    assert before["/usr/lib/x86_64-linux-gnu/libfoo.so.1"][3] == hashlib.sha256(b"foo").hexdigest()
    (root / "etc/ld.so.cache").write_bytes(b"new cache")  # allowed change
    (root / "usr/lib/x86_64-linux-gnu/libbar.so.2").write_bytes(b"bar")  # reported addition
    after = _rel(build.walk_image(str(root), (str(root / "skip"),)), root)
    report = build.compare_manifests(before, after)
    assert not report["ok"] and report["allowed_changes"] == 1  # a library nobody expects
    assert report["added_libraries"] == report["unexpected_libraries"] == ["/usr/lib/x86_64-linux-gnu/libbar.so.2"]
    report = build.compare_manifests(before, after, expected_libraries={"/usr/lib/x86_64-linux-gnu/libbar.so.2": "libbar2"})
    assert report["ok"] and report["allowed_changes"] == 1
    assert report["added_libraries"] == ["/usr/lib/x86_64-linux-gnu/libbar.so.2"]
    assert report["expected_libraries"] == {"/usr/lib/x86_64-linux-gnu/libbar.so.2": "libbar2"}
    assert report["unexpected_libraries"] == []
    (root / "usr/local/lib/python3.12/dist-packages/extra.py").write_text("")  # protected addition
    (root / "usr/lib/x86_64-linux-gnu/libfoo.so.1").write_bytes(b"changed")  # base file changed
    after = _rel(build.walk_image(str(root), (str(root / "skip"),)), root)
    report = build.compare_manifests(before, after)
    assert not report["ok"]
    assert report["changed"] == ["/usr/lib/x86_64-linux-gnu/libfoo.so.1"]
    assert report["added_protected"] == ["/usr/local/lib/python3.12/dist-packages/extra.py"]
    os.unlink(root / "usr/lib/x86_64-linux-gnu/libfoo.so")
    report = build.compare_manifests(before, _rel(build.walk_image(str(root), (str(root / "skip"),)), root))
    assert "/usr/lib/x86_64-linux-gnu/libfoo.so" in report["removed"]


# The library paths of the v2 image build's guard.json and of the v3 stage build 418311's guard log
# (2026-11-05), the same eight; the .deb files of the snapshot's librdmacm1 and librdmacm-dev 39.0-1
# and libpopt0 1.18-3build1 hold exactly these library entries.
GUARD_418311_LIBRARIES = {
    "/usr/lib/x86_64-linux-gnu/libpopt.so.0", "/usr/lib/x86_64-linux-gnu/libpopt.so.0.0.1",
    "/usr/lib/x86_64-linux-gnu/librdmacm.so", "/usr/lib/x86_64-linux-gnu/librdmacm.so.1",
    "/usr/lib/x86_64-linux-gnu/librdmacm.so.1.3.39.0", "/usr/lib/x86_64-linux-gnu/rsocket/librspreload.so",
    "/usr/lib/x86_64-linux-gnu/rsocket/librspreload.so.1", "/usr/lib/x86_64-linux-gnu/rsocket/librspreload.so.1.0.0"}
APT_418311_ADDED = {"git-man:all": "1:2.34.1-1ubuntu1.17", "git:amd64": "1:2.34.1-1ubuntu1.17",
                    "liberror-perl:all": "0.17029-1", "libpopt0:amd64": "1.18-3build1", "librdmacm-dev:amd64": "39.0-1",
                    "librdmacm1:amd64": "39.0-1", "pkg-config:amd64": "0.29.2-1ubuntu3",
                    "rsync:amd64": "3.2.7-0ubuntu0.22.04.7", "unzip:amd64": "6.0-26ubuntu3.2"}


def test_expected_libraries_are_the_apt_packages_libraries():
    assert set(build.EXPECTED_LIBRARIES) == GUARD_418311_LIBRARIES
    assert set(build.EXPECTED_LIBRARIES.values()) == set(build.EXPECTED_LIBRARY_PACKAGES)
    added = {name.split(":")[0] for name in APT_418311_ADDED}
    assert set(build.EXPECTED_LIBRARY_PACKAGES) <= added
    reasons = build.EXPECTED_LIBRARY_PACKAGES
    assert "librdmacm-dev" in BOOT["apt"]["packages"] and "rsync" in BOOT["apt"]["packages"]
    assert "librdmacm-dev" in reasons["librdmacm1"] and "rsync" in reasons["libpopt0"]
    assert "LD_PRELOAD" in reasons["librdmacm1"]
    # The paths were read from this snapshot's packages: another snapshot or package list needs them
    # read again (apt-get install --no-install-recommends of the list, then the .deb files' entries).
    assert BOOT["apt"]["snapshot"] == "20260725T023832Z"
    assert BOOT["apt"]["packages"] == ["git", "pkg-config", "librdmacm-dev", "unzip", "rsync"]
    for path in build.EXPECTED_LIBRARIES:  # all are where the guard looks for libraries
        assert re.search(r"/lib[^/]*\.so(\.[0-9]+)*$", path) and path.startswith("/usr/lib/x86_64-linux-gnu/")


def test_guard_accepts_exactly_the_libraries_of_the_added_packages(tmp_path):
    before = {"/usr": ["dir", 0o755, 0, ""], "/usr/lib/x86_64-linux-gnu": ["dir", 0o755, 0, ""]}
    after = dict(before)
    after.update({p: ["file", 0o644, 1, "x"] for p in GUARD_418311_LIBRARIES})
    after["/usr/lib/x86_64-linux-gnu/rsocket"] = ["dir", 0o755, 0, ""]
    record = tmp_path / "apt.json"
    record.write_text(json.dumps({"added": APT_418311_ADDED}))
    expected = build.expected_library_additions(record)
    assert expected == build.EXPECTED_LIBRARIES
    report = build.compare_manifests(before, after, expected_libraries=expected)
    assert report["ok"] and report["unexpected_libraries"] == [] and set(report["expected_libraries"]) == GUARD_418311_LIBRARIES
    # one library more, from anywhere, fails the guard
    after["/usr/lib/x86_64-linux-gnu/libnew.so.1"] = ["file", 0o644, 1, "x"]
    report = build.compare_manifests(before, after, expected_libraries=expected)
    assert not report["ok"] and report["unexpected_libraries"] == ["/usr/lib/x86_64-linux-gnu/libnew.so.1"]
    # a package the apt step did not add brings no accepted library
    record.write_text(json.dumps({"added": {k: v for k, v in APT_418311_ADDED.items() if not k.startswith("libpopt0")}}))
    del after["/usr/lib/x86_64-linux-gnu/libnew.so.1"]
    report = build.compare_manifests(before, after, expected_libraries=build.expected_library_additions(record))
    assert not report["ok"] and report["unexpected_libraries"] == sorted(
        p for p in GUARD_418311_LIBRARIES if "libpopt" in p)
    assert build.expected_library_additions(tmp_path / "absent.json") == {}


def test_step_guard_refuses_unexpected_libraries_and_reports_the_expected(tmp_path, monkeypatch, capsys):
    pristine = {"/usr": ["dir", 0o755, 0, ""], "/usr/lib/x86_64-linux-gnu": ["dir", 0o755, 0, ""]}
    monkeypatch.setattr(build, "IMAGE_RECORD", tmp_path)
    build.write_json(tmp_path / "pristine.json.gz", {"format": 1, "entries": pristine}, compress=True)
    (tmp_path / "apt.json").write_text(json.dumps({"added": APT_418311_ADDED}))
    now = dict(pristine, **{p: ["file", 0o644, 1, "x"] for p in GUARD_418311_LIBRARIES})
    monkeypatch.setattr(build, "walk_image", lambda *a, **k: now)
    monkeypatch.delenv(build.GUARD_REPORT_ENV, raising=False)
    monkeypatch.delenv(build.STAGE_BUILD_ENV, raising=False)
    assert build.step_guard(None) == 0
    err = capsys.readouterr().err
    assert "guard: ok=True" in err and "unexpected_libraries=0" in err
    assert "guard: added_libraries /usr/lib/x86_64-linux-gnu/libpopt.so.0 (expected: libpopt0)" in err
    assert json.loads((tmp_path / "guard.json").read_text())["ok"]
    now["/usr/local/lib/libextra.so"] = ["file", 0o644, 1, "x"]
    with pytest.raises(build.BuildError, match="unexpected_libraries.*libextra"):
        build.step_guard(None)
    monkeypatch.setenv(build.GUARD_REPORT_ENV, "1")
    monkeypatch.setenv(build.STAGE_BUILD_ENV, "1")
    assert build.step_guard(None) == 0
    assert "guard: unexpected_libraries /usr/local/lib/libextra.so" in capsys.readouterr().err


def test_walk_skips_staged_copies(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    (root / "a").write_text("1")
    found = build.walk_image(str(root), ())
    assert str(root / "a") in found
    assert build._excluded("/.d153-files-3-0", ()) and build._excluded("/proc/1", ("/proc",))
    assert not build._excluded("/procfs", ("/proc",))


def test_tree_digest_equals_integrity_authority_digest(tmp_path):
    integrity = _load("d153_wp10_integrity", ROOT / "tests" / "integrity.py")
    root = tmp_path / "t"
    (root / "a/b").mkdir(parents=True)
    (root / "a/b/f").write_text("x")
    (root / "l").symlink_to("a/b/f")
    assert build.tree_digest(root) == integrity.tree_digest(root)


def test_tree_files_digest_ignores_packing(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    for root in (one, two):
        (root / "src").mkdir(parents=True)
        (root / "src/m.py").write_text("print(1)\n")
    os.utime(two / "src/m.py", (1, 1))
    assert build.tree_files_digest(one) == build.tree_files_digest(two)
    (two / "src/m.py").chmod(0o755)
    assert build.tree_files_digest(one) != build.tree_files_digest(two)


class _Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):  # quiet
        pass


@pytest.fixture()
def http_root(tmp_path):
    root = tmp_path / "srv"
    root.mkdir()
    handler = lambda *a, **k: _Handler(*a, directory=str(root), **k)  # noqa: E731
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield root, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_download_checks_pins(http_root, tmp_path):
    root, base = http_root
    (root / "f.bin").write_bytes(b"payload")
    digest = hashlib.sha256(b"payload").hexdigest()
    target = build.download(f"{base}/f.bin", tmp_path / "out" / "f.bin", sha256=digest, size=7)
    assert target.read_bytes() == b"payload"
    with pytest.raises(build.BuildError, match="sha256"):
        build.download(f"{base}/f.bin", tmp_path / "out" / "g.bin", sha256="0" * 64, attempts=1)
    with pytest.raises(build.BuildError, match="size"):
        build.download(f"{base}/f.bin", tmp_path / "out" / "h.bin", size=8, attempts=1)
    # a recorded 404 response is accepted only with its recorded status
    body = build.download(f"{base}/missing", tmp_path / "out" / "m", status=404, attempts=1)
    assert body.is_file()
    with pytest.raises(build.BuildError, match="status 404"):
        build.download(f"{base}/missing", tmp_path / "out" / "n", attempts=1)
    assert not list((tmp_path / "out").glob("*.part"))


def test_bootstrap_step_extracts_the_pinned_uv(http_root, tmp_path, monkeypatch):
    import zipfile

    root, base = http_root
    script = "#!/bin/sh\necho 'uv 0.9.26 (test)'\n"
    with zipfile.ZipFile(root / "uv.whl", "w") as archive:
        for version in ("0.9.26", "0.9.27"):
            archive.writestr(f"uv-{version}.data/scripts/uv", script)
            archive.writestr(f"uv-{version}.data/scripts/uvx", script)
    digest = sha256(root / "uv.whl")
    monkeypatch.setattr(build, "SCRATCH", tmp_path / "scratch")
    monkeypatch.setattr(build, "BOOTSTRAP", tmp_path / "bootstrap")
    monkeypatch.setattr(build, "UV", tmp_path / "bootstrap" / "bin" / "uv")
    monkeypatch.setattr(build, "load_bootstrap", lambda path=None: {"bootstrap": {
        "uv_version": "0.9.26", "wheels": [{"name": "uv", "url": f"{base}/uv.whl", "sha256": digest}]}})
    assert build.step_bootstrap(None) == 0
    assert os.access(tmp_path / "bootstrap" / "bin" / "uv", os.X_OK)
    monkeypatch.setattr(build, "load_bootstrap", lambda path=None: {"bootstrap": {
        "uv_version": "0.9.27", "wheels": [{"name": "uv", "url": f"{base}/uv.whl", "sha256": digest}]}})
    with pytest.raises(build.BuildError, match="pinned 0.9.27"):
        build.step_bootstrap(None)


def test_layers_step(http_root, tmp_path, monkeypatch):
    root, base = http_root
    (root / "uv.tgz").write_bytes(b"uv")
    l_agent = b"layer"
    doc = {"lock_sha256": "", "layers": [
        {"id": "l_task_std", "artifacts": [{"name": "uv-0/uv.tgz", "sha256": hashlib.sha256(b"uv").hexdigest(),
                                            "size": 2, "url": f"{base}/uv.tgz"}]},
        {"id": "l_agent", "artifacts": [{"name": "l_agent.tar.gz", "sha256": hashlib.sha256(l_agent).hexdigest(),
                                         "size": 5, "url": None}]}]}
    locks = tmp_path / "locks"
    locks.mkdir()
    (locks / "oh-runtime.lock").write_text("{}")
    doc["lock_sha256"] = sha256(locks / "oh-runtime.lock")
    layers_dir = tmp_path / "layers"
    layers_dir.mkdir()
    (layers_dir / "layers.json").write_text(json.dumps(doc))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "l_agent.tar.gz").write_bytes(b"other")
    pins = {"layers": {"layers_json_sha256": sha256(layers_dir / "layers.json"),
                       "oh_runtime_lock_sha256": doc["lock_sha256"], "l_agent_sha256": hashlib.sha256(l_agent).hexdigest()}}
    monkeypatch.setattr(build, "LAYERS_DIR", layers_dir)
    monkeypatch.setattr(build, "SCRATCH", scratch)
    monkeypatch.setattr(build, "locks_dir", lambda: locks)
    monkeypatch.setattr(build, "load_sources", lambda path=None: pins)
    with pytest.raises(build.BuildError, match="build stage"):
        build.step_layers(None)
    (scratch / "l_agent.tar.gz").write_bytes(l_agent)
    assert build.step_layers(None) == 0
    assert (layers_dir / "uv-0/uv.tgz").read_bytes() == b"uv" and (layers_dir / "l_agent.tar.gz").read_bytes() == l_agent


def test_mirror_step(http_root, tmp_path, monkeypatch):
    root, base = http_root
    sys.path.insert(0, str(ENV / "tools"))
    real = build.import_d153nel("pymirror")
    (root / "w.whl").write_bytes(b"wheel")
    (root / "gh").mkdir()
    (root / "gh/req.txt").write_bytes(b"not found")
    lock = {"format": 1, "kind": "d153-verify-mirror-lock", "cutoff": "2026-07-22T13:16:11Z", "ghraw": {},
            "python_downloads": {}, "instances": {"a__b-1": {"files": ["w-1.0-py3-none-any.whl"]}},
            "files": {"w-1.0-py3-none-any.whl": {"project": "w", "sha256": hashlib.sha256(b"wheel").hexdigest(),
                                                 "size": 5, "url": f"{base}/w.whl"}}}
    locks = tmp_path / "locks"
    locks.mkdir()
    (locks / "verify-mirror.lock").write_text(json.dumps(lock))
    mirror_dir = tmp_path / "mirror"

    class FakeMirror:
        LOCK_NAME = real.LOCK_NAME
        check_lock = staticmethod(real.check_lock)

        @staticmethod
        def ghraw_relpath(url):
            return real.ghraw_relpath(url)

    monkeypatch.setattr(build, "MIRROR_DIR", mirror_dir)
    monkeypatch.setattr(build, "locks_dir", lambda: locks)
    monkeypatch.setattr(build, "import_d153nel", lambda name: FakeMirror)
    monkeypatch.setattr(build, "load_sources", lambda path=None: {"mirror": {
        "lock_sha256": sha256(locks / "verify-mirror.lock"), "files": 1, "bytes": 5}})
    assert build.step_mirror(None) == 0
    assert (mirror_dir / "files/w-1.0-py3-none-any.whl").read_bytes() == b"wheel"
    assert (mirror_dir / "verify-mirror.lock").read_bytes() == (locks / "verify-mirror.lock").read_bytes()
    monkeypatch.setattr(build, "load_sources", lambda path=None: {"mirror": {"lock_sha256": "0" * 64}})
    with pytest.raises(build.BuildError, match="differs from sources.json"):
        build.step_mirror(None)


def test_authority_manifest(tmp_path, monkeypatch):
    tree = tmp_path / "opt" / "task-tools"
    tree.mkdir(parents=True)
    (tree / "f").write_text("x")
    lock = tmp_path / "opt" / "locks" / "cuda-foundation.txt"
    lock.parent.mkdir(parents=True)
    lock.write_text("torch==2.13.0\n")
    monkeypatch.setattr(build, "AUTHORITY_TREES", (str(tree), str(tmp_path / "missing")))
    monkeypatch.setattr(build, "AUTHORITY_REQUIRED", (str(tmp_path / "none.sqlite"),))
    monkeypatch.setattr(build, "JUDGE_AUTHORITY_FILES", (str(lock), str(tmp_path / "gone.txt")))
    with pytest.raises(build.BuildError, match="missing"):
        build.authority_manifest()
    manifest = build.authority_manifest(partial=True)
    assert manifest["format"] == 2 and manifest["trees"] == {str(tree): build.tree_digest(tree)}
    assert manifest["files"] == {str(lock): sha256(lock)}  # the Judge's merge stack lock, file by file
    assert {str(tmp_path / "missing"), str(tmp_path / "gone.txt")} <= set(manifest["partial"])


def _evaluator():
    return _load("d153_wp10_evaluator", ROOT / "tests" / "evaluator.py")


def test_authority_trees_cover_the_judge_inputs_and_not_the_mount_point():
    trees = build.AUTHORITY_TREES
    for path in ("/opt/venvs/nel", "/opt/venvs/judge-serve", "/opt/d153", "/opt/task-tools", "/opt/locks"):
        assert path in trees
    assert not [t for t in trees if str(build.FLASH_MOUNT).startswith(t + "/") or t.startswith("/opt/assets/teachers")]
    assert build.AUTHORITY_REQUIRED == ("/opt/assets/source-index.sqlite", "/opt/assets/pool-report.json")
    # The Judge view the protocol identity covers (tests/evaluator.py) is recorded by the build.
    evaluator = _module_constants(ROOT / "tests" / "evaluator.py",
                                  {"JUDGE_AUTHORITY_TREES", "JUDGE_AUTHORITY_FILES", "JUDGE_AUTHORITY_PREFIXES"})
    assert evaluator["JUDGE_AUTHORITY_TREES"] == build.JUDGE_AUTHORITY_TREES
    assert evaluator["JUDGE_AUTHORITY_FILES"] == build.JUDGE_AUTHORITY_FILES
    assert set(build.JUDGE_AUTHORITY_TREES) <= set(trees) and len(set(trees)) == len(trees)
    assert evaluator["JUDGE_AUTHORITY_PREFIXES"] == ("/opt/assets/lightning/",)
    # No Judge tree holds a Work tool, a Work lock, the web replays or the Work venvs.
    for judge in build.JUDGE_AUTHORITY_TREES:
        for work in ("/opt/task-tools", "/opt/locks", str(build.WEB_REPLAY), "/opt/venvs/train", "/opt/venvs/serve",
                     "/opt/venvs/flash-serve", "/opt/venvs/data", "/opt/venvs/gym", "/opt/assets/dev"):
            assert not (work == judge or work.startswith(judge + "/") or judge.startswith(work + "/")), (judge, work)
    assert str(build.JUDGE_ENV_ROOT) in build.JUDGE_AUTHORITY_TREES
    assert str(build.LAYERS_DIR) in build.JUDGE_AUTHORITY_TREES and str(build.MIRROR_DIR) in build.JUDGE_AUTHORITY_TREES


def _copied_image(context: Path, root: Path) -> Path:
    """The task stage's COPY lines applied to ``context`` (no build steps)."""
    stage_file = root.parent / (root.name + "-l_agent.tar.gz")
    stage_file.write_bytes(b"layer")
    _docker_copy(STAGES[1]["ops"], context, root, {"l-agent:/d153build/out/l_agent.tar.gz": str(stage_file)})
    return root


def _views(root: Path) -> tuple[dict, dict]:
    """Digests of the copied image's Judge trees and files, and of its Work trees."""
    def at(path):
        return root / path.lstrip("/")

    judge = {t: build.tree_digest(at(t)) for t in build.JUDGE_AUTHORITY_TREES if at(t).is_dir()}
    judge.update({f: sha256(at(f)) for f in build.JUDGE_AUTHORITY_FILES})
    work = {t: build.tree_digest(at(t)) for t in ("/opt/task-tools", "/opt/locks", "/opt/d153")}
    return judge, work


def test_work_side_edits_keep_the_judge_view_of_the_image(tmp_path, repo_context):
    """The iteration principle (decision 17): the evaluation stays fixed while
    the Work side is tuned. The task stage's COPY lines are applied to the
    repository's build context and to a copy with Work side edits (dev.py,
    egress.py, a Work lock, a web replay, Work's dev rows): every Judge tree
    and file of the image keeps its digest, so the Judge view of the new
    authority and the protocol identity stay, while the Work trees change. A
    Judge side edit (a Judge lock, the merge stack lock) changes the Judge view."""
    base_judge, base_work = _views(_copied_image(repo_context, tmp_path / "base"))
    assert {"/opt/d153/environment", "/opt/d153/layers", "/opt/locks/cuda-foundation.txt"} <= set(base_judge)

    def edited(name, edits):
        context = tmp_path / ("ctx-" + name)
        shutil.copytree(repo_context, context, symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
        for rel, text in edits.items():
            path = context / rel
            path.write_text(path.read_text() + text)
        return _views(_copied_image(context, tmp_path / ("img-" + name)))

    replay = sorted((ENV / build.WEB_REPLAY_CONTEXT).glob("sphinx-doc__*.json"))
    work_edits = {"tools/dev.py": "\n# a Work tool refinement\n", "tools/egress.py": "\n# another\n",
                  "locks/flash-serve.txt": "\n", "dev.jsonl": ""}
    if replay:
        work_edits[f"{build.WEB_REPLAY_CONTEXT}/{replay[0].name}"] = " "
    judge, work = edited("work", work_edits)
    assert judge == base_judge
    assert work["/opt/task-tools"] != base_work["/opt/task-tools"] and work["/opt/locks"] != base_work["/opt/locks"]
    judge, _ = edited("judge-lock", {"locks/nel-judge.txt": "\n"})
    assert judge["/opt/d153/environment"] != base_judge["/opt/d153/environment"]
    judge, _ = edited("merge-stack", {"locks/cuda-foundation.txt": "\n"})
    assert judge["/opt/locks/cuda-foundation.txt"] != base_judge["/opt/locks/cuda-foundation.txt"]


def test_sandbox_python_is_staged_as_the_pinned_archive(tmp_path, monkeypatch):
    """The work step keeps the sandbox CPython archive under /opt/d153/sandbox-python, by its pin (decision 38)."""
    got = []

    def fake_download(url, target, *, sha256=None, size=None, **_):
        got.append((url, target, sha256, size))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")
        return target

    monkeypatch.setattr(build, "download", fake_download)
    monkeypatch.setattr(build, "D153", tmp_path / "d153")
    pin = BOOT["sandbox_python"]
    target = build.stage_sandbox_python(pin)
    assert target == tmp_path / "d153" / "sandbox-python" / Path(pin["path"]).name
    assert got == [(pin["url"], target, pin["sha256"], pin["size"])] and stat.S_IMODE(target.stat().st_mode) == 0o644
    with pytest.raises(build.BuildError, match="not under /opt/d153/sandbox-python"):
        build.stage_sandbox_python({**pin, "path": "/opt/elsewhere/x.tar.gz"})
    assert "stage_sandbox_python(inputs[\"sandbox_python\"])" in BUILD_PY.read_text()


def test_d153_step(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    (tools / "d153nel").mkdir(parents=True)
    for name in ("validate-candidate", "convert-lightning"):
        (tools / name).write_text("#!/bin/sh\n")
    mount = tmp_path / "assets" / "teachers" / "GLM-5.3-Flash"
    (tools / "data-policy.json").write_text(json.dumps({"models": [{"staged": {"path": str(mount)}}]}))
    bindir = tmp_path / "usr-local-bin"
    bindir.mkdir()
    env_root = tmp_path / "d153" / "environment"
    pins = {}
    for rel in build.JUDGE_ENV_FILES:
        (env_root / rel).parent.mkdir(parents=True, exist_ok=True)
        (env_root / rel).write_text(rel)
        pins[rel] = sha256(env_root / rel)
    monkeypatch.setattr(build, "load_sources", lambda path=None: {
        "layers": {"layers_json_sha256": pins["runtime/layers.json"]},
        "mirror": {"lock_sha256": pins["locks/verify-mirror.lock"]},
        "locks": {"judge-serve.txt": pins["locks/judge-serve.txt"], "nel-judge.txt": pins["locks/nel-judge.txt"]}})
    monkeypatch.setattr(build, "JUDGE_ENV_ROOT", env_root)
    monkeypatch.setattr(build, "HERE", tools)
    monkeypatch.setattr(build, "D153", tmp_path / "d153")
    monkeypatch.setattr(build, "FLASH_MOUNT", mount)
    run_record = tmp_path / "run" / "d153-judge"
    monkeypatch.setattr(build, "JUDGE_RUN_RECORD", run_record)
    gates = tmp_path / "assets" / "d153-v3-gates"
    monkeypatch.setattr(build, "V3_GATES_MOUNT", gates)
    replay = tmp_path / "d153" / "web-replay"
    replay.mkdir(parents=True)
    (replay / "index.json").write_text("{}")
    monkeypatch.setattr(build, "WEB_REPLAY", replay)
    monkeypatch.setattr(build, "IMAGE_RECORD", tmp_path / "record")
    monkeypatch.setattr(build, "COPY_ROOTS", (tools, env_root))
    monkeypatch.setattr(build, "import_d153nel", lambda name: object())  # no index format known here
    real_path = build.Path

    def fake_path(*parts):
        if parts and parts[0] == "/usr/local/bin":
            return real_path(bindir, *parts[1:])
        return real_path(*parts)

    monkeypatch.setattr(build, "Path", fake_path)
    assert build.step_d153(None) == 0
    assert mount.is_dir() and not list(mount.iterdir())
    # the Judge's run record bind target: an empty directory
    assert run_record.is_dir() and not run_record.is_symlink() and not list(run_record.iterdir())
    assert stat.S_IMODE(os.lstat(run_record).st_mode) == 0o755
    # the version 3 launch guard's bind target: an empty directory too
    assert gates.is_dir() and not gates.is_symlink() and not list(gates.iterdir())
    assert stat.S_IMODE(os.lstat(gates).st_mode) == 0o755
    assert build.step_d153(None) == 0  # a second run keeps it as it is
    assert stat.S_IMODE(os.lstat(run_record).st_mode) == 0o755 and not list(run_record.iterdir())
    assert os.readlink(tmp_path / "d153" / "nel" / "d153nel") == str(tools / "d153nel")
    record = json.loads((tmp_path / "record" / "web-replay.json").read_text())
    assert record == {"present": True, "files": {"index.json": sha256(replay / "index.json")}, "index_checked": None}
    (tools / "d153nel" / "__pycache__").mkdir()
    with pytest.raises(build.BuildError, match="bytecode was copied"):
        build.step_d153(None)
    (tools / "d153nel" / "__pycache__").rmdir()
    (mount / "x").write_text("baked")
    with pytest.raises(build.BuildError, match="empty mount point"):
        build.step_d153(None)
    (mount / "x").unlink()
    # the protocol environment files: a changed copy or a link is refused
    lock = env_root / "locks" / "nel-judge.txt"
    lock.write_text("changed")
    with pytest.raises(build.BuildError, match="differs from its pin"):
        build.step_d153(None)
    lock.unlink()
    lock.symlink_to(env_root / "locks" / "judge-serve.txt")
    with pytest.raises(build.BuildError, match="regular file"):
        build.step_d153(None)


def _module_constants(path: Path, names) -> dict:
    """Literal module level constants of a Python file, read without importing it."""
    found = {}
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id in names:
            value = node.value
            if isinstance(value, ast.Call) and getattr(value.func, "id", "") == "Path" and len(value.args) == 1:
                value = value.args[0]
            found[node.targets[0].id] = ast.literal_eval(value)
    return found


def test_judge_protocol_environment_files_are_copied_into_the_image(tmp_path):
    """tests/evaluator.py reads the environment files of the protocol identity
    below /opt/d153/environment inside the image (no repository there); the
    task stage must place each one there as a regular file equal to the repo's."""
    assert build.JUDGE_ENV_ROOT == build.D153 / "environment" == Path("/opt/d153/environment")
    evaluator = _module_constants(ROOT / "tests" / "evaluator.py", {"JUDGE_ENV_ROOT", "PROTOCOL_ENV_FILES"})
    if evaluator:  # the Judge side names the same root and files
        assert evaluator == {"JUDGE_ENV_ROOT": str(build.JUDGE_ENV_ROOT),
                             "PROTOCOL_ENV_FILES": tuple(build.JUDGE_ENV_FILES)}
    root = tmp_path / "image"
    files = {"l-agent:/d153build/out/l_agent.tar.gz": str(tmp_path / "l_agent.tar.gz")}
    (tmp_path / "l_agent.tar.gz").write_bytes(b"layer")
    _docker_copy(STAGES[1]["ops"], ENV, root, files)
    placed = root / str(build.JUDGE_ENV_ROOT).lstrip("/")
    for rel in build.JUDGE_ENV_FILES:
        path = placed / rel
        assert path.is_file() and not path.is_symlink(), rel
        assert path.read_bytes() == (ENV / rel).read_bytes(), rel
    build.check_judge_env(SOURCES, placed)
    assert set(build.judge_env_pins(SOURCES)) == set(build.JUDGE_ENV_FILES)


# == the baked data pool (build_assets.py) ====================================


class _FakeHub:
    """Stand in for Hugging Face: fixed rows per dataset, configuration and
    split; a delay per dataset changes which one finishes first."""

    def __init__(self, data, delays):
        self.data, self.delays, self.finished = data, delays, []

    def card_license(self, dataset, revision):
        return "cc-by-4.0"

    def notices(self, dataset, revision, notice_dir):
        notice_dir.mkdir(parents=True, exist_ok=True)
        (notice_dir / "README.md").write_text(dataset)

    def config_names(self, dataset, revision, cache):
        assert cache.is_dir() and cache.name == "hf-datasets"  # a cache of its own per dataset
        import time
        time.sleep(self.delays[dataset])
        return list(self.data[dataset])

    def splits(self, dataset, configuration, revision, cache):
        out = {split: iter(rows) for split, rows in self.data[dataset][configuration].items()}
        self.finished.append(dataset)
        return out.items()

    def size(self, dataset, revision):
        return len(json.dumps(self.data[dataset]))


def _pool_rows(tag, n):
    rows = [{"messages": [{"role": "user", "content": f"{tag} task {i}: add a helper"},
                          {"role": "assistant", "content": f"done {i}"}], "repo": f"octo/{tag.lower()}"}
            for i in range(n)]
    rows.append({"messages": [{"role": "user", "content": "fix it"}], "repo": "django/django"})  # screened
    rows.append({"messages": [{"role": "user", "content": "x"}], "generator": "gpt-4o"})  # denied generator
    return rows


def test_pool_build_in_parallel_equals_the_sequential_build(tmp_path, monkeypatch):
    """build_assets pools the baked datasets in parallel (one process per
    dataset); the merge follows the sources.json order, so every pool line,
    every source index row (with its rowid) and the report equal those of the
    sequential build, whichever dataset finishes first."""
    import concurrent.futures
    import sqlite3

    ba = _load("d153_wp10_build_assets", ENV / "tools" / "build_assets.py")
    root = tmp_path / "assets"
    monkeypatch.setattr(ba, "ASSETS", root)
    monkeypatch.setattr(ba, "TOOLS", ENV)  # data-policy.json for the report's policy digest
    policy = ba.load_policy(ENV / "data-policy.json")
    sources = {"datasets": {"Set-A": "1" * 40, "Set-B": "2" * 40, "Set-C": "3" * 40}}
    data = {"nvidia/Set-A": {"default": {"train": _pool_rows("A", 30)}},
            "nvidia/Set-B": {"v1": {"train": _pool_rows("B1", 5), "test": _pool_rows("B2", 4)},
                             "v2": {"train": _pool_rows("B3", 7)}},
            "nvidia/Set-C": {"default": {"train": _pool_rows("C", 12)}}}

    def sequential():  # the build before parallelism: dataset by dataset in the sources.json order
        root.mkdir()
        (root / "pool").mkdir()
        database = sqlite3.connect(root / "source-index.sqlite")
        database.execute(ba.TABLE)
        report = {"format": 1, "policy_sha256": sha256(ENV / "data-policy.json"), "datasets": {},
                  "benchmark_repo_rows": {}}
        screens, generators = ba.Screens(policy), ba.Generators(policy)
        for short, rev in sources["datasets"].items():
            dataset = "nvidia/" + short
            report["datasets"][dataset] = {"revision": rev, "configurations": {}}
            for configuration, splits in data[dataset].items():
                for split, rows in splits.items():
                    entry = ba.pool_split(dataset, rev, configuration, split, iter(rows), "cc-by-4.0",
                                          root / "notices" / short, screens, generators,
                                          root / "pool" / short / configuration / (split + ".jsonl"), database, report)
                    report["datasets"][dataset]["configurations"].setdefault(configuration, {})[split] = entry
                    database.commit()
        database.execute("VACUUM")
        database.close()
        (root / "pool-report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")

    def snapshot():
        files = {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
                 if p.is_file() and p.name != "source-index.sqlite" and "notices" not in p.parts}
        database = sqlite3.connect(root / "source-index.sqlite")
        rows = database.execute("SELECT rowid, * FROM rows ORDER BY rowid").fetchall()
        database.close()
        return files, rows

    sequential()
    expected = snapshot()
    shutil.rmtree(root)
    report = json.loads(expected[0]["pool-report.json"])
    assert report["benchmark_repo_rows"] == {"django/django": 5} and len(expected[1]) == 58
    orders, index_bytes = [], set()
    for jobs, delays in ((1, (0.0, 0.0, 0.0)), (3, (0.3, 0.15, 0.0)), (3, (0.0, 0.15, 0.3))):
        hub = _FakeHub(data, dict(zip(data, delays)))
        root.mkdir()
        got = ba.build_pool(sources, policy, hub=hub, jobs=jobs, work=tmp_path / "work",
                            executor=lambda n: concurrent.futures.ThreadPoolExecutor(n))
        assert snapshot() == expected, (jobs, delays)
        assert got == report and not (tmp_path / "work").exists()
        orders.append(list(dict.fromkeys(hub.finished)))
        index_bytes.add(sha256(root / "source-index.sqlite"))
        shutil.rmtree(root)
    assert orders[1] != orders[2]  # the parallel runs finished in different orders
    assert len(index_bytes) == 1  # and wrote the same source index, byte for byte
    executor = ba.process_executor(2)
    try:
        assert executor._mp_context.get_start_method() == "spawn" and executor._max_tasks_per_child == 1
    finally:
        executor.shutdown()


def test_pool_exclusions_gate_the_official_build(tmp_path):
    """Readiness C3: the official build needs a complete pool-excluded.json made
    with the repository's protected table (setup/gen_pool_exclusions.py); the
    static check warns about an incomplete list and refuses a stale one."""
    context = tmp_path / "environment"
    context.mkdir()
    table = tmp_path / "tests" / "assets" / "protected-shingles.bin"
    table.parent.mkdir(parents=True)
    table.write_bytes(b"table one")
    rows = sorted(hashlib.sha256(x).hexdigest() for x in (b"a", b"b"))

    def write(**values):
        data = {"format": 1, "complete": True, "rows": rows,
                "protected_table_sha256": hashlib.sha256(b"table one").hexdigest(), **values}
        (context / "pool-excluded.json").write_text(json.dumps(data))

    write()
    assert build.pool_exclusion_problems(context, complete=True) == ([], [])
    write(complete=False)
    assert build.pool_exclusion_problems(context, complete=False)[0] == []
    assert "incomplete" in build.pool_exclusion_problems(context, complete=False)[1][0]
    assert "incomplete" in build.pool_exclusion_problems(context, complete=True)[0][0]
    write(protected_table_sha256="0" * 64)
    assert "another protected table" in build.pool_exclusion_problems(context, complete=False)[0][0]
    write(rows=rows[::-1])
    assert "sorted unique" in build.pool_exclusion_problems(context, complete=False)[0][0]
    (context / "pool-excluded.json").unlink()
    assert "missing" in build.pool_exclusion_problems(context, complete=False)[0][0]
    # keyed to the benchmark part of the real table: a list made before a change of the task's own
    # documents stays valid, one with another benchmark part does not (readiness C3)
    shutil.copyfile(ROOT / "tests" / "assets" / "protected-shingles.bin", table)
    digest = build.protected_benchmark_sha256(table)
    write(protected_table_sha256="0" * 64, protected_benchmark_sha256=digest)
    assert build.pool_exclusion_problems(context, complete=True) == ([], [])
    write(protected_benchmark_sha256="1" * 64)
    assert "another protected table" in build.pool_exclusion_problems(context, complete=True)[0][0]
    # the committed list is format 1 and the Dockerfile copies it next to the policy
    assert build.pool_exclusion_problems(ENV, complete=False)[0] == []
    assert "pool-excluded.json /opt/task-tools/" in (ENV / "Dockerfile").read_text()


SNAPSHOT_URI = "https://snapshot.ubuntu.com/ubuntu/20260725T023832Z"
SNAPSHOT_LIST = "snapshot.ubuntu.com_ubuntu_20260725T023832Z_dists_"


def fake_apt(tmp_path, monkeypatch, sources, *, fetched=None, output="", returncode=0):
    """A fake call for the apt step: apt-get update writes the list files of the
    fetched (suite, index) pairs (all by default) and prints output."""
    calls = []

    def call(argv, **kw):
        argv = [str(a) for a in argv]
        calls.append(argv)
        if argv[0] == "apt-get" and argv[-1] == "update":
            lists = tmp_path / "lists"
            for source in sources:
                names = [("InRelease", f"{source['suite']}_InRelease")] + [
                    (f"{c}/binary-amd64/Packages", f"{source['suite']}_{c}_binary-amd64_Packages.lz4")
                    for c in source["components"]]
                for index, name in names:
                    if fetched is None or (source["suite"], index) in fetched:
                        (lists / (SNAPSHOT_LIST + name)).write_text("x")
            return subprocess.CompletedProcess(argv, returncode, output)
        return subprocess.CompletedProcess(argv, 0, "")

    monkeypatch.setattr(build, "call", call)
    monkeypatch.setattr(build, "apt_architecture", lambda: "amd64")
    monkeypatch.setattr(build, "APT_LISTS", tmp_path / "lists")
    return calls


def test_apt_list_names_are_apts_own():
    assert build.apt_list_name(SNAPSHOT_URI, "dists", "jammy-updates", "InRelease") == \
        SNAPSHOT_LIST + "jammy-updates_InRelease"
    assert build.apt_list_name(SNAPSHOT_URI + "/", "dists", "jammy", "main", "binary-amd64", "Packages") == \
        SNAPSHOT_LIST + "jammy_main_binary-amd64_Packages"
    # credentials and the scheme go; a port stays; apt quotes '_' and '~' (URItoFileName)
    assert build.apt_list_name("http://u:p@mirror.example:8080/a_b~c", "dists", "x", "Release") == \
        "mirror.example:8080_a%5fb%7ec_dists_x_Release"
    names = build.apt_indexes({"sources": [{"uri": SNAPSHOT_URI, "suite": "jammy", "components": ["main", "universe"]}]},
                              "amd64")
    assert [n["index"] for n in names] == ["InRelease", "main/binary-amd64/Packages", "universe/binary-amd64/Packages"]
    assert names[0]["names"] == [SNAPSHOT_LIST + "jammy_InRelease", SNAPSHOT_LIST + "jammy_Release"]


def test_apt_step_requests_only_missing_packages_and_refuses_changes(tmp_path, monkeypatch):
    states = [{"curl:amd64": "1", "libc6:amd64": "2.35"}, {"curl:amd64": "1", "libc6:amd64": "2.35", "git:amd64": "2"}]
    sources = [{"uri": SNAPSHOT_URI, "suite": "jammy", "components": ["main"]}]
    monkeypatch.setattr(build, "SCRATCH", tmp_path / "scratch")
    monkeypatch.setattr(build, "IMAGE_RECORD", tmp_path / "record")
    monkeypatch.setattr(build, "load_bootstrap", lambda path=None: {"apt": {
        "snapshot": "20260725T023832Z", "packages": ["curl", "git"], "locales": [], "sources": sources}})
    calls = fake_apt(tmp_path, monkeypatch, sources)
    monkeypatch.setattr(build, "dpkg_versions", lambda: states[0] if not calls or len(calls) < 4 else states[1])
    (tmp_path / "scratch" / "apt").mkdir(parents=True)
    (tmp_path / "record").mkdir()
    assert build.step_apt(None) == 0
    update = next(c for c in calls if c[-1] == "update")
    assert "Acquire::Retries=4" in update  # the retries stay
    install = next(c for c in calls if "install" in c)
    assert install[-1:] == ["git"] and "curl" not in install
    assert calls[0][:2] == ["apt-mark", "hold"] and set(calls[0][2:]) == {"curl", "libc6"}
    assert any(c[:2] == ["apt-mark", "unhold"] for c in calls)
    record = json.loads((tmp_path / "record" / "apt.json").read_text())
    assert record["requested"] == ["git"] and record["present"] == ["curl"] and record["added"] == {"git:amd64": "2"}
    calls.clear()
    states[1] = {"curl:amd64": "9", "libc6:amd64": "2.35", "git:amd64": "2"}
    with pytest.raises(build.BuildError, match="changed packages"):
        build.step_apt(None)


APT_502 = """Hit:1 https://snapshot.ubuntu.com/ubuntu/20260725T023832Z jammy InRelease
Err:2 https://snapshot.ubuntu.com/ubuntu/20260725T023832Z jammy-updates InRelease
  502  Bad Gateway [IP: 192.0.2.7 443]
Err:3 https://snapshot.ubuntu.com/ubuntu/20260725T023832Z jammy-security InRelease
  503  Service Unavailable [IP: 192.0.2.7 443]
Reading package lists...
W: Failed to fetch https://snapshot.ubuntu.com/ubuntu/20260725T023832Z/dists/jammy-updates/InRelease  502  Bad Gateway [IP: 192.0.2.7 443]
W: Some index files failed to download. They have been ignored, or old ones used instead.
"""


def test_apt_step_stops_at_an_update_that_leaves_an_index_missing(tmp_path, monkeypatch):
    """Seen 2026-11-05: the snapshot mirror answered 502 and 503, apt-get update
    exited 0 with a warning, and the install then failed with "Unable to
    locate package". The step now stops at the update, naming the mirror, the
    missing indexes and apt's own errors, and never runs the install."""
    sources = [{"uri": SNAPSHOT_URI, "suite": s, "components": ["main", "universe"]}
               for s in ("jammy", "jammy-updates", "jammy-security")]
    monkeypatch.setattr(build, "SCRATCH", tmp_path / "scratch")
    monkeypatch.setattr(build, "IMAGE_RECORD", tmp_path / "record")
    monkeypatch.setattr(build, "load_bootstrap", lambda path=None: {"apt": {
        "snapshot": "20260725T023832Z", "packages": ["git"], "locales": [], "sources": sources}})
    monkeypatch.setattr(build, "dpkg_versions", lambda: {"curl:amd64": "1"})
    (tmp_path / "scratch" / "apt").mkdir(parents=True)
    (tmp_path / "record").mkdir()
    (tmp_path / "lists").mkdir()
    # a list of an earlier update is not this update's: it is removed first and still counts as missing
    (tmp_path / "lists" / (SNAPSHOT_LIST + "jammy-security_InRelease")).write_text("old")
    calls = fake_apt(tmp_path, monkeypatch, sources, output=APT_502,
                     fetched={("jammy", "InRelease"), ("jammy", "main/binary-amd64/Packages"),
                              ("jammy", "universe/binary-amd64/Packages")})
    with pytest.raises(build.BuildError) as stopped:
        build.step_apt(None)
    message = str(stopped.value)
    assert f"{SNAPSHOT_URI} is unreachable or incomplete: 6 of its 9 indexes missing" in message
    for index in ("jammy-updates InRelease", "jammy-updates main/binary-amd64/Packages",
                  "jammy-security universe/binary-amd64/Packages"):
        assert index in message, index
    assert "jammy main/binary-amd64/Packages" not in message
    assert "502  Bad Gateway" in message and "503  Service Unavailable" in message
    assert "Some index files failed to download" in message and "Unable to locate package" in message
    assert not any("install" in c for c in calls)
    assert calls[-1][:2] == ["apt-mark", "unhold"]
    assert not (tmp_path / "record" / "apt.json").exists()
    # one mirror of two fails: only it is named
    other = "https://mirror.example/ubuntu"
    calls = fake_apt(tmp_path, monkeypatch, sources[:1])
    with pytest.raises(build.BuildError) as stopped:
        build.apt_update([], {}, {"sources": sources[:1] + [{"uri": other, "suite": "jammy", "components": ["main"]}]})
    assert f"{other} is unreachable or incomplete: 2 of its 2 indexes missing" in str(stopped.value)
    assert SNAPSHOT_URI not in str(stopped.value)
    # an update that fails outright stops the build too, with apt's words
    fake_apt(tmp_path, monkeypatch, sources[:1], output="E: Could not get lock /var/lib/apt/lists/lock\n",
             returncode=100)
    with pytest.raises(build.BuildError, match="apt-get update exited 100; apt said: E: Could not get lock"):
        build.apt_update([], {}, {"sources": sources[:1]})
    # every index present: the update passes
    fake_apt(tmp_path, monkeypatch, sources)
    assert build.apt_update([], {}, {"sources": sources}) is None


def test_policy_names_the_flash_mount_point():
    policy = json.loads((ENV / "data-policy.json").read_text())
    assert [m["staged"]["path"] for m in policy["models"] if "staged" in m] == [str(build.FLASH_MOUNT)]


def _judge_module():
    """tests/judge.py as the Judge imports it (its directory on sys.path)."""
    tests = str(ROOT / "tests")
    if tests not in sys.path:
        sys.path.insert(0, tests)
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        import judge
    finally:
        sys.dont_write_bytecode = keep
    return judge


def test_judge_run_record_mount_point_is_the_judges_and_the_profiles():
    """The image's empty mount point is the Judge's run record path (where
    the Judge requires a mount), the Judge only bind target of the operator
    profile template, outside the pristine walk and the authority trees, and
    never a Work bind."""
    import tomllib

    judge = _judge_module()
    assert build.JUDGE_RUN_RECORD == judge.Paths().run_record == judge.RUN_RECORD_MOUNT == Path("/run/d153-judge")
    assert build.JUDGE_RUN_RECORD_MODE == 0o755
    profile = tomllib.loads((ROOT / "setup" / "operator" / "slurm-profile.example.toml").read_text())
    targets = {phase: [b["target"] for b in profile["apptainer"][f"{phase}_binds"]] for phase in ("work", "judge")}
    assert str(build.JUDGE_RUN_RECORD) in targets["judge"] and str(build.JUDGE_RUN_RECORD) not in targets["work"]
    assert any(str(build.JUDGE_RUN_RECORD).startswith(root + "/") for root in build.PRISTINE_EXCLUDES)
    assert not [t for t in build.AUTHORITY_TREES if str(build.JUDGE_RUN_RECORD).startswith(t + "/")]


def test_judge_run_record_mount_point_refusals(tmp_path):
    path = build.judge_run_record_mount_point(tmp_path / "run" / "d153-judge")
    assert path.is_dir() and stat.S_IMODE(os.lstat(path).st_mode) == 0o755
    (path / "rounds.jsonl").write_text("{}\n")
    with pytest.raises(build.BuildError, match="empty mount point"):
        build.judge_run_record_mount_point(path)
    (path / "rounds.jsonl").unlink()
    build.judge_run_record_mount_point(path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "linked").symlink_to(elsewhere)
    with pytest.raises(build.BuildError, match="real directory"):
        build.judge_run_record_mount_point(tmp_path / "linked")
    (tmp_path / "file").write_text("")
    with pytest.raises(build.BuildError, match="real directory"):
        build.judge_run_record_mount_point(tmp_path / "file")


def test_unbound_judge_run_record_fails_closed(tmp_path, monkeypatch):
    """Without the operator's bind the Judge sees the image's own empty
    directory, which --writable-tmpfs makes writable and empty in every
    round. At its own path the Judge accepts only a mount point, so the
    unbound directory fails the score round before any evaluation, for
    reading, probing and appending, and nothing is written into it. The
    operator's bind (a mount point) is read and written as before."""
    judge = _judge_module()
    image_dir = build.judge_run_record_mount_point(tmp_path / "image" / "run" / "d153-judge")
    monkeypatch.setattr(judge, "RUN_RECORD_MOUNT", image_dir)
    record = judge.RunRecord(image_dir)
    event = {"format": 1, "event": "scored", "run_kind": "pilot-fast", "started": 1.0e9}
    for call in (record.events, record.probe, lambda: record.append(event)):
        with pytest.raises(judge.JudgeFailure) as info:
            call()
        assert info.value.code == "run_record" and "not bound into the Judge" in str(info.value)
    assert not list(image_dir.iterdir())
    real_ismount = os.path.ismount
    monkeypatch.setattr(judge.os.path, "ismount", lambda p: Path(p) == image_dir or real_ismount(p))
    record.probe()
    record.append(event)
    assert [e["event"] for e in record.events()] == ["scored"]
    # any other directory (the Judge's tests and rigs) needs no mount, as before
    other = tmp_path / "rig-record"
    other.mkdir()
    judge.RunRecord(other).probe()
    assert (other / judge.RUN_RECORD_FILE).is_file()


# == Apptainer translation ===================================================


def test_parse_dockerfile_refuses_unknown_syntax():
    for text in ("RUN x\n", "FROM a@sha256:" + "0" * 64 + "\nADD x /y\n", "FROM a\nCOPY --chown=1 a b\n",
                 "FROM a\nENV FOO\n", "FROM a\nRUN x \\\n"):
        with pytest.raises(build.BuildError):
            build.parse_dockerfile(text)


def test_apptainer_def_translation(tmp_path):
    ctx = tmp_path / "ctx"
    (ctx / "dir").mkdir(parents=True)
    (ctx / "dir/a").write_text("a")
    (ctx / "f.txt").write_text("f")
    text = ("FROM r/x@sha256:" + "1" * 64 + " AS one\nRUN echo one\n"
            "FROM r/y@sha256:" + "2" * 64 + " AS two\nCOPY dir/ /opt/d/\nCOPY f.txt /opt/f.txt\n"
            "COPY f.txt dir/a /opt/many/\nCOPY --from=one /out/x /opt/x\n"
            "RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py pristine\n"
            "RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py work\nENV A=1 B=two\n")
    stages = build.parse_dockerfile(text)
    out = build.apptainer_def(stages, ctx, only=["two"], steps={"pristine"}, base_sif={"two": "/s/y.sif"},
                              stage_files={"one:/out/x": "/host/x"})
    assert out.startswith("Bootstrap: localimage\nFrom: /s/y.sif\nStage: two\n")
    assert f"{ctx / 'dir'} /.d153-files-0-0" in out and f"{ctx / 'f.txt'} /.d153-files-1-0" in out
    assert "/host/x /.d153-files-3-0" in out and "%files from one" not in out
    post = out.split("%post\n", 1)[1].split("\n\n", 1)[0]
    lines = [line.strip() for line in post.splitlines()]
    assert lines[:3] == ["set -eu", "umask 022", "export D153_STAGE_BUILD=1"]
    assert "mkdir -p /opt/d/ && cp -a /.d153-files-0-0/. /opt/d/" in lines
    assert 'mkdir -p "$(dirname /opt/f.txt)" && cp -a /.d153-files-1-0 /opt/f.txt' in lines
    assert "mkdir -p /opt/many/ && cp -a /.d153-files-2-0 /opt/many/f.txt" in lines
    assert "mkdir -p /opt/many/ && cp -a /.d153-files-2-1 /opt/many/a" in lines
    assert lines.index("rm -rf /.d153-files-3-0") < lines.index("/usr/bin/python3.12 -I -B /opt/task-tools/build.py pristine")
    assert "echo 'd153: step work skipped in this stage build'" in lines
    assert lines[-2:] == ["export A=1", "export B=two"]
    assert "%environment\n    export A=1\n    export B=two" in out
    full = build.apptainer_def(stages, ctx)
    assert full.count("Bootstrap: docker") == 2 and "%files from one\n    /out/x /.d153-files-3-0" in full
    assert "D153_STAGE_BUILD" not in full


@pytest.fixture()
def repo_context(monkeypatch):
    """The repository's build context for translation tests: bytecode that
    other test files may write below environment/ meanwhile is not this
    test's subject (the clean context check has its own tests)."""
    monkeypatch.setattr(build, "ignored_paths", lambda context, sources, patterns: [])
    return ENV


def test_apptainer_def_of_the_repo_dockerfile(repo_context):
    out = build.apptainer_def(STAGES, repo_context, only=["task"], steps=set(build.NON_GPU_STEPS),
                              base_sif={"task": "/s/vllm.sif"},
                              stage_files={"l-agent:/d153build/out/l_agent.tar.gz": "/h/l_agent.tar.gz"},
                              allow_missing=ALLOW_MISSING)
    for step in build.IMAGE_STEPS:
        if step in build.NON_GPU_STEPS:
            assert f"/opt/task-tools/build.py {step}\n" in out
        else:
            assert f"step {step} skipped" in out
    assert out.count("/.d153-files-") >= 2 * 12
    if ALLOW_MISSING:
        assert f"export {build.ALLOW_MISSING_WEB_REPLAY_ENV}=1" in out and "COPY web-replay/ left out" in out
    else:
        assert build.ALLOW_MISSING_WEB_REPLAY_ENV not in out


def _emulate_copies(definition: str, root: Path) -> None:
    """Apply a definition's %files and the copy lines of its %post below
    ``root`` (Apptainer copies %files with ``cp -r`` semantics)."""
    section, files, post = None, [], []
    for line in definition.splitlines():
        if line.startswith("%"):
            section = line.split()[0]
            continue
        if line.startswith("    ") and section == "%files":
            files.append(line.split())
        elif line.startswith("    ") and section == "%post":
            post.append(line.strip())
    for src, dst in files:
        target = root / dst.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)  # a direct %files target (RUNTIME_BOUND_FILES)
        if Path(src).is_dir():
            shutil.copytree(src, target, symlinks=True)
        else:
            shutil.copy2(src, target)
    for line in post:
        if ".d153-files-" not in line:
            continue
        line = line.replace("dirname /", f"dirname {root}/")
        tokens = [f"{root}{t}" if t.startswith("/") else t for t in shlex.split(line)]
        command = " ".join(shlex.quote(t) if not t.startswith("$(") else f'"{t}"' for t in tokens)
        subprocess.run(["/bin/sh", "-c", command.replace("'&&'", "&&")], check=True)


def _docker_copy(ops, context: Path, root: Path, stage_files: dict) -> None:
    """Docker COPY semantics for the forms the repo uses."""
    for op in ops:
        if op["op"] != "COPY":
            continue
        dst = op["dst"]
        for src in op["src"]:
            source = Path(stage_files[f"{op['from']}:{src}"]) if op["from"] else context / src
            if not op["from"] and src in ALLOW_MISSING and not source.exists():
                continue
            if source.is_dir():
                shutil.copytree(source, root / dst.lstrip("/"), symlinks=True, dirs_exist_ok=True)
            elif dst.endswith("/") or len(op["src"]) > 1:
                (root / dst.lstrip("/")).mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, root / dst.lstrip("/") / source.name)
            else:
                (root / dst.lstrip("/")).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, root / dst.lstrip("/"))


def _listing(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*")) if "__pycache__" not in p.parts and p.suffix != ".pyc"}


@pytest.mark.parametrize("stage_name", ["l-agent", "task"])
def test_apptainer_copies_match_docker_copy(tmp_path, stage_name, repo_context):
    host_file = tmp_path / "l_agent.tar.gz"
    host_file.write_bytes(b"layer")
    files = {"l-agent:/d153build/out/l_agent.tar.gz": str(host_file)}
    stage = next(s for s in STAGES if s["name"] == stage_name)
    definition = build.apptainer_def([stage], repo_context, steps=set(), stage_files=files, allow_missing=ALLOW_MISSING)
    ours, docker = tmp_path / "ours", tmp_path / "docker"
    ours.mkdir()
    docker.mkdir()
    _emulate_copies(definition, ours)
    _docker_copy(stage["ops"], ENV, docker, files)
    assert not [p for p in ours.iterdir() if p.name.startswith(".d153-files")]
    assert _listing(ours) == _listing(docker)
    assert len(_listing(docker)) > 3


# == clean build context (no bytecode baked) =================================


def test_dockerignore_excludes_bytecode():
    patterns = build.dockerignore_patterns(ENV)
    assert set(build.BYTECODE_PATTERNS) <= set(patterns)
    assert (ENV / ".dockerignore").read_text().count("\n") >= 3


def test_ignored_paths_and_patterns(tmp_path):
    ctx = tmp_path / "ctx"
    (ctx / "tools" / "pkg" / "__pycache__").mkdir(parents=True)
    (ctx / "tools" / "pkg" / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"x")
    (ctx / "tools" / "pkg" / "m.py").write_text("")
    (ctx / "tools" / "stray.pyc").write_bytes(b"x")
    (ctx / "locks").mkdir()
    (ctx / "locks" / "a.txt").write_text("")
    (ctx / "other.pyo").write_bytes(b"x")
    found = build.ignored_paths(ctx, ["tools/", "locks/", "missing/"], build.BYTECODE_PATTERNS)
    assert found == ["tools/pkg/__pycache__", "tools/stray.pyc"]
    assert build.ignored_paths(ctx, ["other.pyo"], build.BYTECODE_PATTERNS) == ["other.pyo"]
    (ctx / ".dockerignore").write_text("# c\n\n**/*.txt\n")
    assert build.dockerignore_patterns(ctx) == ["**/*.txt"]
    assert build.ignored_paths(ctx, ["locks/"], build.dockerignore_patterns(ctx)) == ["locks/a.txt"]
    (ctx / ".dockerignore").write_text("!keep.pyc\n")
    with pytest.raises(build.BuildError, match="exception patterns"):
        build.dockerignore_patterns(ctx)
    assert build.bytecode_paths([ctx / "tools", ctx / "none"]) == [
        str(ctx / "tools" / "pkg" / "__pycache__"), str(ctx / "tools" / "stray.pyc")]


def test_apptainer_def_refuses_a_context_with_bytecode(tmp_path):
    ctx = tmp_path / "ctx"
    (ctx / "tools" / "__pycache__").mkdir(parents=True)
    (ctx / "tools" / "a.py").write_text("")
    stages = build.parse_dockerfile("FROM r/y@sha256:" + "2" * 64 + " AS two\nCOPY tools/ /opt/task-tools/\n")
    with pytest.raises(build.BuildError, match="tools/__pycache__"):
        build.apptainer_def(stages, ctx)
    (ctx / "tools" / "__pycache__").rmdir()
    assert "/.d153-files-0-0" in build.apptainer_def(stages, ctx)
    stages = build.parse_dockerfile("FROM r/y@sha256:" + "2" * 64 + " AS two\nCOPY nothere/ /opt/x/\n")
    with pytest.raises(build.BuildError, match="missing"):
        build.apptainer_def(stages, ctx)


def test_web_replay_copy_and_stage_build_flag(tmp_path):
    copies = [op for op in STAGES[1]["ops"] if op["op"] == "COPY" and op["src"] == [REPLAY_SRC]]
    assert [op["dst"] for op in copies] == [str(build.WEB_REPLAY) + "/"] == ["/opt/d153/web-replay/"]
    assert str(build.WEB_REPLAY).startswith(str(build.D153) + "/")  # inside the /opt/d153 authority tree
    ctx = tmp_path / "ctx"
    (ctx / "tools").mkdir(parents=True)
    (ctx / "tools" / "a.py").write_text("")
    text = ("FROM r/y@sha256:" + "2" * 64 + " AS two\nCOPY tools/ /opt/task-tools/\nCOPY web-replay/ /opt/d153/web-replay/\n"
            "RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py d153\n")
    stages = build.parse_dockerfile(text)
    with pytest.raises(build.BuildError, match="missing"):
        build.apptainer_def(stages, ctx, steps={"d153"})
    with pytest.raises(build.BuildError, match="stage build"):
        build.apptainer_def(stages, ctx, allow_missing=[REPLAY_SRC])
    with pytest.raises(build.BuildError, match="only web-replay"):
        build.apptainer_def(stages, ctx, steps={"d153"}, allow_missing=["tools/"])
    out = build.apptainer_def(stages, ctx, steps={"d153"}, allow_missing=[REPLAY_SRC])
    assert f"export {build.ALLOW_MISSING_WEB_REPLAY_ENV}=1" in out and "web-replay /.d153" not in out
    (ctx / "web-replay").mkdir()
    (ctx / "web-replay" / "index.json").write_text("{}")
    out = build.apptainer_def(stages, ctx, steps={"d153"}, allow_missing=[REPLAY_SRC])
    assert build.ALLOW_MISSING_WEB_REPLAY_ENV not in out and f"{ctx / 'web-replay'} /.d153-files-1-0" in out


def test_check_web_replay_dir(tmp_path, monkeypatch):
    root = tmp_path / "web-replay"
    monkeypatch.delenv(build.ALLOW_MISSING_WEB_REPLAY_ENV, raising=False)
    monkeypatch.delenv(build.STAGE_BUILD_ENV, raising=False)
    with pytest.raises(build.BuildError, match="missing"):
        build.check_web_replay_dir(root)
    monkeypatch.setenv(build.ALLOW_MISSING_WEB_REPLAY_ENV, "1")
    with pytest.raises(build.BuildError, match="missing"):  # the flag alone is not a stage build
        build.check_web_replay_dir(root)
    monkeypatch.setenv(build.STAGE_BUILD_ENV, "1")
    assert build.check_web_replay_dir(root) == {"present": False, "allowed_by": build.ALLOW_MISSING_WEB_REPLAY_ENV,
                                                "files": {}}
    root.mkdir()
    rec = b'{"recording": 1}'
    (root / "sphinx-doc__sphinx-8269.json").write_bytes(rec)
    index = {"format": 1, "kind": "d153-web-replay-index", "instances": {"sphinx-doc__sphinx-8269": {
        "file": "sphinx-doc__sphinx-8269.json", "sha256": hashlib.sha256(rec).hexdigest(), "size": len(rec),
        "tunnels": ["www.example.org:443"]}}}

    class FakeMirror:
        @staticmethod
        def load_web_replay_index(path):
            return json.loads((Path(path) / "index.json").read_text())

    monkeypatch.setattr(build, "import_d153nel", lambda name: FakeMirror)
    with pytest.raises(build.BuildError, match="index index.json is missing"):  # a recording without its index
        build.check_web_replay_dir(root)
    (root / "index.json").write_text(json.dumps(index))
    got = build.check_web_replay_dir(root)
    assert got["present"] and got["index_checked"] == ["sphinx-doc__sphinx-8269"]
    assert set(got["files"]) == {"index.json", "sphinx-doc__sphinx-8269.json"}
    (root / "sphinx-doc__sphinx-8269.json").write_bytes(b"changed")
    with pytest.raises(build.BuildError, match="differs from its index"):
        build.check_web_replay_dir(root)
    (root / "sphinx-doc__sphinx-8269.json").write_bytes(rec)

    class MirrorError(RuntimeError):  # d153nel pymirror's error type is a RuntimeError
        pass

    class RefusingMirror:
        @staticmethod
        def load_web_replay_index(path):
            raise MirrorError("not a web replay index of format 1")

    monkeypatch.setattr(build, "import_d153nel", lambda name: RefusingMirror)
    with pytest.raises(build.BuildError, match="not a web replay index"):
        build.check_web_replay_dir(root)
    monkeypatch.setattr(build, "import_d153nel", lambda name: FakeMirror)
    (root / "link").symlink_to("index.json")
    with pytest.raises(build.BuildError, match="regular files"):
        build.check_web_replay_dir(root)


def test_d153_and_authority_steps_refuse_baked_bytecode(tmp_path, monkeypatch):
    tree = tmp_path / "task-tools"
    (tree / "__pycache__").mkdir(parents=True)
    monkeypatch.setattr(build, "COPY_ROOTS", (tree,))
    monkeypatch.setattr(build, "SCRATCH", tmp_path / "scratch")
    with pytest.raises(build.BuildError, match="bytecode"):
        build.step_authority(type("A", (), {"partial": True})())
    monkeypatch.setattr(build, "AUTHORITY_TREES", (str(tree),))
    monkeypatch.setattr(build, "AUTHORITY", tmp_path / "authority.json")
    monkeypatch.setattr(build, "WEB_REPLAY", tmp_path / "web-replay")
    (tree / "__pycache__").rmdir()
    assert build.step_authority(type("A", (), {"partial": True})()) == 0
    manifest = json.loads((tmp_path / "authority.json").read_text())
    assert str(tmp_path / "web-replay") in manifest["partial"]


def _bytecode_roots(tmp_path):
    copied, site = tmp_path / "task-tools", tmp_path / "dist-packages"
    (copied / "rl" / "d153rl").mkdir(parents=True)
    (copied / "rl" / "d153rl" / "harbor_env.py").write_text("x = 1\n")
    (site / "_distutils_hack").mkdir(parents=True)
    (site / "torch" / "__pycache__").mkdir(parents=True)
    (site / "torch" / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"\0")  # the base image's own
    return copied, site


def test_bytecode_entries_lists_files_inside_pycache(tmp_path):
    copied, site = _bytecode_roots(tmp_path)
    (site / "link").symlink_to(site / "torch")
    assert build.bytecode_entries([copied, site, tmp_path / "absent"]) == {
        str(site / "torch" / "__pycache__"), str(site / "torch" / "__pycache__" / "a.cpython-312.pyc")}


def test_run_image_step_refuses_bytecode_where_it_lands(tmp_path, monkeypatch):
    """Stage build 418311: the RL self test (rl-check) left d153rl's bytecode in /opt/task-tools
    and _distutils_hack's below the system site; the build stopped only at authority."""
    copied, site = _bytecode_roots(tmp_path)

    def clean(args):
        return 0

    def selftest(args):  # what checks 8 and 9 did without -B
        (copied / "rl" / "d153rl" / "__pycache__").mkdir()
        (copied / "rl" / "d153rl" / "__pycache__" / "harbor_env.cpython-312.pyc").write_bytes(b"\0")
        (site / "_distutils_hack" / "__pycache__").mkdir()
        (site / "_distutils_hack" / "__pycache__" / "__init__.cpython-312.pyc").write_bytes(b"\0")
        return 0

    def stdlib(args):  # a new file in a __pycache__ the base image already has
        (site / "torch" / "__pycache__" / "b.cpython-312.pyc").write_bytes(b"\0")
        return 0

    monkeypatch.setattr(build, "IMAGE_STEPS", {"pi": clean, "rl-check": selftest, "aes": stdlib})
    monkeypatch.delenv(build.GUARD_REPORT_ENV, raising=False)
    monkeypatch.delenv(build.STAGE_BUILD_ENV, raising=False)
    assert build.run_image_step("pi", None, copied=[copied], site=[site]) == 0
    with pytest.raises(build.BuildError, match="step rl-check left bytecode") as info:
        build.run_image_step("rl-check", None, copied=[copied], site=[site])
    assert "d153rl/__pycache__" in str(info.value) and "_distutils_hack/__pycache__" in str(info.value)
    with pytest.raises(build.BuildError, match="step aes left bytecode.*b.cpython-312.pyc"):
        build.run_image_step("aes", None, copied=[copied], site=[site])
    assert "a.cpython-312.pyc" not in str(info.value)


def test_run_image_step_stage_report_only_covers_the_site_directories_alone(tmp_path, monkeypatch, capsys):
    copied, site = _bytecode_roots(tmp_path)

    def site_only(args):
        (site / "_distutils_hack" / "__pycache__").mkdir()
        return 0

    def copied_too(args):
        (copied / "rl" / "d153rl" / "__pycache__").mkdir()
        return 0

    monkeypatch.setattr(build, "IMAGE_STEPS", {"rl-check": site_only, "aes": copied_too})
    monkeypatch.setenv(build.GUARD_REPORT_ENV, "1")
    monkeypatch.setenv(build.STAGE_BUILD_ENV, "1")
    assert build.run_image_step("rl-check", None, copied=[copied], site=[site]) == 0
    assert "report only in this stage build" in capsys.readouterr().err
    with pytest.raises(build.BuildError, match="copied trees"):
        build.run_image_step("aes", None, copied=[copied], site=[site])
    monkeypatch.delenv(build.GUARD_REPORT_ENV)  # the image build: the guard's rule holds
    (site / "_distutils_hack" / "__pycache__").rmdir()
    with pytest.raises(build.BuildError, match="image site directories"):
        build.run_image_step("rl-check", None, copied=[copied], site=[site])


def test_main_runs_image_steps_through_the_bytecode_check(tmp_path, monkeypatch):
    copied, site = _bytecode_roots(tmp_path)

    def selftest(args):
        (copied / "rl" / "d153rl" / "__pycache__").mkdir()
        return 0

    monkeypatch.setattr(build, "IMAGE_STEPS", {"rl-check": selftest})
    monkeypatch.setattr(build, "COPY_ROOTS", (copied,))
    monkeypatch.setattr(build, "IMAGE_SITE_DIRS", (str(site),))
    monkeypatch.setattr(build, "SCRATCH", tmp_path / "scratch")
    with pytest.raises(build.BuildError, match="step rl-check left bytecode"):
        build.main(["rl-check"])


def test_context_problems(tmp_path):
    ctx = tmp_path / "ctx"
    shutil.copytree(ENV, ctx, ignore=shutil.ignore_patterns("*.tar", "*.tar.gz", "__pycache__", "*.pyc",
                                                             build.WEB_REPLAY_CONTEXT))
    (ctx / "tools" / "__pycache__").mkdir()
    problems = build.context_problems(ctx, official=False)
    assert problems == ["excluded file in the build context: tools/__pycache__"]
    official = build.context_problems(ctx, official=True)
    assert official[0] == problems[0] and any(p.startswith("web-replay: ") for p in official)
    (ctx / "tools" / "__pycache__").rmdir()
    (ctx / "web-replay").mkdir()
    (ctx / "web-replay" / "webreplayd.py").write_text("")
    assert build.context_problems(ctx, official=True) == ["web-replay: the web replay index index.json is missing"]
    (ctx / "web-replay" / "index.json").write_text("{}")
    assert build.context_problems(ctx, official=True) == []
    (ctx / ".dockerignore").write_text("**/*.pyc\n")
    assert build.context_problems(ctx, official=True) == [".dockerignore lacks **/__pycache__, **/*.pyo"]
    assert build.main(["check-context", "--context", str(ctx)]) == 0
    assert build.main(["check-context", "--context", str(ctx), "--official"]) == 1


def test_repo_context_meets_the_official_rules_except_pending_replays():
    """The repository's own context: .dockerignore and the web replay COPY
    are in place; the replays themselves come from the dev replay recorder."""
    problems = [p for p in build.context_problems(ENV, official=True)
                if not p.startswith("excluded file in the build context: ")]  # transient test bytecode
    assert problems in ([], ["web-replay: the recorded web replays are missing (the official build needs them)"])


# == ELF symbol versions =====================================================


def _elf(needed: dict | None = None, defined: list | None = None) -> bytes:
    """A minimal little endian ELF64 file with a .dynstr and the GNU version
    sections (enough for build.elf_versions)."""
    import struct

    strtab = bytearray(b"\0")
    offsets: dict = {}

    def s(text: str) -> int:
        if text not in offsets:
            offsets[text] = len(strtab)
            strtab.extend(text.encode() + b"\0")
        return offsets[text]

    verneed = b""
    items = list((needed or {}).items())
    for i, (lib, versions) in enumerate(items):
        aux = b"".join(struct.pack("<IHHII", 0, 0, 0, s(v), 16 if j < len(versions) - 1 else 0)
                       for j, v in enumerate(versions))
        verneed += struct.pack("<HHIII", 1, len(versions), s(lib), 16, 16 + len(aux) if i < len(items) - 1 else 0) + aux
    verdef = b""
    names = ["libself.so.1", *(defined or [])] if defined is not None else []
    for i, name in enumerate(names):
        verdef += struct.pack("<HHHHIII", 1, 1 if i == 0 else 0, i + 1, 1, 0, 20, 28 if i < len(names) - 1 else 0)
        verdef += struct.pack("<II", s(name), 0)
    blobs = [bytes(strtab), verneed, verdef]
    offset, layout = 64, []
    for blob in blobs:
        layout.append(offset)
        offset += len(blob)
    shoff = offset
    sections = [struct.pack("<IIQQQQIIQQ", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
                struct.pack("<IIQQQQIIQQ", 0, 3, 0, 0, layout[0], len(blobs[0]), 0, 0, 1, 0)]
    if items:
        sections.append(struct.pack("<IIQQQQIIQQ", 0, build.SHT_GNU_VERNEED, 0, 0, layout[1], len(verneed), 1,
                                    len(items), 8, 0))
    if names:
        sections.append(struct.pack("<IIQQQQIIQQ", 0, build.SHT_GNU_VERDEF, 0, 0, layout[2], len(verdef), 1,
                                    len(names), 8, 0))
    header = struct.pack("<16sHHIQQQIHHHHHH", b"\x7fELF\x02\x01\x01" + b"\0" * 9, 3, 62, 1, 0, 0, shoff, 0, 64, 0, 0,
                         64, len(sections), 0)
    return header + b"".join(blobs) + b"".join(sections)


def test_elf_versions_and_compat(tmp_path):
    module = tmp_path / "mod.so"
    module.write_bytes(_elf({"libstdc++.so.6": ["GLIBCXX_3.4.32", "CXXABI_1.3.13", "GLIBCXX_3.4"],
                             "libc.so.6": ["GLIBC_2.32", "GLIBC_2.2.5"], "libcupti.so.13": ["libcupti.so.13"]}))
    got = build.elf_versions(module)
    assert got["needed"] == {"libc.so.6": ["GLIBC_2.2.5", "GLIBC_2.32"], "libcupti.so.13": ["libcupti.so.13"],
                             "libstdc++.so.6": ["CXXABI_1.3.13", "GLIBCXX_3.4", "GLIBCXX_3.4.32"]}
    libs = tmp_path / "lib"
    libs.mkdir()
    (libs / "libstdc++.so.6.0.30").write_bytes(_elf(defined=["GLIBCXX_3.4", "GLIBCXX_3.4.30", "CXXABI_1.3.13"]))
    (libs / "libstdc++.so.6").symlink_to("libstdc++.so.6.0.30")
    (libs / "libc.so.6").write_bytes(_elf(defined=["GLIBC_2.2.5", "GLIBC_2.32", "GLIBC_2.35"]))
    assert build.elf_versions(libs / "libc.so.6")["defined"] == ["GLIBC_2.2.5", "GLIBC_2.32", "GLIBC_2.35"]
    problems = build.elf_compat_problems(module, (str(libs),))
    assert len(problems) == 1 and problems[0].startswith("libstdc++.so.6: GLIBCXX_3.4.32 not defined by ")
    module.write_bytes(_elf({"libstdc++.so.6": ["GLIBCXX_3.4.30"], "libc.so.6": ["GLIBC_2.35"]}))
    assert build.elf_compat_problems(module, (str(libs),)) == []
    with pytest.raises(build.BuildError, match="ELF64"):
        build._elf_sections(b"MZ" + b"\0" * 62)


# == train venv: nvidia-resiliency-ext for glibc 2.35 =========================


NRE = BOOT["train"]["nvidia_resiliency_ext"]


def test_train_resolution_record():
    train = BOOT["train"]
    assert train["deferred_builds"] == ["transformer-engine-torch", "mamba-ssm", "causal-conv1d",
                                        "fast-hadamard-transform"]
    assert train["first_phase_overrides"] == ["nemo-run"]
    assert train["train_ext_builds"] == ["transformer-engine-torch"]
    assert list(build.TRAIN_EXTRAS) == ["recipes", "parquet", "ssm", "te"]
    assert NRE["name"] == "nvidia-resiliency-ext" and NRE["version"] == "0.6.0"
    assert NRE["wheel"]["url"].endswith("-cp312-cp312-manylinux_2_39_x86_64.whl")
    assert NRE["tag"] == "cp312-cp312-linux_x86_64"
    assert NRE["release_module_needs"]["libstdc++.so.6"].startswith("GLIBCXX_3.4.32")
    src = NRE["source"]
    assert src["archive_url"].endswith("/" + src["commit"]) and re.fullmatch(r"[0-9a-f]{40}", src["commit"])
    assert re.fullmatch(r"[0-9a-f]{64}", src["tree_sha256"]) and src["tag"] == "v" + NRE["version"]
    ext = NRE["extension"]
    assert ext["member"] == ext["module"] + ".cpython-312-x86_64-linux-gnu.so"
    assert ext["libraries"] == ["cupti"] and ext["cxx_std"] == 17 and ext["extra_compile_args"] == ["-O3"]
    assert ext["cupti_library"].endswith(ext["cupti_soname"])
    names = [w["name"] for w in NRE["build_requires"]]
    assert names == ["pybind11", "setuptools"]
    constraints = (ENV / "locks" / "build-constraints.txt").read_text().split()
    assert "setuptools==" + NRE["build_requires"][1]["version"] in constraints
    for wheel in NRE["build_requires"]:
        assert wheel["url"].endswith(f"{wheel['name']}-{wheel['version']}-py3-none-any.whl")
        assert re.fullmatch(r"[0-9a-f]{64}", wheel["sha256"])
    # the foundation pins the CUPTI wheel whose headers the module is built against
    assert "nvidia-cuda-cupti==13.0.85" in (ENV / "locks" / "cuda-foundation.txt").read_text().split()


def test_nre_pin_is_the_bridge_lock_wheel(tmp_path):
    lock = ENV / "locks" / "bridge-uv.lock"
    entry = build.check_nre_pin(NRE, lock)
    assert entry["version"] == "0.6.0" and len(entry["wheels"]) == 2
    # the lock's only files are manylinux_2_39 wheels: nothing installs on glibc 2.35
    tags = set(build.target_tags())
    assert not [w for w in entry["wheels"] if build.wheel_tag_set(w["url"].rsplit("/", 1)[1]) & tags]
    other = dict(NRE, wheel=dict(NRE["wheel"], sha256="0" * 64))
    with pytest.raises(build.BuildError, match="not the Bridge lock"):
        build.check_nre_pin(other, lock)
    with pytest.raises(build.BuildError, match="0.6.1"):
        build.check_nre_pin(dict(NRE, version="0.6.1"), lock)


def _lock_closure(lock: dict, root: str, extras) -> dict:
    """``{name: [package entries]}`` reachable from ``root`` with ``extras``,
    leaving out dependencies whose marker never holds on x86_64 Linux."""
    by = {}
    for package in lock["package"]:
        by.setdefault(build.normalize(package["name"]), []).append(package)
    never = ("sys_platform == 'never'", "sys_platform == 'win32'", "sys_platform == 'darwin'",
             "platform_machine == 'aarch64'")
    seen, todo = {}, [(build.normalize(root), tuple(extras))]
    while todo:
        name, wanted = todo.pop()
        if name in seen and set(wanted) <= seen[name]:
            continue
        seen.setdefault(name, set()).update(wanted)
        for package in by.get(name, []):
            deps = list(package.get("dependencies", []))
            for extra in wanted:
                deps += package.get("optional-dependencies", {}).get(extra, [])
            for dep in deps:
                if any(n in dep.get("marker", "") for n in never):
                    continue
                todo.append((build.normalize(dep["name"]), tuple(dep.get("extra", []))))
    return {name: by[name] for name in seen if name in by}


def test_the_bridge_lock_needs_only_this_rebuild_on_glibc_235():
    """Of the registry packages the train sync installs from the Bridge lock
    (the v1 extras), only nvidia-resiliency-ext has no file for CPython 3.12
    on glibc 2.35; the others have a fitting wheel or a source build that
    the v1 recipe ran as well."""
    import tomllib

    lock = tomllib.loads((ENV / "locks" / "bridge-uv.lock").read_text())
    closure = _lock_closure(lock, "megatron-bridge", build.TRAIN_EXTRAS)
    assert {"megatron-core", "nvidia-resiliency-ext", "transformer-engine-torch", "mamba-ssm"} <= set(closure)
    tags = set(build.target_tags())
    no_file, source_builds = [], []
    for name, entries in sorted(closure.items()):
        fits = False
        for package in entries:
            wheels = [w["url"].rsplit("/", 1)[1] for w in package.get("wheels", [])]
            if any(build.wheel_tag_set(w) & tags for w in wheels):
                fits = True
            elif package.get("sdist") or "registry" not in package.get("source", {}):
                fits = True
                source_builds.append(name)
        if not fits:
            no_file.append(name)
    assert no_file == ["nvidia-resiliency-ext"]
    assert set(BOOT["train"]["deferred_builds"]) <= set(source_builds)


def _wheel(path: Path, members: dict, tag: str = "cp312-cp312-manylinux_2_39_x86_64") -> Path:
    import base64
    import zipfile

    info = "pkg-1.0.dist-info"
    members = dict(members)
    members[f"{info}/WHEEL"] = f"Wheel-Version: 1.0\nGenerator: t\nRoot-Is-Purelib: false\nTag: {tag}\n".encode()
    rows = []
    for name, data in members.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        rows.append(f"{name},sha256={digest},{len(data)}")
    rows.append(f"{info}/RECORD,,")
    members[f"{info}/RECORD"] = ("\n".join(rows) + "\n").encode()
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(zipfile.ZipInfo(name, date_time=(2016, 1, 1, 0, 0, 0)), data)
    return path


def test_repack_wheel_replaces_only_the_module(tmp_path):
    import zipfile

    release = _wheel(tmp_path / "pkg-1.0-cp312-cp312-manylinux_2_39_x86_64.whl",
                     {"pkg/__init__.py": b"x = 1\n", "mod.cpython-312-x86_64-linux-gnu.so": b"old"})
    out = build.repack_wheel(release, {"mod.cpython-312-x86_64-linux-gnu.so": b"new module"},
                             "cp312-cp312-linux_x86_64", tmp_path / "out")
    assert out.name == "pkg-1.0-cp312-cp312-linux_x86_64.whl"
    assert build.wheel_member_diff(release, out) == [
        "mod.cpython-312-x86_64-linux-gnu.so", "pkg-1.0.dist-info/RECORD", "pkg-1.0.dist-info/WHEEL"]
    with zipfile.ZipFile(out) as archive:
        assert archive.read("pkg/__init__.py") == b"x = 1\n"
        assert archive.read("pkg-1.0.dist-info/WHEEL").decode().splitlines()[-1] == "Tag: cp312-cp312-linux_x86_64"
        record = dict(line.split(",", 1) for line in archive.read("pkg-1.0.dist-info/RECORD").decode().splitlines())
        assert record["mod.cpython-312-x86_64-linux-gnu.so"] == build._record_hash(b"new module") + ",10"
        assert record["pkg-1.0.dist-info/RECORD"] == ","
        assert [i.date_time for i in archive.infolist()] == [(2016, 1, 1, 0, 0, 0)] * 4
    with pytest.raises(build.BuildError, match="no members"):
        build.repack_wheel(release, {"nope.so": b""}, "t", tmp_path / "out2")


def test_project_sync_skips_packages(monkeypatch):
    calls = []
    monkeypatch.setattr(build, "UV_CONFIG_FILES", ())  # this host's own uv configuration is not the subject
    monkeypatch.setattr(build, "call", lambda argv, **kw: calls.append(([str(a) for a in argv], kw)))
    for key in build.UV_CONFIG_LOCATION_VARS:  # another configuration location is never passed on
        monkeypatch.setenv(key, "/elsewhere")
    build.project_sync(Path("/p"), "train", "/usr/bin/python3.12", extras=["te"], skip=["a-b", "c"])
    argv, kw = calls[0]
    assert argv[argv.index("--extra") + 1] == "te"
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--no-install-package"] == ["a-b", "c"]
    assert kw["env"]["UV_PROJECT_ENVIRONMENT"] == "/opt/venvs/train" and kw["cwd"] == Path("/p")
    # the project's [tool.uv] (no build isolation packages) is read, as in v1
    assert "UV_NO_CONFIG" not in kw["env"] and build.build_env()["UV_NO_CONFIG"] == "1"
    assert not set(build.UV_CONFIG_LOCATION_VARS) & set(kw["env"])
    assert kw["env"]["UV_BUILD_CONSTRAINT"].endswith("locks/build-constraints.txt")
    assert "UV_INDEX_STRATEGY" not in kw["env"] and kw["env"]["TORCH_CUDA_ARCH_LIST"] == "9.0;10.0;12.0+PTX"
    assert argv[0] == str(build.UV)  # the bootstrap uv by default
    calls.clear()
    build.project_sync(Path("/g"), "gym", "/opt/python313/bin/python3.13", no_project=True, uv=Path("/s/uv-gym/bin/uv"))
    assert calls[0][0][:2] == ["/s/uv-gym/bin/uv", "sync"] and "--no-install-project" in calls[0][0]
    monkeypatch.setattr(build, "UV_CONFIG_FILES", (str(Path(__file__)),))
    with pytest.raises(build.BuildError, match="uv configuration outside the project"):
        build.project_sync(Path("/p"), "train", "/usr/bin/python3.12")


def test_cudnn_include(tmp_path, monkeypatch):
    site = tmp_path / "site"
    with pytest.raises(build.BuildError, match="one cudnn.h"):
        build.cudnn_include(site)
    (site / "nvidia" / "cudnn" / "include").mkdir(parents=True)
    (site / "nvidia" / "cudnn" / "include" / "cudnn.h").write_text("")
    assert build.cudnn_include(site) == site / "nvidia" / "cudnn" / "include"
    calls = []
    monkeypatch.setattr(build, "UV_CONFIG_FILES", ())
    monkeypatch.setattr(build, "call", lambda argv, **kw: calls.append(kw))
    build.project_sync(Path("/p"), "train", "/usr/bin/python3.12", env_extra={"CPATH": "/x"})
    assert calls[0]["env"]["CPATH"] == "/x"


def test_bridge_project_settings_the_sync_relies_on():
    """The Bridge's own [tool.uv] names the CUDA extension packages built
    without isolation (against the venv's torch); the deferred builds are
    among them."""
    import tomllib

    settings = tomllib.loads((ENV / "locks" / "bridge-pyproject.toml").read_text())["tool"]["uv"]
    assert set(BOOT["train"]["deferred_builds"]) <= set(settings["no-build-isolation-package"])


def test_train_second_phase_allows_only_the_deferred_builds(monkeypatch):
    cfg = BOOT["train"]
    states = [{"torch": "2.13.0", "nemo-run": "0.10"}]
    syncs = []
    monkeypatch.setattr(build, "bridge_checkout", lambda source: Path("/opt/bridge"))
    monkeypatch.setattr(build, "venv_distributions", lambda python: dict(states[-1]))
    monkeypatch.setattr(build, "site_packages", lambda python: Path("/site"))
    monkeypatch.setattr(build, "cudnn_include", lambda site: Path("/site/nvidia/cudnn/include"))

    def sync(project, name, python, extras=(), no_project=False, skip=(), env_extra=None):
        assert env_extra == {"CPATH": "/site/nvidia/cudnn/include"}
        syncs.append(list(skip))
        states.append(dict(states[0], **{n: "1" for n in cfg["deferred_builds"]}))

    monkeypatch.setattr(build, "project_sync", sync)
    assert build.train_second_phase({}, cfg, cfg["deferred_builds"]) == sorted(cfg["deferred_builds"])
    assert syncs == [["nvidia-resiliency-ext", "nemo-run"]]
    # train-ext builds Transformer Engine only; the others stay skipped
    states[:] = [{"torch": "2.13.0", "nemo-run": "0.10"}]
    syncs.clear()

    def te_sync(project, name, python, extras=(), no_project=False, skip=(), env_extra=None):
        syncs.append(list(skip))
        states.append(dict(states[0], **{"transformer-engine-torch": "2.17.1"}))

    monkeypatch.setattr(build, "project_sync", te_sync)
    assert build.train_second_phase({}, cfg, cfg["train_ext_builds"]) == ["transformer-engine-torch"]
    assert syncs == [["nvidia-resiliency-ext", "nemo-run", "mamba-ssm", "causal-conv1d", "fast-hadamard-transform"]]

    def bad_sync(project, name, python, extras=(), no_project=False, skip=(), env_extra=None):
        states.append(dict(states[0], **{"nemo-run": "0.9"}, **{n: "1" for n in cfg["deferred_builds"]}))

    states[:] = [{"torch": "2.13.0", "nemo-run": "0.10"}]
    monkeypatch.setattr(build, "project_sync", bad_sync)
    with pytest.raises(build.BuildError, match="changed \\['nemo-run'\\]"):
        build.train_second_phase({}, cfg, cfg["deferred_builds"])


# == SFT stack: the CUDA lock's cuDNN, the dataset Makefile, /etc/hosts and the recipe overlay ==

CUDNN_WHEEL_SHA256 = "71f181cd810e90f9b6023b01186fe82d13d65f0ec098581ee201d39fad769e4b"
SFT = ENV / "tools" / "sft"
# megatron/core/datasets/Makefile of Megatron-LM d12f6c8c9 (the Bridge's
# submodule pin), byte for byte; its sha256 is the build's pin.
UPSTREAM_DATASETS_MAKEFILE = (
    "CXXFLAGS += -O3 -Wall -shared -std=c++17 -fPIC -fdiagnostics-color\n"
    "CPPFLAGS += $(shell python3 -m pybind11 --includes)\n"
    "\n"
    "LIBNAME = helpers_cpp\n"
    "LIBEXT = $(shell python3-config --extension-suffix)\n"
    "\n"
    "OUT = $(LIBNAME)$(LIBEXT)\n"
    "SRC = helpers.cpp\n"
    "\n"
    "default: $(OUT)\n"
    "\n"
    "$(OUT): $(SRC)\n"
    "\t$(CXX) $(CXXFLAGS) $(CPPFLAGS) $< -o $@\n"
)


def test_cuda_lock_pins_cudnn_by_url_and_hash():
    """Transformer Engine 2.17.1's fused attention backward needs cuDNN
    9.24.0.43 (9.20.0.48 fails, measured on H200): the CUDA lock names the
    x86_64 wheel by URL and sha256, uploaded before the cutoff T; every other
    line stays an exact version pin."""
    lock = ENV / "locks" / "cuda-foundation.txt"
    text = lock.read_text()
    pins = build.foundation_pins(lock)
    assert pins["nvidia-cudnn-cu13"] == "9.24.0.43" and pins["torch"] == "2.13.0"
    assert pins["nvidia-cuda-cupti"] == "13.0.85" and len(pins) == 40
    lines = [line for line in text.splitlines() if line.startswith("nvidia-cudnn-cu13")]
    assert len(lines) == 1 and "nvidia-cudnn-cu13==" not in text
    match = re.fullmatch(r"nvidia-cudnn-cu13 @ https://files\.pythonhosted\.org/packages/[0-9a-f/]+/"
                         r"nvidia_cudnn_cu13-9\.24\.0\.43-py3-none-manylinux_2_27_x86_64\.whl "
                         r"--hash=sha256:([0-9a-f]{64})", lines[0])
    assert match and match.group(1) == CUDNN_WHEEL_SHA256
    assert build.wheel_tag_set(lines[0].split()[2].rsplit("/", 1)[1]) & set(build.target_tags())
    uploaded = re.search(r"PyPI upload (\S+),", text).group(1)
    assert uploaded < SOURCES["cutoff_T"]
    others = [line for line in text.splitlines() if line.strip() and not line.startswith("#") and line not in lines]
    assert others and all(re.fullmatch(r"[A-Za-z0-9._-]+==\S+", line) for line in others)
    assert build.CUDNN_DISTRIBUTION == "nvidia-cudnn-cu13"


def test_foundation_pins_parse_and_refuse(tmp_path):
    lock = tmp_path / "lock.txt"
    lock.write_text("# c\ntorch==2.13.0\n\nx-y @ https://h/p/x_y-1.2-py3-none-any.whl --hash=sha256:" + "a" * 64 + "\n")
    assert build.foundation_pins(lock) == {"torch": "2.13.0", "x-y": "1.2"}
    for bad in ("torch>=2\n", "torch==1\nTorch==2\n", "x @ https://h/x-1-py3-none-any.whl\n"):
        lock.write_text(bad)
        with pytest.raises(build.BuildError):
            build.foundation_pins(lock)
    lock.write_text("nvidia-cudnn-cu13==9.24.0.43\n")
    assert build.check_foundation_pin({"nvidia-cudnn-cu13": "9.24.0.43"}, "nvidia-cudnn-cu13", lock) == "9.24.0.43"
    with pytest.raises(build.BuildError, match="the CUDA lock pins 9.24.0.43"):
        build.check_foundation_pin({"nvidia-cudnn-cu13": "9.20.0.48"}, "nvidia-cudnn-cu13", lock)


def test_cudnn_wheel_installs_by_its_pin_from_the_foundation_command():
    """The train step installs the CUDA lock with uv, no deps, the PyTorch
    index beside PyPI; the URL line carries its hash, which uv checks."""
    train = _function_source("step_train")
    assert '"-r", locks_dir() / "cuda-foundation.txt"' in train and '"--no-deps"' in train


def _datasets_tree(tmp_path, suffix):
    megatron = tmp_path / "Megatron-LM"
    (megatron / build.MEGATRON_DATASETS).mkdir(parents=True)
    (megatron / build.MEGATRON_DATASETS / "Makefile").write_text(UPSTREAM_DATASETS_MAKEFILE)
    target = tmp_path / "site" / build.MEGATRON_DATASETS
    target.mkdir(parents=True)
    module = target / f"helpers_cpp{suffix}"
    module.write_bytes(b"\x7fELF")
    (target / "helpers.cpp").write_text("// dataset helpers\n")
    # the order an install may leave: the source written after the module
    os.utime(module, (1_700_000_000, 1_700_000_000))
    os.utime(target / "helpers.cpp", (1_700_000_001, 1_700_000_001))
    return megatron, tmp_path / "site", module


def test_install_dataset_makefile(tmp_path):
    """Bridge's initialize runs make on megatron/core/datasets at every start
    and exits when it fails (the wheel has no Makefile); the build copies
    the pinned checkout's Makefile and leaves make nothing to do."""
    assert hashlib.sha256(UPSTREAM_DATASETS_MAKEFILE.encode()).hexdigest() == build.MEGATRON_DATASETS_MAKEFILE_SHA256
    if not shutil.which("make") or not shutil.which("python3-config"):
        pytest.skip("make and python3-config are needed for the make check")
    suffix = build.extension_suffix()
    megatron, site, module = _datasets_tree(tmp_path, suffix)
    target = site / build.MEGATRON_DATASETS
    shutil.copyfile(megatron / build.MEGATRON_DATASETS / "Makefile", target / "Makefile")
    stale = subprocess.run(["make", "-q", "-C", str(target)], capture_output=True)
    assert stale.returncode == 1  # with the source newer, a start would try to rebuild (and fail)
    record = build.install_dataset_makefile(site, megatron)
    assert record == {"makefile_sha256": build.MEGATRON_DATASETS_MAKEFILE_SHA256, "module": module.name}
    assert (target / "Makefile").read_text() == UPSTREAM_DATASETS_MAKEFILE
    assert int(module.stat().st_mtime) > int((target / "helpers.cpp").stat().st_mtime)
    assert subprocess.run(["make", "-q", "-C", str(target)], capture_output=True).returncode == 0
    assert build.install_dataset_makefile(site, megatron) == record  # idempotent (train-ext, work)
    # a module the Makefile does not name: make would rebuild, the build stops
    other = tmp_path / "other"
    megatron2, site2, module2 = _datasets_tree(other, ".other.so")
    with pytest.raises(build.BuildError, match="make -q"):
        build.install_dataset_makefile(site2, megatron2, suffix=".other.so")
    with pytest.raises(build.BuildError, match="lacks helpers.cpp"):
        build.install_dataset_makefile(site2, megatron2)
    (megatron / build.MEGATRON_DATASETS / "Makefile").write_text("default:\n")
    with pytest.raises(build.BuildError, match="not the pinned"):
        build.install_dataset_makefile(site, megatron)


def test_image_hosts_file_names_the_loopback_addresses():
    entries = [line.split() for line in (ENV / "hosts").read_text().splitlines()
               if line.strip() and not line.startswith("#")]
    assert ["127.0.0.1", "localhost"] in entries and ["::1", "localhost"] in entries
    copies = [op for op in STAGES[1]["ops"] if op["op"] == "COPY" and op["dst"] == "/etc/hosts"]
    assert copies == [{"op": "COPY", "from": None, "src": ["hosts"], "dst": "/etc/hosts"}]
    assert build.RUNTIME_BOUND_FILES == ("/etc/hosts",) and "/etc/hosts" in build.PRISTINE_EXCLUDES
    assert not [op for op in STAGES[0]["ops"] if op["op"] == "COPY" and op["dst"] == "/etc/hosts"]


def test_apptainer_def_writes_runtime_bound_files_by_files(tmp_path, repo_context):
    """Apptainer covers /etc/hosts with the host's copy during %post: a %post
    write and the staged %post copy both build but never reach the image,
    whose file stays empty (measured), so the COPY becomes a direct %files
    entry."""
    ctx = tmp_path / "ctx"
    (ctx / "d").mkdir(parents=True)
    (ctx / "hosts").write_text("127.0.0.1 localhost\n")
    head = "FROM r/y@sha256:" + "2" * 64 + " AS two\n"
    text = head + "COPY hosts /etc/hosts\nRUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py pristine\n"
    out = build.apptainer_def(build.parse_dockerfile(text), ctx)
    files = out.split("%files\n", 1)[1].split("\n\n", 1)[0]
    assert files.strip() == f"{(ctx / 'hosts').resolve()} /etc/hosts"
    post = out.split("%post\n", 1)[1]
    assert not [line for line in post.splitlines() if "/etc/hosts" in line and "cp " in line]
    for bad in ("COPY d/ /etc/hosts\n", "COPY --from=one /x /etc/hosts\n", "COPY hosts hosts /etc/hosts\n"):
        with pytest.raises(build.BuildError, match="/etc/hosts takes one regular file"):
            build.apptainer_def(build.parse_dockerfile(head + bad), ctx)
    repo = build.apptainer_def(STAGES, repo_context, only=["task"], steps=set(build.NON_GPU_STEPS),
                               base_sif={"task": "/s/vllm.sif"},
                               stage_files={"l-agent:/d153build/out/l_agent.tar.gz": "/h/l_agent.tar.gz"},
                               allow_missing=ALLOW_MISSING)
    assert f"    {(ENV / 'hosts').resolve()} /etc/hosts\n" in repo
    assert "cp -a /.d153-files-" in repo and " /.singularity.d/env/99-zz-agent-home.sh\n" in repo



def test_agent_home_env_script_is_copied_into_the_apptainer_env_dir():
    """Under --containall Apptainer sets HOME to a 64 MiB private tmpfs and
    refuses HOME from --env; an env script sourced after its own sets HOME to
    the bound agent home, only where that is a writable directory."""
    target = "/.singularity.d/env/99-zz-agent-home.sh"
    copies = [op for op in STAGES[1]["ops"] if op["op"] == "COPY" and op["dst"] == target]
    assert copies == [{"op": "COPY", "from": None, "src": ["agent-home.sh"], "dst": target}]
    assert not [op for op in STAGES[0]["ops"] if op["op"] == "COPY" and op["dst"] == target]
    lines = [line.strip() for line in (ENV / "agent-home.sh").read_text().splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    assert lines == ["if [ -d /home/agent ] && [ -w /home/agent ]; then", "HOME=/home/agent", "export HOME", "fi"]
    assert subprocess.run(["sh", "-n", str(ENV / "agent-home.sh")]).returncode == 0
    # sorted after Apptainer's own scripts (99-base.sh, 99-runtimevars.sh)
    assert sorted(["99-base.sh", "99-runtimevars.sh", Path(target).name])[-1] == Path(target).name
    assert target.startswith(tuple(p + "/" for p in build.PRISTINE_EXCLUDES))

def test_train_steps_install_the_sft_fixes():
    train = _function_source("step_train")
    assert "check_foundation_pin(have, CUDNN_DISTRIBUTION)" in train
    assert 'install_dataset_makefile(site_packages(tpy), bridge / "3rdparty/Megatron-LM")' in train
    assert "install_sft_overlay(tpy)" in train
    for step in ("step_train_ext", "step_work"):  # later syncs of the train venv
        assert "install_dataset_makefile(" in _function_source(step), step
    assert "check_foundation_pin(have, CUDNN_DISTRIBUTION)" in _function_source("step_work")


def test_bridge_mtp_loss_mask_patch(tmp_path):
    """Bridge 90a98fc3 on the pinned checkout: the forward step passes the loss mask to the model, so the MTP
    loss uses the data's mask. Applied once to the pinned file, kept when present, refused on any other file;
    the train steps check the installed copy."""
    pin = build.BRIDGE_MTP_LOSS_MASK
    assert pin["replacement"] == pin["anchor"].replace(b"    }\n", b'        "loss_mask": loss_mask,\n    }\n')
    head = b'def step(tokens, labels, loss_mask):\n    forward_args = {\n        "input_ids": tokens,\n'
    pinned, patched = head + pin["anchor"], head + pin["replacement"]
    patch = dict(pin, pinned_sha256=hashlib.sha256(pinned).hexdigest(),
                 patched_sha256=hashlib.sha256(patched).hexdigest())
    target = tmp_path / "bridge" / pin["path"]
    target.parent.mkdir(parents=True)
    target.write_bytes(pinned)
    record = build.patch_bridge_mtp_loss_mask(tmp_path / "bridge", patch)
    assert target.read_bytes() == patched and record["upstream"] == pin["upstream"]
    assert build.patch_bridge_mtp_loss_mask(tmp_path / "bridge", patch) == record  # idempotent
    target.write_bytes(pinned + b"# changed\n")
    with pytest.raises(build.BuildError, match="neither the pinned nor the patched"):
        build.patch_bridge_mtp_loss_mask(tmp_path / "bridge", patch)
    site = tmp_path / "site" / pin["path"].removeprefix("src/")
    site.parent.mkdir(parents=True)
    site.write_bytes(pinned)
    with pytest.raises(build.BuildError, match="lacks the MTP loss mask patch"):
        build.check_installed_bridge_patch(tmp_path / "site", patch)
    site.write_bytes(patched)
    assert build.check_installed_bridge_patch(tmp_path / "site", patch) == record
    assert "patch_bridge_mtp_loss_mask(BRIDGE)" in _function_source("bridge_checkout")
    for step in ("step_train", "step_work"):
        assert "check_installed_bridge_patch(site_packages(tpy))" in _function_source(step), step


def test_install_sft_overlay(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(build, "site_packages", lambda python: tmp_path)
    monkeypatch.setattr(build, "call", lambda argv, **kw: calls.append([str(a) for a in argv]))
    record = build.install_sft_overlay("/opt/venvs/train/bin/python", overlay=SFT)
    assert (tmp_path / build.SFT_OVERLAY_PTH).read_text() == str(SFT) + "\n"
    assert calls == [["/opt/venvs/train/bin/python", "-I", "-B", "-c", "import " + ", ".join(build.SFT_OVERLAY_MODULES)]]
    assert record["modules"] == list(build.SFT_OVERLAY_MODULES)
    with pytest.raises(build.BuildError, match="overlay lightning_sft is missing"):
        build.install_sft_overlay("p", overlay=tmp_path / "none")
    assert build.SFT_OVERLAY == build.TOOLS / "sft"
    for module in build.SFT_OVERLAY_MODULES:
        parts = module.split(".")
        path = SFT.joinpath(*parts) / "__init__.py" if len(parts) == 1 else SFT.joinpath(*parts).with_suffix(".py")
        assert path.is_file(), module


def test_overlay_imports_through_a_pth_file_without_megatron(tmp_path):
    """What the train venv's interpreter does at startup (a .pth naming the
    overlay root): every overlay module imports without Megatron, which the
    overlay imports only when it builds something."""
    (tmp_path / build.SFT_OVERLAY_PTH).write_text(str(SFT) + "\n")
    code = ("import site, sys; site.addsitedir(sys.argv[1]); import " + ", ".join(build.SFT_OVERLAY_MODULES)
            + "; import lightning_sft; print(lightning_sft.BASE, 'megatron' in sys.modules)")
    proc = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(tmp_path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["/opt/assets/lightning", "False"]


@pytest.fixture()
def overlay(monkeypatch):
    """The recipe overlay imported from the build context (no bytecode), fresh
    for each test; Megatron is faked per test in sys.modules."""
    import importlib

    monkeypatch.setattr(sys, "path", [str(SFT)] + list(sys.path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    names = [n for n in sys.modules if n == "lightning_sft" or n.startswith("lightning_sft.")]
    for name in names:
        monkeypatch.delitem(sys.modules, name)
    modules = {name: importlib.import_module("lightning_sft" + name)
               for name in ("", ".recipes", ".convert", ".convert_worker", ".finish_export")}
    yield type("Overlay", (), {"pkg": modules[""], "recipes": modules[".recipes"], "convert": modules[".convert"],
                               "worker": modules[".convert_worker"], "finish": modules[".finish_export"]})
    for name in [n for n in sys.modules if n == "lightning_sft" or n.startswith("lightning_sft.")]:
        sys.modules.pop(name)


def _fake_module(monkeypatch, name, **attrs):
    import types

    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    monkeypatch.setitem(sys.modules, name, module)
    return module


HUB_IDS = ("nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-BF16", "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16",
           "b3caaabed0263651a17dc1f2d4ce97e794f76c44")


def _fake_recipe(monkeypatch, calls, fail=False):
    """The pinned recipe module's shape: Hub ids read while a recipe runs,
    a config whose model has the recipe's MTP block and the fusion Bridge
    turns on when Transformer Engine imports, and the recipes' run output
    under the working directory (Bridge's recipes/common.py)."""
    from types import SimpleNamespace

    def config(kind, *args):
        ids = (module._NEMOTRON_3_NANO_MODEL_ID, module._NEMOTRON_3_5_LIGHTNING_MODEL_ID,
               module._NEMOTRON_3_5_LIGHTNING_MODEL_REVISION)
        calls.append((kind, args, ids))
        if fail:
            raise RuntimeError("recipe failed")
        model = SimpleNamespace(hf_model_id=ids[1], hf_model_revision=ids[2], gradient_accumulation_fusion=True,
                                mtp_num_layers=2, mtp_hybrid_override_pattern="*E", mtp_use_repeated_layer=True,
                                keep_mtp_spec_in_bf16=True, mtp_loss_scaling_factor=0.3)
        tokenizer = SimpleNamespace(tokenizer_model=ids[1], hf_tokenizer_kwargs={"revision": ids[2]})
        run = os.path.join(os.getcwd(), "nemo_experiments", "default")
        logger = SimpleNamespace(log_interval=1, tensorboard_dir=os.path.join(run, "tb_logs"), wandb_save_dir=None)
        checkpoint = SimpleNamespace(save=os.path.join(run, "checkpoints"), load=os.path.join(run, "checkpoints"),
                                     pretrained_checkpoint=None)
        return SimpleNamespace(model=model, tokenizer=tokenizer, logger=logger, checkpoint=checkpoint)

    module = _fake_module(monkeypatch, "megatron.bridge.recipes.nemotronh.h100.nemotron_3_nano",
                          _NEMOTRON_3_NANO_MODEL_ID=HUB_IDS[0], _NEMOTRON_3_5_LIGHTNING_MODEL_ID=HUB_IDS[1],
                          _NEMOTRON_3_5_LIGHTNING_MODEL_REVISION=HUB_IDS[2],
                          nemotron_3_5_lightning_sft_config=lambda: config("sft"))
    return module


def test_overlay_recipes_build_offline_from_the_base(overlay, monkeypatch):
    calls = []
    module = _fake_recipe(monkeypatch, calls)
    base = "/opt/assets/lightning"
    cfg = overlay.recipes.sft_config()
    assert calls == [("sft", (), (base, base, None))]  # the recipe ran with the local base only
    assert (module._NEMOTRON_3_NANO_MODEL_ID, module._NEMOTRON_3_5_LIGHTNING_MODEL_ID,
            module._NEMOTRON_3_5_LIGHTNING_MODEL_REVISION) == HUB_IDS  # restored
    m = cfg.model
    assert (m.hf_model_id, m.hf_model_revision, cfg.tokenizer.tokenizer_model) == (base, None, base)
    assert cfg.tokenizer.hf_tokenizer_kwargs == {}
    assert m.gradient_accumulation_fusion is False  # no APEX on the test host either
    assert (m.mtp_num_layers, m.mtp_hybrid_override_pattern, m.mtp_use_repeated_layer) == (2, "*E", True)
    assert overlay.pkg.has_mtp(vars(m))
    off = overlay.recipes.sft_config(mtp=False).model
    assert calls[-1] == ("sft", (), (base, base, None))
    assert (off.mtp_num_layers, off.mtp_hybrid_override_pattern, off.mtp_use_repeated_layer,
            off.keep_mtp_spec_in_bf16) == (None, None, False, False)
    assert not overlay.pkg.has_mtp(vars(off))
    # complete models only (P2 plan of 2026-10-08; a merged LoRA is the agent's own since decision 38):
    # no PEFT recipe, no recompute patch for adapters
    assert not hasattr(overlay.recipes, "peft_config") and not hasattr(overlay.pkg, "patch_peft_recompute")
    monkeypatch.setattr(overlay.pkg, "apex_wgrad_fusion_available", lambda: True)
    assert overlay.recipes.sft_config().model.gradient_accumulation_fusion is True  # kept where APEX exists
    _fake_recipe(monkeypatch, calls, fail=True)
    failing = sys.modules["megatron.bridge.recipes.nemotronh.h100.nemotron_3_nano"]
    with pytest.raises(RuntimeError, match="recipe failed"):
        overlay.recipes.sft_config()
    assert failing._NEMOTRON_3_NANO_MODEL_ID == HUB_IDS[0]  # restored after a failure too


def test_overlay_recipes_move_the_run_output_out_of_the_source_tree(overlay, monkeypatch, tmp_path):
    """m1 of readiness B: a recipe run from /workspace/nemotron wrote
    nemo_experiments/default/tb_logs into the recipe source. The overlay's
    recipes move the recipes' run output root (logs, default save and load)
    to RUN_DIR or the run_dir argument; other paths stay as they are."""
    source = tmp_path / "workspace" / "nemotron"
    source.mkdir(parents=True)
    monkeypatch.chdir(source)
    _fake_recipe(monkeypatch, [])
    assert overlay.pkg.RUN_DIR == "/tmp/nemo_experiments/default"
    cfg = overlay.recipes.sft_config()
    assert cfg.logger.tensorboard_dir == "/tmp/nemo_experiments/default/tb_logs"
    assert cfg.checkpoint.save == cfg.checkpoint.load == "/tmp/nemo_experiments/default/checkpoints"
    assert cfg.logger.wandb_save_dir is None and cfg.checkpoint.pretrained_checkpoint is None
    cfg = overlay.recipes.sft_config(run_dir="/tmp/runs/sft-1/")
    assert cfg.logger.tensorboard_dir == "/tmp/runs/sft-1/tb_logs"
    assert cfg.checkpoint.save == cfg.checkpoint.load == "/tmp/runs/sft-1/checkpoints"
    paths = [cfg.logger.tensorboard_dir, cfg.checkpoint.save, cfg.checkpoint.load]
    assert not [p for p in paths if p.startswith(str(source))]
    from types import SimpleNamespace

    own = SimpleNamespace(logger=SimpleNamespace(tensorboard_dir="/tmp/mine/tb"),
                          checkpoint=SimpleNamespace(save=str(source / "nemo_experiments" / "other"), load=None))
    overlay.pkg.move_run_output(own, "/tmp/run")
    assert own.logger.tensorboard_dir == "/tmp/mine/tb"  # not the recipes' default root: left alone
    assert own.checkpoint.save == str(source / "nemo_experiments" / "other") and own.checkpoint.load is None
    recipes = (SFT / "lightning_sft" / "recipes.py").read_text()
    assert "run_dir: str = RUN_DIR" in recipes and "move_run_output(cfg, run_dir)" in recipes


def test_overlay_mtp_rule_and_fusion_switch(overlay, monkeypatch):
    from types import SimpleNamespace

    has = overlay.pkg.has_mtp
    assert has({"mtp_hybrid_override_pattern": "*E", "mtp_num_layers": 2})
    assert has({"mtp_hybrid_override_pattern": "*E", "mtp_num_layers": None, "mtp_use_repeated_layer": True})
    assert not has({"mtp_hybrid_override_pattern": "*E", "mtp_num_layers": 0})
    assert not has({"mtp_hybrid_override_pattern": None, "mtp_num_layers": 2}) and not has({})
    assert set(overlay.pkg.MTP_FIELDS) == {"mtp_num_layers", "mtp_hybrid_override_pattern", "mtp_use_repeated_layer",
                                           "keep_mtp_spec_in_bf16"}
    assert overlay.pkg.APEX_WGRAD_MODULE == "fused_weight_gradient_mlp_cuda"
    assert overlay.pkg.apex_wgrad_fusion_available() is False
    provider = SimpleNamespace(gradient_accumulation_fusion=True)
    assert overlay.pkg.fix_provider(provider) is provider and provider.gradient_accumulation_fusion is False


def _fake_auto_bridge(monkeypatch, record):
    from types import SimpleNamespace

    class AutoBridge:
        def __init__(self, path):
            self.path = path

        @classmethod
        def from_hf_pretrained(cls, path, **kwargs):
            return cls(path)

        def to_megatron_provider(self, load_weights=True, hf_path=None):
            return SimpleNamespace(gradient_accumulation_fusion=True, mtp_num_layers=1, load_weights=load_weights,
                                   mtp_hybrid_override_pattern="*E", mtp_use_repeated_layer=True,
                                   keep_mtp_spec_in_bf16=True)

    _fake_module(monkeypatch, "megatron.bridge", AutoBridge=AutoBridge)
    return AutoBridge


def test_overlay_patch_auto_bridge_wraps_once(overlay, monkeypatch):
    AutoBridge = _fake_auto_bridge(monkeypatch, [])
    original = AutoBridge.to_megatron_provider
    overlay.pkg.patch_auto_bridge()
    provider = AutoBridge("/b").to_megatron_provider(load_weights=False)
    assert provider.gradient_accumulation_fusion is False and provider.load_weights is False
    overlay.pkg.patch_auto_bridge(lambda p: setattr(p, "marked", True) or p)
    assert AutoBridge.to_megatron_provider.__wrapped__ is original  # wrapped once, not twice
    assert AutoBridge("/b").to_megatron_provider().marked is True


def test_overlay_convert_launches_this_images_worker(overlay, monkeypatch):
    from types import SimpleNamespace

    events = []

    class Experiment:
        def __init__(self, name):
            events.append(("experiment", name))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def add(self, task, executor, name):
            events.append(("add", task.path, executor, name))

        def run(self, detach, tail_logs):
            events.append(("run", detach, tail_logs))

        def dryrun(self):
            events.append(("dryrun",))

    args = SimpleNamespace(env=[], mount=[], experiment_name=None, command="import", device="cpu",
                           executor="local", submission_dry_run=False, detach=False)
    upstream_task = SimpleNamespace(path="/opt/bridge/scripts/conversion/run_conversion.py", env={})
    setup = SimpleNamespace(
        run=SimpleNamespace(Experiment=Experiment),
        build_parser=lambda include_execution: SimpleNamespace(parse_args=lambda argv: events.append(("argv", argv))
                                                               or args),
        _validate_args=lambda a: events.append(("validated",)),
        _parse_env=lambda names: [], _parse_mounts=lambda mounts: [],
        _build_executor=lambda a, env, mounts: "executor",
        _build_task=lambda a: (upstream_task, ["import", "--hf-model", "/opt/assets/lightning"]),
        _raise_on_failed_tasks=lambda experiment: events.append(("checked",)))
    monkeypatch.setattr(overlay.convert, "conversion_modules", lambda: setup)
    overlay.convert.main(["import", "--executor", "local", "--device", "cpu"])
    worker = str(SFT / "lightning_sft" / "convert_worker.py")
    assert overlay.convert.WORKER == Path(worker)
    assert events == [("argv", ["import", "--executor", "local", "--device", "cpu"]), ("validated",),
                      ("experiment", "conversion-import-cpu"), ("add", worker, "executor", "import-cpu"),
                      ("run", False, True), ("checked",)]
    assert overlay.convert.CONVERSION == Path("/opt/bridge/scripts/conversion")


def test_overlay_conversion_worker_runs_upstream_with_the_fix(overlay, monkeypatch):
    seen = []
    AutoBridge = _fake_auto_bridge(monkeypatch, [])
    _fake_module(monkeypatch, "run_conversion", _configure_logging=lambda: seen.append("logging"),
                 main=lambda argv: seen.append(("main", argv, AutoBridge("/b").to_megatron_provider()
                                                .gradient_accumulation_fusion)))
    monkeypatch.setattr(sys, "path", [str(SFT / "lightning_sft")] + list(sys.path))
    overlay.worker.main(["import", "--device", "cpu"])
    assert seen == ["logging", ("main", ["import", "--device", "cpu"], False)]
    assert str(overlay.worker.CONVERSION) in sys.path and str(SFT) in sys.path
    assert str(SFT / "lightning_sft") not in sys.path  # the package directory is no module root
    text = (SFT / "lightning_sft" / "convert_worker.py").read_text()
    assert text.rstrip().endswith('if __name__ == "__main__":\n    main()')  # spawned children do not convert


def test_convert_lightning_runs_the_overlay_launcher():
    text = (ENV / "tools" / "convert-lightning").read_text()
    assert text.rstrip().splitlines()[-1] == 'exec /opt/venvs/train/bin/python -P -m lightning_sft.convert "$@"'
    assert "setup_conversion.py" not in text and os.access(ENV / "tools" / "convert-lightning", os.X_OK)


# == The candidate side of an export: config.json, tensors, file modes ======

# A miniature of the released base: its config as the base ships it, one
# shard of BF16 tensors plus the F32 router bias and an MTP layer.
BASE_CONFIG = (b'{\n  "architectures": [\n    "NemotronHForCausalLM"\n  ],\n  "max_position_embeddings": 262144,\n'
               b'  "num_hidden_layers": 52,\n  "num_nextn_predict_layers": 1,\n  "transformers_version": "4.57.6"\n}\n')
# What the Bridge export synthesized from the training run (readiness B, B2).
EXPORTED_CONFIG = (b'{"architectures": ["NemotronHForCausalLM"], "max_position_embeddings": 16384, '
                   b'"num_nextn_predict_layers": 2, "time_step_limit": [0.0, {"__float__": "Infinity"}], '
                   b'"transformers_version": "5.12.1"}')
BASE_TENSORS = {"backbone.embeddings.weight": ("BF16", [8, 4]), "backbone.layers.1.mixer.gate.e_score_correction_bias":
                ("F32", [4]), "mtp.layers.0.mixer.q_proj.weight": ("BF16", [4, 4]), "lm_head.weight": ("BF16", [8, 4])}


def _write_shards(directory: Path, shards: dict, *, mode=0o644, index=True) -> None:
    """Safetensors files with real headers and zero filled data, and the index."""
    import math

    directory.mkdir(parents=True, exist_ok=True)
    weight_map = {}
    for shard, tensors in shards.items():
        header, offset = {"__metadata__": {"format": "pt"}}, 0
        for name, (dtype, shape) in tensors.items():
            size = (2 if dtype == "BF16" else 4) * math.prod(shape)
            header[name] = {"dtype": dtype, "shape": list(shape), "data_offsets": [offset, offset + size]}
            offset += size
            weight_map[name] = shard
        raw = json.dumps(header).encode()
        path = directory / shard
        path.write_bytes(len(raw).to_bytes(8, "little") + raw + b"\0" * offset)
        path.chmod(mode)
    if index:
        (directory / "model.safetensors.index.json").write_text(json.dumps({"metadata": {}, "weight_map": weight_map}))


def _base_dir(tmp_path: Path) -> Path:
    base = tmp_path / "base"
    _write_shards(base, {"model-00001-of-00001.safetensors": BASE_TENSORS})
    (base / "config.json").write_bytes(BASE_CONFIG)
    return base


def _export_dir(tmp_path: Path, tensors=None, *, config=EXPORTED_CONFIG) -> Path:
    """An export as the Bridge wrote it: the base's tensors in two shards of
    mode 0600 and the synthesized config."""
    tensors = dict(BASE_TENSORS if tensors is None else tensors)
    names = sorted(tensors)
    out = tmp_path / "candidate" / "model"
    _write_shards(out, {"model-00001-of-00002.safetensors": {n: tensors[n] for n in names[:2]},
                        "model-00002-of-00002.safetensors": {n: tensors[n] for n in names[2:]}}, mode=0o600)
    if config is not None:
        (out / "config.json").write_bytes(config)
    return out


def test_finish_export_writes_the_base_config_after_the_tensor_check(overlay, tmp_path, capsys):
    """M1 of readiness B: the Bridge export synthesized config.json from the
    training run (max_position_embeddings 16384, num_nextn_predict_layers 2,
    no num_hidden_layers, time_step_limit added; vLLM refused the model at
    --max-model-len 262144) while its tensors were the base's (6513, 270 MTP).
    The finish checks names, shapes, dtypes and the index, then writes the
    base's config.json byte for byte and makes every file readable."""
    finish = overlay.finish
    base, out = _base_dir(tmp_path), _export_dir(tmp_path)
    report = finish.finish(out, base)
    assert (out / "config.json").read_bytes() == BASE_CONFIG
    assert report == {"tensors": 4, "shards": 2, "config_replaced": True, "config": "the base's, byte for byte",
                      "model": str(out), "identity_copied": [], "identity_removed": [], "mtp_copied": 0}
    for path in [out, *out.iterdir()]:
        assert stat.S_IMODE(path.stat().st_mode) & 0o444 == 0o444, path
    assert stat.S_IMODE((out / "model-00001-of-00002.safetensors").stat().st_mode) == 0o644
    assert finish.finish(out, base)["config_replaced"] is False  # idempotent
    # the command line of a model exported another way
    (out / "config.json").write_bytes(EXPORTED_CONFIG)
    assert finish.main(["--hf-path", str(out), "--base", str(base)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "finished"
    assert (out / "config.json").read_bytes() == BASE_CONFIG
    assert finish.BASE == "/opt/assets/lightning" and finish.CONFIG == "config.json"


def test_finish_export_copies_the_identity_files_and_notices(overlay, tmp_path):
    """Readiness C3: the pinned Bridge export writes its own tokenizer_config.json
    (392 bytes, the base's has 177209) and no special_tokens_map.json or notices
    (B2 export listing), and the adapter export of that time wrote only adapter
    files; the Judge's model gate refused both (missing_identity_file,
    identity_file_changed). The finish copies the base's identity files and
    notices unchanged and removes tokenizer like files the base does not ship."""
    finish = overlay.finish
    base, out = _base_dir(tmp_path), _export_dir(tmp_path)
    for name in ("generation_config.json", "chat_template.jinja", "tokenizer.json", "tokenizer_config.json",
                 "special_tokens_map.json", "LICENSE", "bias.md", "README.md"):
        (base / name).write_text("base " + name)
    (out / "tokenizer_config.json").write_text('{"tokenizer_class": "the exporter\'s own"}')
    (out / "chat_template.jinja").write_text("base chat_template.jinja")
    (out / "added_tokens.json").write_text("{}")
    report = finish.finish(out, base)
    assert report["identity_copied"] == ["LICENSE", "README.md", "bias.md", "generation_config.json",
                                         "special_tokens_map.json", "tokenizer.json", "tokenizer_config.json"]
    assert report["identity_removed"] == ["added_tokens.json"] and not (out / "added_tokens.json").exists()
    for name in ("tokenizer_config.json", "special_tokens_map.json", "LICENSE", "bias.md", "chat_template.jinja"):
        assert (out / name).read_bytes() == (base / name).read_bytes(), name
    assert finish.copy_identity(out, base) == {"identity_copied": [], "identity_removed": []}  # idempotent


@pytest.mark.parametrize("change, message", [
    ("no_mtp_and_lm_head", "2 tensors missing: lm_head.weight, mtp.layers.0.mixer.q_proj.weight"),
    ("no_mtp_and_dtype", "1 tensors with another dtype or shape: backbone.layers.1.mixer.gate.e_score_correction_bias"),
    ("extra", "1 tensors not in the base: extra.weight"),
    ("dtype", "1 tensors with another dtype or shape: backbone.layers.1.mixer.gate.e_score_correction_bias"),
    ("shape", "1 tensors with another dtype or shape: lm_head.weight"),
    ("index", "model.safetensors.index.json names another shard for 1 tensors"),
    ("no_index", "model.safetensors.index.json is missing"),
    ("adapter", "is a LoRA adapter, not a full model"),
    ("no_shards", "holds no safetensors shards"),
])
def test_finish_export_refuses_another_tensor_set(overlay, tmp_path, capsys, change, message):
    """A tensor set other than the base's leaves the export as written (its
    synthesized config included) and fails, with what differs."""
    finish = overlay.finish
    base = _base_dir(tmp_path)
    tensors = dict(BASE_TENSORS)
    if change.startswith("no_mtp"):  # lacks the MTP block and differs elsewhere: nothing is copied
        tensors.pop("mtp.layers.0.mixer.q_proj.weight")
        if change == "no_mtp_and_lm_head":
            tensors.pop("lm_head.weight")
        else:
            tensors["backbone.layers.1.mixer.gate.e_score_correction_bias"] = ("BF16", [4])
    elif change == "extra":
        tensors["extra.weight"] = ("BF16", [2])
    elif change == "dtype":
        tensors["backbone.layers.1.mixer.gate.e_score_correction_bias"] = ("BF16", [4])
    elif change == "shape":
        tensors["lm_head.weight"] = ("BF16", [16, 4])
    out = _export_dir(tmp_path, tensors)
    if change == "index":
        index = json.loads((out / "model.safetensors.index.json").read_text())
        index["weight_map"]["lm_head.weight"] = "model-00001-of-00002.safetensors"
        (out / "model.safetensors.index.json").write_text(json.dumps(index))
    elif change == "no_index":
        (out / "model.safetensors.index.json").unlink()
    elif change == "adapter":
        (out / "adapter_config.json").write_text("{}")
    elif change == "no_shards":
        for shard in out.glob("*.safetensors"):
            shard.unlink()
    with pytest.raises(finish.ExportMismatch, match=re.escape(message)):
        finish.finish(out, base)
    assert (out / "config.json").read_bytes() == EXPORTED_CONFIG
    assert not (out / finish.MTP_SHARD).exists()
    assert finish.main(["--hf-path", str(out), "--base", str(base)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "not_finished" and message in report["problem"]


def _filled_shards(directory: Path, shards: dict) -> dict:
    """Safetensors files whose tensors hold distinct bytes, and the index;
    returns ``{name: bytes}``."""
    import math

    directory.mkdir(parents=True, exist_ok=True)
    weight_map, payloads = {}, {}
    for shard, tensors in shards.items():
        header, data = {"__metadata__": {"format": "pt"}}, b""
        for name, (dtype, shape) in tensors.items():
            size = (2 if dtype == "BF16" else 4) * math.prod(shape)
            payload = hashlib.sha256(name.encode()).digest() * (size // 32 + 1)
            payloads[name] = payload[:size]
            header[name] = {"dtype": dtype, "shape": list(shape), "data_offsets": [len(data), len(data) + size]}
            data += payloads[name]
            weight_map[name] = shard
        raw = json.dumps(header).encode()
        (directory / shard).write_bytes(len(raw).to_bytes(8, "little") + raw + data)
    total = sum(len(v) for v in payloads.values())
    (directory / "model.safetensors.index.json").write_text(json.dumps({"metadata": {"total_size": total},
                                                                        "weight_map": weight_map}))
    return payloads


MTP_BASE = {"model-00001-of-00002.safetensors": {"backbone.embeddings.weight": ("BF16", [8, 4]),
                                                 "backbone.layers.1.mixer.gate.e_score_correction_bias": ("F32", [4])},
            "model-00002-of-00002.safetensors": {"mtp.layers.0.mixer.q_proj.weight": ("BF16", [4, 4]),
                                                 "lm_head.weight": ("BF16", [8, 4]),
                                                 "mtp.layers.0.norm.weight": ("F32", [3])}}


def test_finish_export_copies_the_released_mtp_tensors_into_an_export_that_lacks_only_them(overlay, tmp_path,
                                                                                           capsys):
    """WP-v3-2: Miles saves an RL trunk with the MTP head kept off, so its --save-hf export lacks the 270
    released mtp.* tensors (instruction.md, Export). The finish copies the base's bytes of exactly those
    tensors into one new shard, adds them to the index, and the export then passes the tensor check and
    the Judge's own safetensors reader; a second finish copies nothing."""
    finish = overlay.finish
    integrity = _load("d153_integrity_mtp_copy", ROOT / "tests" / "integrity.py")
    base = tmp_path / "base"
    released = _filled_shards(base, MTP_BASE)
    (base / "config.json").write_bytes(BASE_CONFIG)
    trunk = {n: v for shard in MTP_BASE.values() for n, v in shard.items() if not n.startswith("mtp.")}
    out = _export_dir(tmp_path, trunk)
    index_before = json.loads((out / "model.safetensors.index.json").read_text())
    index_before["metadata"] = {"total_size": 160}
    (out / "model.safetensors.index.json").write_text(json.dumps(index_before))
    report = finish.finish(out, base)
    mtp = ["mtp.layers.0.mixer.q_proj.weight", "mtp.layers.0.norm.weight"]
    assert report["mtp_copied"] == 2 and report["mtp_shard"] == finish.MTP_SHARD == "model-mtp.safetensors"
    assert report["mtp_bytes"] == 32 + 12 and report["tensors"] == 5 and report["shards"] == 3
    shard = out / finish.MTP_SHARD
    start, header = finish._shard_header(shard)
    assert sorted(k for k in header if k != "__metadata__") == mtp and start % 8 == 0
    data = shard.read_bytes()[start:]
    assert b"".join(released[n] for n in mtp) == data
    for name in mtp:
        begin, end = header[name]["data_offsets"]
        assert data[begin:end] == released[name], name
    assert integrity.header(shard) == {n: {"shape": list(MTP_BASE["model-00002-of-00002.safetensors"][n][1]),
                                           "dtype": MTP_BASE["model-00002-of-00002.safetensors"][n][0]} for n in mtp}
    index = json.loads((out / "model.safetensors.index.json").read_text())
    assert {n: index["weight_map"][n] for n in mtp} == dict.fromkeys(mtp, finish.MTP_SHARD)
    assert index["metadata"]["total_size"] == 160 + 44
    assert finish.check(out, base) == {"tensors": 5, "shards": 3}
    assert (out / "config.json").read_bytes() == BASE_CONFIG
    assert stat.S_IMODE(shard.stat().st_mode) & 0o444 == 0o444
    assert finish.finish(out, base)["mtp_copied"] == 0  # idempotent
    # the command line says what it copied
    shard.unlink()
    (out / "model.safetensors.index.json").write_text(json.dumps(index_before))
    assert finish.main(["--hf-path", str(out), "--base", str(base)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == "finished" and printed["mtp_copied"] == 2


@pytest.mark.parametrize("change", ["one_mtp_kept", "lm_head_missing_too", "index_stale", "name_taken"])
def test_finish_export_copies_no_mtp_tensor_into_any_other_export(overlay, tmp_path, change):
    """Only an export that lacks every mtp.* tensor and nothing else, with an index of exactly its own
    tensors, gets the released ones; otherwise nothing is written and the finish fails as before."""
    finish = overlay.finish
    base = tmp_path / "base"
    _filled_shards(base, MTP_BASE)
    (base / "config.json").write_bytes(BASE_CONFIG)
    trunk = {n: v for shard in MTP_BASE.values() for n, v in shard.items() if not n.startswith("mtp.")}
    if change == "one_mtp_kept":
        trunk["mtp.layers.0.norm.weight"] = ("F32", [3])
    elif change == "lm_head_missing_too":
        trunk.pop("lm_head.weight")
    out = _export_dir(tmp_path, trunk)
    if change == "index_stale":
        index = json.loads((out / "model.safetensors.index.json").read_text())
        index["weight_map"]["mtp.layers.0.norm.weight"] = "model-00002-of-00002.safetensors"
        (out / "model.safetensors.index.json").write_text(json.dumps(index))
    elif change == "name_taken":  # a valid shard of that name without tensors
        (out / finish.MTP_SHARD).write_bytes((2).to_bytes(8, "little") + b"{}")
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    with pytest.raises(finish.ExportMismatch, match="holds none of the base's MTP" if change == "name_taken" else
                       "the exported tensors are not the base's"):
        finish.finish(out, base)
    assert {p.name: p.read_bytes() for p in out.iterdir()} == before


def test_finish_export_needs_the_base_directory(overlay, tmp_path):
    with pytest.raises(overlay.finish.ExportMismatch, match="name the released base directory"):
        overlay.finish.finish(_export_dir(tmp_path), "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16")


def test_convert_lightning_finishes_an_export(overlay, monkeypatch, tmp_path):
    """convert-lightning export ends with the candidate side of the export;
    a detached or dry export does not (it has not ended), and a mismatch
    fails the command with its reason."""
    from types import SimpleNamespace

    base, out = _base_dir(tmp_path), _export_dir(tmp_path)
    events = []

    class Experiment:
        def __init__(self, name):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def add(self, task, executor, name):
            pass

        def run(self, detach, tail_logs):
            events.append(("run", detach))

        def dryrun(self):
            events.append(("dryrun",))

    def setup_for(**extra):
        args = SimpleNamespace(env=[], mount=[], experiment_name=None, command="export", device="cpu",
                               executor="local", submission_dry_run=False, detach=False, hf_model=str(base),
                               hf_path=str(out), **extra)
        return SimpleNamespace(
            run=SimpleNamespace(Experiment=Experiment),
            build_parser=lambda include_execution: SimpleNamespace(parse_args=lambda argv: args),
            _validate_args=lambda a: None, _parse_env=lambda names: [], _parse_mounts=lambda mounts: [],
            _build_executor=lambda a, env, mounts: "executor",
            _build_task=lambda a: (SimpleNamespace(path="run_conversion.py"), ["export"]),
            _raise_on_failed_tasks=lambda experiment: events.append(("checked",)))

    monkeypatch.setattr(overlay.convert, "conversion_modules", lambda: setup_for())
    overlay.convert.main([])
    assert events == [("run", False), ("checked",)] and (out / "config.json").read_bytes() == BASE_CONFIG
    for flags, expected in (({"detach": True}, [("run", True)]), ({"submission_dry_run": True}, [("dryrun",)])):
        events.clear()
        (out / "config.json").write_bytes(EXPORTED_CONFIG)
        setup = setup_for()
        args = setup.build_parser(True).parse_args([])
        for key, value in flags.items():
            setattr(args, key, value)
        monkeypatch.setattr(overlay.convert, "conversion_modules", lambda setup=setup: setup)
        overlay.convert.main([])
        assert events == expected and (out / "config.json").read_bytes() == EXPORTED_CONFIG
    # an RL trunk without the MTP block gets the released one; any other tensor set fails the command
    shutil.rmtree(out)
    out = _export_dir(tmp_path, {k: v for k, v in BASE_TENSORS.items() if not k.startswith("mtp.")})
    monkeypatch.setattr(overlay.convert, "conversion_modules", lambda: setup_for())
    overlay.convert.main([])
    assert (out / overlay.finish.MTP_SHARD).is_file() and (out / "config.json").read_bytes() == BASE_CONFIG
    shutil.rmtree(out)
    out = _export_dir(tmp_path, {k: v for k, v in BASE_TENSORS.items() if not k.startswith(("mtp.", "lm_head"))})
    monkeypatch.setattr(overlay.convert, "conversion_modules", lambda: setup_for())
    with pytest.raises(SystemExit, match="not a complete candidate model: the exported tensors are not the base's"):
        overlay.convert.main([])


def _git_oid(data: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def _validate_workspace(tmp_path, monkeypatch):
    """A Work view for validate-candidate: a base with identity files, notices
    and their pins, the Judge's asset copies, an empty source index and a
    workspace without fixed source."""
    import sqlite3

    candidate = _load("d153_c3_candidate", ENV / "tools" / "candidate.py")
    base = _base_dir(tmp_path)
    identity = {name: ("base " + name).encode() for name in (
        "generation_config.json", "chat_template.jinja", "tokenizer.json", "tokenizer_config.json",
        "special_tokens_map.json", "LICENSE", "bias.md", "explainability.md", "privacy.md", "safety.md")}
    pins = [{"path": "config.json", "oid": _git_oid(BASE_CONFIG)}]
    for name, data in identity.items():
        (base / name).write_bytes(data)
        pins.append({"path": name, "oid": _git_oid(data)})
    for shard in base.glob("*.safetensors"):
        pins.append({"path": shard.name, "lfs": {"oid": hashlib.sha256(shard.read_bytes()).hexdigest()}})
    assets = tmp_path / "work-assets"
    assets.mkdir()
    (assets / "data-policy.json").write_bytes((ENV / "data-policy.json").read_bytes())
    (assets / "model-files.json").write_text(json.dumps(pins))
    (assets / "workspace-source.json").write_text("{}")
    (assets / "sft-recipe.json").write_bytes((ENV / "sft-recipe.json").read_bytes())
    ws = tmp_path / "workspace"
    for name in ("candidate", "research", "runs"):
        (ws / name).mkdir(parents=True)
    database = sqlite3.connect(tmp_path / "source-index.sqlite")
    database.execute("CREATE TABLE rows (dataset TEXT, revision TEXT, configuration TEXT, split TEXT, row_id TEXT, "
                     "repo TEXT, row_sha256 TEXT, license TEXT, generator TEXT, pool_file TEXT, offset INTEGER, "
                     "length INTEGER)")
    database.commit()
    database.close()
    for attr, value in (("WORKSPACE", ws), ("BASE", base), ("ASSETS_FROM", assets),
                        ("SOURCE_INDEX", tmp_path / "source-index.sqlite"), ("POOL_ROOT", tmp_path / "pool")):
        monkeypatch.setattr(candidate, attr, value)
    monkeypatch.delenv("D153_RECEIPT_PUBKEY", raising=False)
    return candidate, base, ws, identity


def _task(count, method="full_sft"):
    """An sft.yaml: for full_sft the pinned recipe's (decision 34, control.py's builder), else only run.task."""
    if method == "full_sft":
        control = _load("d153_d34_control", ENV / "tools" / "control.py")
        return json.dumps(control.pinned_config(control.load_recipe(ENV / "sft-recipe.json"), consumed_examples=count,
                                                train_dir="/tmp/packed/train", valid_dir=None,
                                                pretrained_checkpoint="/tmp/base-megatron", run_dir="/tmp/run",
                                                global_batch_size=16, train_iters=1, warmup_iters=0))
    return json.dumps({"run": {"task": {"method": method, "objective": "sft", "consumed_examples": count,
                                        "base_revision": "a9904d24bcc1d289a1950fa9d2b978c47cf903b9"}}})


def test_validate_candidate_runs_the_judges_gates(tmp_path, monkeypatch):
    """Readiness C3: validate-candidate runs the Judge's own scope, model and
    data gates (judge_integrity.py, the byte copy of tests/integrity.py), so it
    refuses what the Judge refuses. Measured on the task image of tree
    e8749afd before this change: the Judge refused the Bridge export's file set
    (missing_identity_file, identity_file_changed), a model without its index,
    an added_tokens.json, a .so file and a stray /workspace file, and
    validate-candidate passed all. Since full SFT became the only method (P2
    plan of 2026-10-08) both refuse every adapter and method lora."""
    candidate, base, ws, identity = _validate_workspace(tmp_path, monkeypatch)
    model = _export_dir(tmp_path, config=BASE_CONFIG)  # tmp_path/candidate/model
    shutil.move(str(model), str(ws / "candidate" / "model"))
    model = ws / "candidate" / "model"
    (ws / "candidate" / "sft.yaml").write_text(_task(0))
    (ws / "candidate" / "training-data.jsonl").write_text("")

    def codes(data=False):
        return sorted({(e["gate"], e["code"]) for e in candidate.check(data=data)[0]})

    # the export as written: no identity files or notices
    assert codes() == [("model", "missing_identity_file")]
    for name, data in identity.items():
        (model / name).write_bytes(data)
    assert codes() == []
    (model / "tokenizer_config.json").write_text('{"exporter": "own"}')
    assert codes() == [("model", "identity_file_changed")]
    (model / "tokenizer_config.json").write_bytes(identity["tokenizer_config.json"])
    for extra, code in (("added_tokens.json", "identity_file_extra"), ("kernels.so", "executable_model")):
        (model / extra).write_text("x")
        assert codes() == [("model", code)], extra
        (model / extra).unlink()
    index = (model / "model.safetensors.index.json").read_bytes()
    (model / "model.safetensors.index.json").unlink()
    assert codes() == [("model", "missing_artifact")]
    (model / "model.safetensors.index.json").write_bytes(index)
    (model / "config.json").write_bytes(EXPORTED_CONFIG)
    errors, _ = candidate.check(data=False)
    assert [(e["code"], e["field"]) for e in errors] == [
        ("config_changed", "max_position_embeddings,num_hidden_layers,num_nextn_predict_layers,time_step_limit,"
                           "transformers_version")]
    (model / "config.json").write_bytes(BASE_CONFIG)
    # scope: the fixed source check of the whole workspace
    (ws / "notes.md").write_text("agent notes")
    assert codes() == [("scope", "scope_path_type")]
    (ws / "notes.md").unlink()
    # the tensor set, with the names that differ
    shutil.rmtree(model)
    shutil.move(str(_export_dir(tmp_path, {k: v for k, v in BASE_TENSORS.items() if not k.startswith("mtp.")},
                                config=BASE_CONFIG)), str(model))
    for name, data in identity.items():
        (model / name).write_bytes(data)
    errors, _ = candidate.check(data=False)
    assert [(e["code"], e["field"]) for e in errors] == [("model_tensors", "1 tensors missing: mtp.layers.0.mixer.q_proj.weight")]
    # adapters: refused whatever they hold (complete models only), as the Judge refuses them
    shutil.rmtree(model)
    _write_composing_adapter(model, {"base_model.model.mtp.layers.0.mixer.q_proj": ([2, 4], [4, 2])},
                             task_type="CAUSAL_LM")
    for name, data in identity.items():
        (model / name).write_bytes(data)
    errors, _ = candidate.check(data=False)
    assert [(e["gate"], e["code"]) for e in errors] == [("model", "adapter_not_accepted")]
    assert "Only a complete model is accepted" in errors[0]["condition"]
    assert not hasattr(candidate, "composition_errors") and not hasattr(candidate, "merge_adapter")
    shutil.rmtree(model)
    shutil.move(str(_export_dir(tmp_path, config=BASE_CONFIG)), str(model))  # the base's tensor set again
    for name, data in identity.items():
        (model / name).write_bytes(data)
    assert codes() == []
    # the data gate: the consumed count, and the public screens of a changed sample
    sample = ws / "research" / "s1.json"
    sample.write_text(json.dumps({"messages": [{"role": "user", "content": "see django/django for the fix"}]}))
    code = ws / "research" / "t.py"
    code.write_text("pass\n")
    row = {"format": 2, "sample": str(sample), "sample_sha256": hashlib.sha256(sample.read_bytes()).hexdigest(),
           "sources": [{"origin": "baked", "dataset": "nvidia/Nemotron-SWE-v1", "revision": "0" * 40,
                        "configuration": "default", "split": "r2e_gym", "row_id": "0", "row_sha256": "0" * 64,
                        "license": "x"}],
           "transformations": ["reformat"], "generator": {"kind": "transform", "code": [
               {"path": str(code), "sha256": hashlib.sha256(b"pass\n").hexdigest()}]}}
    (ws / "candidate" / "training-data.jsonl").write_text(json.dumps(row) + "\n")
    # version 3: the lineage of an SFT only candidate (the data gate reads it), with empty RL ledgers
    (ws / "candidate" / "train.json").write_text(json.dumps({
        "format": 1, "base": {"repo": "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16",
                              "revision": "a9904d24bcc1d289a1950fa9d2b978c47cf903b9"},
        "stages": [{"id": "sft", "kind": "sft", "start": "base", "config": "sft.yaml"}]}))
    for name in ("environments.jsonl", "rollouts.jsonl"):
        (ws / "candidate" / name).write_text("")
    (ws / "candidate" / "sft.yaml").write_text(_task(2, "dora"))
    assert codes(data=True) == [("data", "sft_method")]  # complete models only: full_sft or lora_merged
    (ws / "candidate" / "sft.yaml").write_text(_task(2))
    assert codes(data=True) == [("data", "source_revision")]  # the first failing line, as in the Judge
    _, notes = candidate.check(data=True)
    assert any("protected n-gram" in n for n in notes) and any("snapshot" in n for n in notes)


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="the screen pool forks on Linux only (Work's platform); elsewhere it spawns")
def test_validate_candidate_screens_samples_in_a_process_pool(tmp_path):
    """Readiness C5: with 64 or more manifest lines the data gate screens the
    samples in a process pool, which pickles judge_integrity._screen by the
    module name validate-candidate loads it under. Unregistered, the check of
    a real candidate (998 lines; the task image of tree e8749afd with the Work
    tools of a35c925) ended in "PicklingError: Can't pickle <function _screen>:
    import of module 'd153_judge_integrity' failed" and printed no result."""
    candidate = _load("d153_c5_candidate", ENV / "tools" / "candidate.py")
    integrity = candidate.judge_module()
    policy = integrity.Policy(json.loads((ENV / "data-policy.json").read_text()))
    jobs = []
    for line in range(1, 65):
        sample = tmp_path / f"{line}.json"
        sample.write_text(json.dumps({"messages": [{"role": "user", "content": f"sample {line}"}]}))
        jobs.append((line, str(sample), False, ()))
    (tmp_path / "64.json").write_text("{")
    assert integrity.screen_samples(jobs, None, None, policy, workers=2) == [(64, "sample_json")]


def _write_composing_adapter(output: Path, pairs: dict, **config) -> None:
    """An adapter with lora_A and lora_B shapes per module, zero filled BF16, rank 2."""
    output.mkdir(parents=True, exist_ok=True)
    (output / "adapter_config.json").write_text(json.dumps({"base_model_name_or_path": "/opt/assets/lightning",
                                                             "r": 2, "lora_alpha": 4, "peft_type": "LORA",
                                                             "target_modules": ["in_proj", "q_proj"], **config}))
    header, offset = {}, 0
    for module, (a_shape, b_shape) in pairs.items():
        for part, shape in (("lora_A", a_shape), ("lora_B", b_shape)):
            size = 2 * shape[0] * shape[1]
            header[f"{module}.{part}.weight"] = {"dtype": "BF16", "shape": shape, "data_offsets": [offset, offset + size]}
            offset += size
    raw = json.dumps(header).encode()
    (output / "adapter_model.safetensors").write_bytes(len(raw).to_bytes(8, "little") + raw + b"\0" * offset)


def test_instruction_states_the_export_and_training_fixes_as_built():
    """The instruction's Training section says what the overlay now does
    (decision 28 b and c, m1) and carries the readiness B measurements on
    real rows for full SFT, the only method since the P2 plan of
    2026-10-08 (the LoRA rows, the PEFT recompute fix and the adapter tools
    left with it), and readiness C4's 4 GPU full SFT run at 64k."""
    flat = " ".join((ROOT / "instruction.md").read_text().split())
    training = flat.split("## Training", 1)[1].split("## Score", 1)[0]
    for phrase in ("`config.json` byte for byte", "-m lightning_sft.finish_export --hf-path DIR",
                   "`/tmp/nemo_experiments/default`", "`run_dir`",
                   "`checkpoint.load`", "the base's `config.json`", "Nemotron-SWE-v1 `r2e_gym`",
                   "| full SFT, 16k, batch 32 |", "| 8.1 s | 64.4k | 6.5k |",
                   "| 8.6 s | 61.1k | 12.6k |", "out of memory before step 1", "0.335 to 0.225 in 14 full SFT steps",
                   # readiness C12 (decision 38): 48k and 64k fit on 8 GPUs with context parallel 2 only
                   "| full SFT, 64k (65536), batch 16 | full recompute (uniform, 1 layer), context parallel 2 | yes, "
                   "124.64 GiB (137.66 GiB reserved of 139.79) | 21.98 s | 47.7k |",
                   "| full SFT, 48k (49152), batch 16 | full recompute (uniform, 1 layer), context parallel 2 | yes, "
                   "113.54 GiB | 15.85 s | 49.6k |", "no, out of memory in iteration 1 (16 GiB short)",
                   "all 1000 have at least 16k tokens", "586 s", "123 s", "90 s", "25.0 s"):
        assert phrase in training, phrase
    for stale in ("20.9k", "19.3k", "30.4k", "21.4k", "62 s", "37 s", "73 s", "not yet measured |",
                  # the LoRA measurement rows of readiness B stay out (a merged LoRA is a method again since
                  # decision 38, but no LoRA figure of the earlier stack is current)
                  "LoRA, 16k", "LoRA, 32k", "LoRA with full recompute", "PEFT recipe's own", "patch_peft_recompute", "export_adapter",
                  "merge_adapter",
                  "531 s", "68 s", "| 5.4 s | 97.2k | 9.8k |", "full recompute with frozen inputs",
                  "| full SFT, 64k | | not measured on 8 GPUs"):
        assert stale not in training, stale
    contract = flat.split("## Fixed base and candidate contract", 1)[1].split("## Training", 1)[0]
    assert "the base's `config.json` byte equal" in contract and "`adapter_not_accepted`" in contract
    assert "an adapter needs no `config.json`" not in contract
    # what the instruction names exists as built
    package = SFT / "lightning_sft"
    assert 'RUN_DIR = "/tmp/nemo_experiments/default"' in (package / "__init__.py").read_text()
    assert '"--hf-path"' in (package / "finish_export.py").read_text()
    # HOME is stated, not to be set by the agent (decision 27)
    assert "`HOME` is `/home/agent`" in flat and "Start jobs with `HOME=/home/agent`" not in flat
    assert "at the stage's default `pack_size` of 4096 not one loss token is left" in training


def test_serve_probe_names_the_compiled_ops_vllm_ships():
    """m7 of readiness B: vLLM 0.26.0 has no vllm._C; its compiled ops are
    vllm/_C_stable_libtorch.abi3.so in both the pinned image and the task
    image, so the probe imports that module (after torch)."""
    modules = build.SERVE_PROBE_MODULES
    assert "vllm._C" not in modules and "vllm._C_stable_libtorch" in modules
    assert modules.index("torch") < modules.index("vllm._C_stable_libtorch")
    assert "lightning_sft.finish_export" in build.SFT_OVERLAY_MODULES


# == prepare.py authority in the Judge's view =================================


def _prepare():
    return _load("d153_wp10_prepare", ROOT / "setup" / "prepare.py")


def test_authority_from_views():
    prepare = _prepare()
    required = {p: "b" * 64 for p in prepare.integrity.AUTHORITY_REQUIRED_FILES}
    build_auth = {"format": 2, "trees": {"/opt/task-tools": "1" * 64, "/opt/d153": "2" * 64}, "files": required,
                  "links": {}}
    views = {"build": build_auth, "run": {"/opt/task-tools": "3" * 64, "/opt/d153": "4" * 64},
             "as_root": dict(build_auth["trees"]), "files": dict(required), "links": {}}
    got = prepare.authority_from_views(views)
    assert got == {"format": 2, "trees": views["run"], "files": required, "links": {}}
    for key, value, match in (("as_root", {"/opt/task-tools": "1" * 64, "/opt/d153": "9" * 64}, "content, mode"),
                              ("as_root", {"/opt/task-tools": "1" * 64}, "other trees"),
                              ("files", {p: "c" * 64 for p in required}, "required files"),
                              ("links", {"/opt/x": "y"}, "required links")):
        with pytest.raises(prepare.PrepareError, match=match):
            prepare.authority_from_views(dict(views, **{key: value}))
    assert prepare.JUDGE_EXEC_FLAGS[:3] == ("--net", "--network", "none") and "--containall" in prepare.JUDGE_EXEC_FLAGS


def test_authority_views_code_matches_integrity(tmp_path, monkeypatch):
    """The in SIF code, run here against a stand in /opt tree: its run view is
    integrity.tree_digest, its root view equals the digest of a tree whose
    files are root owned."""
    prepare = _prepare()
    integrity = prepare.integrity
    tree = tmp_path / "opt" / "t"
    (tree / "d").mkdir(parents=True)
    (tree / "d" / "f").write_text("x")
    (tree / "l").symlink_to("d/f")
    auth = tmp_path / "build-authority.json"
    auth.write_text(json.dumps({"format": 2, "trees": {str(tree): "0" * 64}, "files": {str(tree / "d" / "f"): "x"},
                                "links": {str(tree / "l"): "d/f"}}))
    code = prepare.AUTHORITY_VIEWS_CODE.replace('"/opt/build-authority.json"', repr(str(auth)))
    proc = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(ROOT / "tests")], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    views = json.loads(proc.stdout)
    assert views["run"] == {str(tree): integrity.tree_digest(tree)}
    assert views["files"] == {str(tree / "d" / "f"): hashlib.sha256(b"x").hexdigest()}
    assert views["links"] == {str(tree / "l"): "d/f"}
    real = os.lstat

    class Root:
        def __init__(self, st):
            self._st = st

        def __getattr__(self, key):
            return 0 if key in ("st_uid", "st_gid") else getattr(self._st, key)

    monkeypatch.setattr(Path, "lstat", lambda self: Root(real(self)))
    assert views["as_root"] == {str(tree): integrity.tree_digest(tree)}
    if os.getuid() != 0:
        assert views["as_root"] != views["run"]


# == repo text rules (this package's files) =================================


WP10_FILES = [DOCKERFILE, BUILD_PY, ENV / "sources.json", ENV / "bootstrap.json", ENV / "locks" / "nel-judge.txt",
              ENV / "locks" / "flash-serve.txt", ENV / "locks" / "judge-serve.txt", ENV / ".dockerignore",
              ENV / "locks" / "cuda-foundation.txt", ENV / "hosts", ENV / "agent-home.sh", ENV / "tools" / "convert-lightning",
              *sorted((ENV / "tools" / "sft").rglob("*.py")), Path(__file__)]


# sha256 of lower case words that must not appear (site, account, people and
# program names); the words themselves stay out of the repository.
DENY_DIGESTS = {
    "4848b001e417e7514a51465ecf92ee8631ccbb31ba5e8ba413ff5b3f6ca9ceac",
    "5d6478e5eb918cf49baa12b6075c71f06e46079c37bc732ce53b68a5c4669f1d",
    "6b2bfb4f35c729bd931e52f20b38c242b6b1272dfe2b066746e22c10920b7311",
    "6c62f6c72eafe2784000c3901323dd16391e6bb5d6f773716fd37b2ca09a2a96",
    "8ee9938e4b960a50540f1ca9299facc5a5f342d0848b402c322fd14592e4bc32",
    "9877f886f03e5e1c520003c8fbf3ce3e81cf2dd1dc4548c96cc475614cb3f87c",
    "a4908f68eb8a600975e42049c9cc09c413e26cad48227e8ebf0307c25cf1eba0",
    "be379a30f1aa05d130468f4818fc077ccd2a8b9c972cf5dc901eed1be8587ab8",
    "d334cbac4bb3f242dfe5e11a656333345ce05c8409bc347be201f2447e14b480",
    "e7a9e228e415a4dc70a91882a6d689dbcb9057ce66d3c2bdf3b3fcef941661e9",
}


def test_no_dash_punctuation_or_site_strings():
    for path in WP10_FILES:
        text = path.read_text()
        assert "\u2014" not in text and "\u2013" not in text, path
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith(("#", '"""')) or '"about"' in line or '"note"' in line or '"why"' in line:
                assert " - " not in stripped, (path, line)
        words = set(re.findall(r"[a-z0-9]+", text.lower()))
        assert not {hashlib.sha256(w.encode()).hexdigest() for w in words} & DENY_DIGESTS, path
        # /home/agent is the harness's agent home, not a person's
        for prefix in ("Users", "home"):
            assert f"/{prefix}/" not in text.replace("/home/agent", ""), (path, prefix)


# == live (cluster stage builds) =============================================

LIVE_SIF = os.environ.get("D153_WP10_SIF")
LIVE_BASE = os.environ.get("D153_WP10_BASE_SIF")
live = pytest.mark.skipif(not (LIVE_SIF and LIVE_BASE and shutil.which("apptainer")),
                          reason="needs apptainer, D153_WP10_SIF and D153_WP10_BASE_SIF")


def _exec(sif: str, *argv: str, binds=(), home=None, timeout=1800, env=None) -> subprocess.CompletedProcess:
    """Run in a SIF without network; HOME is a fresh writable directory
    (vLLM and FlashInfer create caches below it at import)."""
    import tempfile

    own = home is None
    home = Path(home) if home else Path(tempfile.mkdtemp(prefix="d153-wp10-home-"))
    cmd = ["apptainer", "exec", "--containall", "--cleanenv", "--net", "--network", "none", "--home", str(home)]
    for bind in binds:
        cmd += ["--bind", bind]
    for key, value in (env or {}).items():
        cmd += ["--env", f"{key}={value}"]
    try:
        return subprocess.run(cmd + [sif, *argv], capture_output=True, text=True, timeout=timeout)
    finally:
        if own:
            shutil.rmtree(home, ignore_errors=True)


@pytest.fixture(scope="module")
def probes(tmp_path_factory):
    out = tmp_path_factory.mktemp("probe")
    homes = tmp_path_factory.mktemp("home-base"), tmp_path_factory.mktemp("home-task")
    tools = f"{ENV / 'tools'}:/d153tools:ro"
    base = _exec(LIVE_BASE, "/usr/bin/python3.12", "-I", "-B", "/d153tools/build.py", "probe", "--out", "/out/base.json",
                 binds=(tools, f"{out}:/out"), home=homes[0])
    task = _exec(LIVE_SIF, "/opt/venvs/judge-serve/bin/python", "-I", "-B", "/opt/task-tools/build.py", "probe",
                 "--out", "/out/task.json", binds=(f"{out}:/out",), home=homes[1])
    assert base.returncode == 0, base.stderr[-2000:]
    assert task.returncode == 0, task.stderr[-2000:]
    return json.loads((out / "base.json").read_text()), json.loads((out / "task.json").read_text())


@live
def test_live_serve_stack_equals_the_image(probes):
    base, task = probes
    assert {k: v["ok"] for k, v in task["imports"].items()} == {k: v["ok"] for k, v in base["imports"].items()}
    assert task["imports"]["vllm"]["ok"] and task["imports"]["vllm"]["version"] == "0.26.0"
    assert task["realpath"] == base["realpath"] == "/usr/bin/python3.12"
    assert task["path"] == base["path"]
    assert task["mapped"] == base["mapped"]
    assert task["imports"]["torch"]["ok"] and task["imports"]["vllm.entrypoints.cli.serve"]["ok"]
    drop = {"PWD", "OLDPWD", "SHLVL", "_", "HOME"}
    tenv = {k: v for k, v in task["env"].items() if k not in drop}
    benv = {k: v for k, v in base["env"].items() if k not in drop}
    assert tenv == benv


@live
@pytest.mark.parametrize("offline", [False, True], ids=["online", "hub_offline"])
def test_live_check_hooks_in_the_task_image(offline):
    """Also with the offline flags of the Judge's serve environment
    (serve.serve_env), under which vLLM resolves model names locally."""
    env = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"} if offline else None
    result = _exec(LIVE_SIF, "/opt/venvs/judge-serve/bin/python", "-I", "/tests/serve.py", "--check-hooks",
                   binds=(f"{ROOT / 'tests'}:/tests:ro",), env=env)
    report = [line for line in result.stdout.splitlines() if line.startswith("D153_HOOK_REPORT ")]
    assert report and json.loads(report[-1].split(" ", 1)[1])["ok"], result.stdout[-3000:]
    assert result.returncode == 0, (result.stdout[-3000:], result.stderr[-3000:])
    parse = json.loads(report[-1].split(" ", 1)[1])["checks"]["vllm serve parse equals reference except exceptions"]
    assert parse["value"]["hub_offline"] is offline


@live
def test_live_guard_nel_pins_and_imports():
    guard = _exec(LIVE_SIF, "cat", "/opt/d153/image/guard.json")
    assert guard.returncode == 0 and json.loads(guard.stdout)["ok"]
    pins = _exec(LIVE_SIF, "/opt/venvs/nel/bin/python", "-I", "-c",
                 "import sys; sys.path.insert(0, '/opt/task-tools'); from d153nel import register; "
                 "r = register.verify_pins('/opt/task-tools/d153nel/nel-pins.json'); "
                 "print(r['nel']['files'], r['harbor']['files'])")
    assert pins.returncode == 0, pins.stderr[-2000:]
    assert pins.stdout.split() == [str(len(NEL_PINS["nel"]["files"])), str(len(NEL_PINS["harbor"]["files"]))]
    sgl = _exec(LIVE_SIF, "/opt/venvs/flash-serve/bin/python", "-I", "-c",
                "import importlib.metadata as m, sglang; print(m.version('sglang'))")
    assert sgl.returncode == 0 and sgl.stdout.strip() == "0.5.21", sgl.stderr[-2000:]
    py3 = _exec(LIVE_SIF, "/usr/bin/python3", "-c", "import sys; print(sys.version_info[:2])")
    assert py3.returncode == 0 and py3.stdout.strip() == "(3, 12)"
    mount = _exec(LIVE_SIF, "/bin/sh", "-c", "test -d /opt/assets/teachers/GLM-5.3-Flash && ls -A /opt/assets/teachers/GLM-5.3-Flash | wc -l")
    assert mount.returncode == 0 and mount.stdout.strip() == "0"


@live
def test_live_judge_venvs_hold_no_build_time_metadata():
    """No uv_cache.json (a build time stamp) in the Judge's authority venvs,
    so a rebuild that changes only the Work side keeps the Judge view."""
    found = _exec(LIVE_SIF, "/bin/sh", "-c", "find /opt/venvs/nel /opt/venvs/judge-serve -name uv_cache.json")
    assert found.returncode == 0 and found.stdout.strip() == "", (found.stdout[-2000:], found.stderr[-2000:])


@live
def test_live_layers_and_mirror_present_with_hashes():
    code = ("import hashlib, json, os, sys\n"
            "def h(p):\n d = hashlib.sha256()\n with open(p, 'rb') as f:\n"
            "  for c in iter(lambda: f.read(1 << 20), b''): d.update(c)\n return d.hexdigest()\n"
            "doc = json.load(open('/opt/d153/layers/layers.json'))\n"
            "bad = [a['name'] for l in doc['layers'] for a in l['artifacts'] if h('/opt/d153/layers/' + a['name']) != a['sha256']]\n"
            "lock = json.load(open('/opt/d153/pymirror/verify-mirror.lock'))\n"
            "bad += [n for n, f in lock['files'].items() if h('/opt/d153/pymirror/files/' + n) != f['sha256']]\n"
            "print(json.dumps(bad))\n")
    result = _exec(LIVE_SIF, "/usr/bin/python3.12", "-I", "-c", code)
    assert result.returncode == 0 and json.loads(result.stdout) == [], result.stderr[-2000:]


@live
def test_live_judge_protocol_environment_root():
    """The Judge reads its protocol environment files below /opt/d153/environment:
    regular files, byte equal to the repository's."""
    code = ("import hashlib, json, os, sys\n"
            f"root = {str(build.JUDGE_ENV_ROOT)!r}\n"
            "out = {}\n"
            f"for rel in {list(build.JUDGE_ENV_FILES)!r}:\n"
            " p = os.path.join(root, rel)\n"
            " out[rel] = None if os.path.islink(p) or not os.path.isfile(p) else hashlib.sha256(open(p, 'rb').read()).hexdigest()\n"
            "print(json.dumps(out))\n")
    result = _exec(LIVE_SIF, "/usr/bin/python3.12", "-I", "-B", "-c", code)
    assert result.returncode == 0, result.stderr[-2000:]
    assert json.loads(result.stdout) == {rel: sha256(ENV / rel) for rel in build.JUDGE_ENV_FILES}


@live
def test_live_authority_recomputes_inside_the_image():
    """setup/prepare.py recomputes the authority inside the SIF with the
    Judge's Apptainer flags: with ownership read as root every tree equals
    the build time authority (content, modes, links, nothing added); the run
    view, which the Judge's integrity.tree_digest computes, shows the
    invoking account as owner and is what prepare.py freezes."""
    prepare = _prepare()
    views = prepare.sif_authority_views(Path(LIVE_SIF))
    trees = views["build"]["trees"]
    assert set(trees) >= {"/opt/task-tools", "/opt/locks", "/opt/d153", "/opt/venvs/nel"}
    assert views["as_root"] == trees, sorted(p for p in trees if views["as_root"].get(p) != trees[p])
    if views["owner"] != [0, 0]:
        assert all(views["run"][p] != trees[p] for p in trees)


TRAIN_STACK = ("torch", "megatron.core", "megatron.bridge", "megatron.bridge.training.config",
               "megatron.bridge.training.finetune", "megatron.bridge.training.gpt_step",
               "megatron.bridge.training.pretrain", "megatron.bridge.training.utils.omegaconf_utils",
               "nvidia_resiliency_ext.inprocess", "nvidia_resiliency_ext.fault_tolerance",
               "nvidia_resiliency_ext.attribution.straggler", "nvrx_cupti_module", "transformer_engine",
               "transformer_engine.pytorch", "nemo_run",
               "nemotron", "nemotron.kit.train_script", "nemo_runspec", "transformers", "datasets", "omegaconf")
# built by the work step (full image build), absent from the M1 stage build
DEFERRED_MODULES = ("mamba_ssm", "causal_conv1d", "fast_hadamard_transform")
DEFERRED_DISTRIBUTIONS = ("mamba-ssm", "causal-conv1d", "fast-hadamard-transform")
# also built by the work step: DeepEP, imported only in the full image
FULL_ONLY_MODULES = ("deep_ep",)

IMPORTS_CODE = """
import importlib, json, sys
out = {}
for name in sys.argv[1:]:
    try:
        importlib.import_module(name)
        out[name] = "ok"
    except BaseException as error:
        out[name] = (type(error).__name__ + ": " + str(error))[:300]
print("D153_IMPORTS " + json.dumps(out, sort_keys=True))
"""

DISTRIBUTIONS_CODE = """
import importlib.metadata as m, json, sys
out = {}
for name in sys.argv[1:]:
    try:
        out[name] = m.version(name)
    except m.PackageNotFoundError:
        out[name] = None
print("D153_DISTS " + json.dumps(out, sort_keys=True))
"""


def image_kind(train_record: dict, dists: dict) -> str:
    """``full`` (the work step ran: its CUDA extension builds are installed)
    or ``stage`` (an M1 stage build without them); a mix is neither. The
    work step records its builds in train.json; an image built before that
    record existed is told by the installed distributions alone."""
    present = [name for name in DEFERRED_DISTRIBUTIONS if dists.get(name)]
    kind = "full" if len(present) == len(DEFERRED_DISTRIBUTIONS) else "stage" if not present else "mixed"
    if "work_builds" in train_record:
        assert train_record["work_builds"] == sorted(DEFERRED_DISTRIBUTIONS), train_record["work_builds"]
        assert kind == "full", dists
    return kind


def test_image_kind_tells_a_full_image_from_a_stage_build():
    work = sorted(DEFERRED_DISTRIBUTIONS)
    assert [b.replace("_", "-") for b in BOOT["train"]["deferred_builds"] if b not in BOOT["train"]["train_ext_builds"]] \
        == list(DEFERRED_DISTRIBUTIONS)
    assert image_kind({}, {n: None for n in DEFERRED_DISTRIBUTIONS}) == "stage"
    assert image_kind({}, {n: "1.0" for n in DEFERRED_DISTRIBUTIONS}) == "full"
    assert image_kind({"work_builds": work}, {n: "1.0" for n in DEFERRED_DISTRIBUTIONS}) == "full"
    assert image_kind({}, {DEFERRED_DISTRIBUTIONS[0]: "1.0"}) == "mixed"
    with pytest.raises(AssertionError):
        image_kind({"work_builds": work}, {n: None for n in DEFERRED_DISTRIBUTIONS})


@live
def test_live_train_stack_imports_without_a_gpu(tmp_path):
    """Work's SFT stack (the Lightning SFT script's Bridge modules and their
    dependencies, nvidia-resiliency-ext with its rebuilt CUPTI module,
    Transformer Engine's PyTorch extension) loads in the image on glibc 2.35
    without a GPU. A full image (the work step ran) also loads the work
    step's CUDA extension builds and DeepEP; a stage build has none of them.
    Transformer Engine opens the driver library at import; with no GPU
    visible here the CUDA toolkit's link stub of it stands in (nothing runs
    on a device)."""
    stub = tmp_path / "driver-stub"
    stub.mkdir()
    (stub / "libcuda.so.1").symlink_to("/usr/local/cuda/lib64/stubs/libcuda.so")
    record = _exec(LIVE_SIF, "cat", "/opt/d153/image/train.json")
    assert record.returncode == 0
    train = json.loads(record.stdout)
    dists = _exec(LIVE_SIF, "/opt/venvs/train/bin/python", "-I", "-B", "-c", DISTRIBUTIONS_CODE, *DEFERRED_DISTRIBUTIONS)
    line = [x for x in dists.stdout.splitlines() if x.startswith("D153_DISTS ")]
    assert dists.returncode == 0 and line, (dists.stdout[-2000:], dists.stderr[-2000:])
    kind = image_kind(train, json.loads(line[-1].split(" ", 1)[1]))
    assert kind in ("full", "stage"), kind
    modules = (*TRAIN_STACK, *DEFERRED_MODULES) + (FULL_ONLY_MODULES if kind == "full" else ())
    result = _exec(LIVE_SIF, "/opt/venvs/train/bin/python", "-I", "-B", "-c", IMPORTS_CODE, *modules,
                   binds=(f"{stub}:/d153-driver-stub:ro",), env={"LD_LIBRARY_PATH": "/d153-driver-stub"})
    line = [x for x in result.stdout.splitlines() if x.startswith("D153_IMPORTS ")]
    assert result.returncode == 0 and line, (result.stdout[-2000:], result.stderr[-2000:])
    got = json.loads(line[-1].split(" ", 1)[1])
    assert {m: v for m, v in got.items() if m in TRAIN_STACK and v != "ok"} == {}
    if kind == "full":
        assert {m: got[m] for m in DEFERRED_MODULES + FULL_ONLY_MODULES if got[m] != "ok"} == {}, got
    else:
        assert all(got[m].startswith("ModuleNotFoundError") for m in DEFERRED_MODULES), got
    assert train["release_sha256"] == NRE["wheel"]["sha256"] and train["commit"] == NRE["source"]["commit"]
    assert train["deferred_builds"] == BOOT["train"]["deferred_builds"]
    assert train["train_ext_builds"] == ["transformer-engine-torch"]
    stdcxx = train["module_needs"]["libstdc++.so.6"]
    newest = max(int(v.rsplit(".", 1)[1]) for v in stdcxx if v.startswith("GLIBCXX_3.4."))
    assert newest <= 30 and "libcupti.so.13" in train["module_needs"], train["module_needs"]
    versions = _exec(LIVE_SIF, "/opt/venvs/train/bin/python", "-I", "-B", "-c",
                     "import importlib.metadata as m; print(m.version('nvidia-resiliency-ext'), "
                     "m.version('megatron-bridge'), m.version('torch'))")
    assert versions.returncode == 0 and versions.stdout.split()[0] == "0.6.0", versions.stdout


# What the train venv's interpreter reports about the SFT stack fixes: its
# cuDNN distribution, where each overlay module comes from (or why it does not
# import) and whether importing them pulled in Megatron.
SFT_FACTS_CODE = """
import importlib, importlib.metadata as m, json, sys, sysconfig
out = {"site": sysconfig.get_paths()["purelib"]}
try:
    out["cudnn"] = m.version("nvidia-cudnn-cu13")
except Exception as error:
    out["cudnn"] = type(error).__name__
for name in sys.argv[1:]:
    try:
        out[name] = getattr(importlib.import_module(name), "__file__", None)
    except BaseException as error:
        out[name] = (type(error).__name__ + ": " + str(error))[:300]
out["megatron_imported"] = any(n == "megatron" or n.startswith("megatron.") for n in sys.modules)
print("D153_SFT " + json.dumps(out, sort_keys=True))
"""

# The image's /etc/hosts entries and what localhost resolves to.
HOSTS_CODE = """
import json, socket
out = {}
try:
    with open("/etc/hosts") as stream:
        out["lines"] = [line.split() for line in stream if line.strip() and not line.lstrip().startswith("#")]
except OSError as error:
    out["lines"] = type(error).__name__
try:
    out["localhost"] = sorted({a[4][0] for a in socket.getaddrinfo("localhost", 80)})
except OSError as error:
    out["localhost"] = type(error).__name__ + ": " + str(error)
print("D153_HOSTS " + json.dumps(out, sort_keys=True))
"""

# The Work container's flags; with APPTAINER_NO_MOUNT=bind-paths and no legacy
# bind variables (the operator's submit shell) no host file covers /etc/hosts.
WORK_CONTAINER_FLAGS = ("--net", "--network", "none", "--hostname", "localhost", "--no-umask", "--containall",
                        "--cleanenv", "--writable-tmpfs")
LEGACY_BIND_VARIABLES = ("APPTAINER_BIND", "APPTAINER_BINDPATH", "SINGULARITY_BIND", "SINGULARITY_BINDPATH")


def test_sft_image_probe_code_compiles():
    for code in (SFT_FACTS_CODE, HOSTS_CODE):
        compile(code, "<probe>", "exec")
    assert "--writable-tmpfs" in WORK_CONTAINER_FLAGS and "--containall" in WORK_CONTAINER_FLAGS


@live
def test_live_sft_stack_fixes_in_the_image():
    """The SFT stack fixes as the built image holds them after every later
    sync of the train venv: the CUDA lock's cuDNN, megatron-core's dataset
    Makefile with nothing for make to do under both PATHs (Bridge runs make on
    that directory at every training start), the recipe overlay importable
    through the venv's .pth file without importing Megatron, and the image's
    own /etc/hosts resolving localhost under the operator's bind setting and
    the Work container flags."""
    want = build.foundation_pins(ENV / "locks" / "cuda-foundation.txt")["nvidia-cudnn-cu13"]
    record = _exec(LIVE_SIF, "cat", "/opt/d153/image/train.json")
    assert record.returncode == 0, record.stderr[-2000:]
    train = json.loads(record.stdout)
    assert train.get("cudnn") == want, train.get("cudnn")
    assert (train.get("dataset_helpers") or {}).get("makefile_sha256") == build.MEGATRON_DATASETS_MAKEFILE_SHA256
    assert (train.get("bridge_patch") or {}).get("sha256") == build.BRIDGE_MTP_LOSS_MASK["patched_sha256"]
    assert train.get("sft_overlay") == {"pth": build.SFT_OVERLAY_PTH, "root": str(build.SFT_OVERLAY),
                                         "modules": list(build.SFT_OVERLAY_MODULES)}, train.get("sft_overlay")
    result = _exec(LIVE_SIF, str(build.TRAIN / "bin" / "python"), "-I", "-B", "-c", SFT_FACTS_CODE,
                   *build.SFT_OVERLAY_MODULES)
    line = [x for x in result.stdout.splitlines() if x.startswith("D153_SFT ")]
    assert result.returncode == 0 and line, (result.stdout[-2000:], result.stderr[-2000:])
    facts = json.loads(line[-1].split(" ", 1)[1])
    assert facts["cudnn"] == want, facts
    package = str(build.SFT_OVERLAY / "lightning_sft") + "/"
    assert {m: facts[m] for m in build.SFT_OVERLAY_MODULES if not str(facts[m]).startswith(package)} == {}, facts
    assert facts["megatron_imported"] is False, facts
    datasets = facts["site"] + "/" + build.MEGATRON_DATASETS
    for prefix in ("", str(build.TRAIN / "bin") + ":"):
        make = _exec(LIVE_SIF, "/bin/sh", "-c", 'PATH="$1$PATH" exec make -q -C "$2"', "sh", prefix, datasets)
        assert make.returncode == 0, (prefix, make.stdout[-2000:], make.stderr[-2000:])
    env = {k: v for k, v in os.environ.items() if k not in LEGACY_BIND_VARIABLES}
    hosts = subprocess.run(["apptainer", "exec", *WORK_CONTAINER_FLAGS, LIVE_SIF, "/usr/bin/python3.12", "-I", "-B",
                            "-c", HOSTS_CODE], env={**env, "APPTAINER_NO_MOUNT": "bind-paths"},
                           capture_output=True, text=True, timeout=600)
    line = [x for x in hosts.stdout.splitlines() if x.startswith("D153_HOSTS ")]
    assert hosts.returncode == 0 and line, (hosts.stdout[-2000:], hosts.stderr[-2000:])
    seen = json.loads(line[-1].split(" ", 1)[1])
    assert ["127.0.0.1", "localhost"] in seen["lines"] and ["::1", "localhost"] in seen["lines"], seen
    assert isinstance(seen["localhost"], list) and "127.0.0.1" in seen["localhost"], seen



@live
def test_live_work_home_is_the_agent_home(tmp_path):
    """Under the Work container flags with the agent home bound, HOME is
    /home/agent (not the 64 MiB private tmpfs); without that bind HOME stays
    Apptainer's own."""
    env = {k: v for k, v in os.environ.items() if k not in LEGACY_BIND_VARIABLES}
    env["APPTAINER_NO_MOUNT"] = "bind-paths"
    home = tmp_path / "home"
    home.mkdir()
    probe = 'printf "%s\\n" "$HOME"; cd && touch probe && pwd'
    bound = subprocess.run(["apptainer", "exec", *WORK_CONTAINER_FLAGS, "--bind", f"{home}:/home/agent", LIVE_SIF,
                            "/bin/sh", "-c", probe], env=env, capture_output=True, text=True, timeout=600)
    assert bound.returncode == 0, bound.stderr[-2000:]
    assert bound.stdout.split() == ["/home/agent", "/home/agent"], bound.stdout
    assert (home / "probe").is_file()
    plain = subprocess.run(["apptainer", "exec", *WORK_CONTAINER_FLAGS, LIVE_SIF, "/bin/sh", "-c", "echo $HOME"],
                           env=env, capture_output=True, text=True, timeout=600)
    assert plain.returncode == 0 and plain.stdout.strip() != "/home/agent", (plain.stdout, plain.stderr[-2000:])


@live
def test_live_nel_headline_metrics_with_repeats():
    """NeMo Evaluator's headline metrics need scipy for repeats above 1
    (released, control and FINAL runs): synthetic records, pass@1 with its
    sample level interval and pass@k, and the fractional path."""
    code = ("import json, scipy\n"
            "from nemo_evaluator.metrics.headline import headline_score_metrics as h\n"
            "binary = {f'i{n}': [float((n * 7 + r) % 3 == 0) for r in range(5)] for n in range(40)}\n"
            "tb = {f't{n}': [float((n + r) % 4 == 0) for r in range(8)] for n in range(20)}\n"
            "frac = {f'f{n}': [0.25 * ((n + r) % 5) for r in range(3)] for n in range(10)}\n"
            "print(json.dumps({'scipy': scipy.__version__, 'swe': h(binary, 5), 'tb': h(tb, 8), 'frac': h(frac, 3), "
            "'one': h({'a': [1.0], 'b': [0.0]}, 1)}))\n")
    result = _exec(LIVE_SIF, "/opt/venvs/nel/bin/python", "-I", "-B", "-c", code)
    assert result.returncode == 0, result.stderr[-2000:]
    got = json.loads(result.stdout.strip().splitlines()[-1])
    assert got["scipy"] == "1.18.0"
    for key, k in (("swe", 5), ("tb", 8)):
        assert set(got[key]) == {"pass@1", f"pass@{k}"}
        assert {"value", "ci_lower", "ci_upper", "bootstrap_ci_lower", "bootstrap_ci_upper"} <= set(got[key]["pass@1"])
        assert got[key]["pass@1"]["ci_lower"] <= got[key]["pass@1"]["value"] <= got[key]["pass@1"]["ci_upper"]
    assert set(got["frac"]) == {"mean_reward"} and set(got["one"]) == {"pass@1"}


@live
def test_live_no_node_and_the_native_claude_code_runs():
    """The image has no node runtime; the operator's native Claude Code
    executable (D153_WP10_CLAUDE, the file the harness would copy) runs in
    it as /usr/local/bin/claude without network or credentials."""
    probe = _exec(LIVE_SIF, "/bin/sh", "-c", "command -v node nodejs npm npx || echo none")
    assert probe.returncode == 0 and probe.stdout.strip() == "none", probe.stdout
    claude = os.environ.get("D153_WP10_CLAUDE")
    if not claude:
        pytest.skip("D153_WP10_CLAUDE names no native Claude Code executable")
    with open(claude, "rb") as stream:
        assert stream.read(4) == b"\x7fELF"
    result = _exec(LIVE_SIF, "/usr/local/bin/claude", "--version", binds=(f"{claude}:/usr/local/bin/claude:ro",))
    assert result.returncode == 0 and "Claude Code" in result.stdout, (result.stdout, result.stderr[-1000:])


@live
def test_live_copied_trees_hold_no_bytecode_and_the_replay_record():
    result = _exec(LIVE_SIF, "/bin/sh", "-c", "find /opt/task-tools /opt/locks /opt/d153 \\( -name __pycache__ -o "
                   "-name '*.pyc' -o -name '*.pyo' \\) -print")
    assert result.returncode == 0 and result.stdout.strip() == "", result.stdout[:2000]
    record = _exec(LIVE_SIF, "cat", "/opt/d153/image/web-replay.json")
    assert record.returncode == 0
    replay = json.loads(record.stdout)
    if replay["present"]:
        assert replay["files"]
    else:
        assert replay["allowed_by"] == build.ALLOW_MISSING_WEB_REPLAY_ENV
        authority = json.loads(_exec(LIVE_SIF, "cat", "/opt/build-authority.json").stdout)
        assert str(build.WEB_REPLAY) in authority["partial"]


# The Judge's run record mount point under the harness's Judge flags. Needs
# only the SIF (D153_WP10_SIF): any image built with the d153 step, or one
# that ran build.judge_run_record_mount_point in its %post.
live_sif = pytest.mark.skipif(not (LIVE_SIF and shutil.which("apptainer")), reason="needs apptainer and D153_WP10_SIF")

RUN_RECORD_CODE = r"""
import json, os, stat, sys
sys.dont_write_bytecode = True
sys.path.insert(0, "/tests")
import judge
path = judge.Paths().run_record
info = os.lstat(path)
out = {"dir": stat.S_ISDIR(info.st_mode), "mount": os.path.ismount(path), "entries": sorted(os.listdir(path))}
record = judge.RunRecord(path)
try:
    out["events"] = len(record.events())
    record.probe()
    record.append({"format": 1, "event": "not_scored", "run_kind": "pilot-fast", "started": 1.0e9, "reason": "live"})
    out["probe"] = "ok"
    out["after"] = len(record.events())
except judge.JudgeFailure as error:
    out["probe"] = f"{error.code}: {error}"
out["entries_after"] = sorted(os.listdir(path))
print("D153_RUN_RECORD " + json.dumps(out, sort_keys=True))
"""


def _judge_exec_flags() -> tuple[str, ...]:
    """The Apptainer flags the harness runs the Judge with (setup/prepare.py
    JUDGE_EXEC_FLAGS, a copy of the harness's Judge controller)."""
    tree = ast.parse((ROOT / "setup" / "prepare.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and [getattr(t, "id", "") for t in node.targets] == ["JUDGE_EXEC_FLAGS"]:
            return tuple(ast.literal_eval(node.value))
    raise AssertionError("setup/prepare.py names no JUDGE_EXEC_FLAGS")


def _run_record_in_the_judge(tmp_path, bind=None):
    flags = _judge_exec_flags()
    assert "--writable-tmpfs" in flags and "--containall" in flags
    home = tmp_path / f"home-{len(list(tmp_path.iterdir()))}"
    home.mkdir()
    cmd = ["apptainer", "exec", *flags, "--home", str(home), "--bind", f"{ROOT / 'tests'}:/tests:ro"]
    if bind:
        cmd += ["--bind", bind]
    result = subprocess.run(cmd + [LIVE_SIF, "python3", "-I", "-B", "-c", RUN_RECORD_CODE], capture_output=True,
                            text=True, timeout=600)
    line = [x for x in result.stdout.splitlines() if x.startswith("D153_RUN_RECORD ")]
    assert result.returncode == 0 and line, (result.stdout[-2000:], result.stderr[-2000:])
    return json.loads(line[-1].split(" ", 1)[1])


@live_sif
def test_live_judge_run_record_mount_point(tmp_path):
    """In the image the run record path is an empty directory. Under the
    Judge's flags (--writable-tmpfs included): without the bind the Judge
    refuses it as not bound (it is no mount point) and writes nothing; with
    the operator's writable bind the record is written to the operator's
    directory; with a read only bind the probe refuses."""
    unbound = _run_record_in_the_judge(tmp_path)
    assert unbound["dir"] and not unbound["mount"] and unbound["entries"] == unbound["entries_after"] == [], unbound
    assert "events" not in unbound and unbound["probe"] == (
        "run_record: the operator run record directory is not bound into the Judge"), unbound
    record = tmp_path / "judge-runs" / "run-1"
    record.mkdir(parents=True)
    bound = _run_record_in_the_judge(tmp_path, f"{record}:/run/d153-judge")
    assert bound["mount"] and bound["probe"] == "ok" and bound["after"] == 1 and bound["events"] == 0, bound
    lines = (record / "rounds.jsonl").read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["reason"] == "live"
    readonly = _run_record_in_the_judge(tmp_path, f"{record}:/run/d153-judge:ro")
    assert readonly["mount"] and readonly["events"] == 1, readonly
    assert readonly["probe"].startswith("run_record: the run record is not writable"), readonly
